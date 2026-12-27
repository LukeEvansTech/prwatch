"""Repository ownership can change between reads, even when no pull stays open."""

from dataclasses import replace

import pytest
import test_app
from fastapi.testclient import TestClient
from fieldkit import net
from prwatch import sweep, views
from prwatch.web import create_app
from test_app import BODY, found, marked_item, record
from test_shown import forms

env = test_app.env
SHOP, STORE, MARKET = "acme/shop", "acme/store", "acme/market"


def published(run, day):
    act = {"repo": SHOP, "pr": 1, "action": "left", "why": run}
    need = {"url": found(1)["url"], "key": "plan", "title": run}
    return {**record(run, [act], {"needs_you": [need]}), "_time": f"2026-01-{day}T12:00:00Z"}


def actions(db):
    return {r["pass_id"]: r["repo"] for r in db.all("SELECT * FROM actions")}


@pytest.fixture
def watched(env, monkeypatch):
    s, db, state = env
    s = replace(s, recommend="survey")
    state.update(open=[found(1)], names={SHOP: (SHOP, 1)}, survey=[], reads=[])
    original = sweep.github.pull

    def pull(repo, number, token):
        name, repo_id = state["names"][repo]
        row = original(name, number, token)
        # The two pulls have the same number and head but different outcomes.
        if repo_id == 2 and row["state"] == "closed":
            row.update(state="merged", merged_by="another")
        return {**row, "repo_id": repo_id}

    def metadata(path, token):
        if token != s.token("acme"):
            pytest.fail("wrong account")
        state["reads"].append(path)
        if path.startswith("repositories/"):
            repo_id = int(path.split("/")[1])
            name = next(n for n, i in state["names"].values() if i == repo_id)
        else:
            name, repo_id = state["names"][path.removeprefix("repos/")]
        return {"full_name": name, "id": repo_id}

    monkeypatch.setattr(sweep.github, "pull", pull)
    monkeypatch.setattr(sweep.github, "_get", metadata)
    monkeypatch.setattr(sweep.github, "marked", lambda *_: state["survey"])
    state["passes"] = [published("first", "02")]
    sweep.run(db, s)
    return s, db, state


@pytest.mark.parametrize("order", [(SHOP, STORE), (STORE, SHOP)])
def test_rename_and_reuse_between_sweeps_keep_both_pulls_and_their_work(watched, order):
    s, db, state = watched
    client = TestClient(create_app(s, db), follow_redirects=False)
    [old] = forms(client, "/pr/acme/shop/1")
    assert client.post("/delegate", data=old).status_code == 303

    state["names"] = {SHOP: (SHOP, 2), STORE: (STORE, 1)}
    state["open"] = [
        {**found(1), "repo": repo, "url": f"https://github.com/{repo}/pull/1"} for repo in order
    ]
    state["passes"].insert(0, published("second", "03"))
    sweep.run(db, s)
    assert {(r["repo"], r["repo_id"]) for r in db.all("SELECT * FROM prs")} == {
        (STORE, 1),
        (SHOP, 2),
    }
    assert actions(db) == {"first": STORE, "second": SHOP}
    [need] = client.get("/api/v1/newsletters/first").json()["needs_you"]
    assert need["url"] == f"https://github.com/{STORE}/pull/1"
    assert client.get("/api/v1/needs").json()["needs_you"][0]["delegate"]["repo_id"] == 2
    assert client.post("/delegate", data=old).status_code == 409
    assert [r["repo"] for r in client.get("/delegations").json()] == [STORE]
    [fresh] = forms(client, "/pr/acme/shop/1")
    assert client.post("/delegate", data=fresh).status_code == 303
    sweep.run(db, s)
    assert actions(db) == {"first": STORE, "second": SHOP}
    assert {r["repo"] for r in client.get("/delegations").json()} == {STORE, SHOP}


def test_only_a_survey_remains_when_a_new_owner_takes_the_name(watched):
    s, db, state = watched
    state.update(open=[], ended={1: "closed"}, names={SHOP: (SHOP, 2), STORE: (STORE, 1)})
    state["survey"] = [marked_item("issue", 5, "open", BODY)]
    sweep.run(db, s)
    assert "repositories/1" in state["reads"]
    [row] = db.all("SELECT repo, repo_id, state FROM prs")
    assert tuple(row) == (STORE, 1, "closed")
    assert actions(db) == {"first": STORE}
    client = TestClient(create_app(s, db))
    [decision] = forms(client, "/recommendations/acme/shop/5/1")
    assert (decision["repo"], decision["repo_id"]) == (SHOP, "2")


@pytest.fixture
def renamed(watched):
    s, db, state = watched
    state.update(open=[], ended={1: "closed"}, names={SHOP: (STORE, 1), STORE: (STORE, 1)})
    sweep.run(db, s)
    assert db.get("renames", {}) == {SHOP: STORE}
    state["reads"].clear()
    return s, db, state


def test_an_upgraded_alias_recovers_its_target_identity_without_open_pulls(renamed):
    s, db, state = renamed
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET repo_id = NULL")
    state["names"][SHOP] = (SHOP, 2)
    state["survey"] = [marked_item("issue", 5, "open", BODY)]
    state["passes"].append(published("second", "03"))
    sweep.run(db, s)
    assert {"repos/acme/shop", "repos/acme/store"} <= set(state["reads"])
    assert actions(db) == {"first": STORE, "second": SHOP}
    client = TestClient(create_app(s, db))
    [decision] = forms(client, "/recommendations/acme/shop/5/1")
    assert (decision["repo"], decision["repo_id"]) == (SHOP, "2")


def test_a_second_rename_without_open_pulls_keeps_both_redirects(renamed):
    s, db, state = renamed
    state["names"] = {name: (MARKET, 1) for name in (SHOP, STORE, MARKET)}
    state["passes"].append(published("later", "03"))
    sweep.run(db, s)
    assert db.get("renames", {}) == {SHOP: MARKET, STORE: MARKET}
    assert actions(db) == {"first": MARKET, "later": MARKET}
    row = db.one("SELECT repo, repo_id, state FROM prs")
    assert tuple(row) == (MARKET, 1, "closed")


def test_closed_repository_checked_on_demand_before_accepting_an_identical_survey(watched):
    s, db, state = watched
    state["survey"] = [marked_item("issue", 5, "open", BODY)]
    state.update(open=[], ended={1: "closed"})
    sweep.run(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    path = "/recommendations/acme/shop/5/1"
    [old] = forms(client, path)
    assert old["repo_id"] == "1"
    state["names"] = {SHOP: (SHOP, 2), STORE: (STORE, 1)}
    sweep.run(db, s)
    [new] = forms(client, path)
    assert new["repo_id"] == "2"
    assert client.post("/delegate", data=old).status_code == 409
    assert client.post("/delegate", data=new).status_code == 303
    assert actions(db) == {"first": STORE}


def test_unlocated_former_owner_blocks_presses_and_delegations_until_recovery(watched):
    s, db, state = watched
    client = TestClient(create_app(s, db), follow_redirects=False)
    [old] = forms(client, "/pr/acme/shop/1")
    assert client.post("/delegate", data=old).status_code == 303
    state["names"] = {SHOP: (SHOP, 2)}
    state["passes"].append(published("second", "03"))
    sweep.run(db, s)
    assert client.get("/delegations").json() == []
    assert client.post("/delegate", data=old).status_code == 409
    assert actions(db) == {"first": SHOP}
    assert db.one("SELECT repo_id FROM prs")["repo_id"] == 1
    state["names"][STORE] = (STORE, 1)
    sweep.run(db, s)
    assert actions(db) == {"first": STORE, "second": SHOP}
    assert [r["repo"] for r in client.get("/delegations").json()] == [STORE]


@pytest.mark.parametrize("group", ["needs_you", "majors"])
def test_first_read_with_only_a_nested_button_waits_for_its_repository(renamed, group):
    s, db, state = renamed
    del state["names"][SHOP]
    item = {"title": "Details", "actions": [{"url": found(1)["url"]}]}
    state["passes"].append(record("nested", report={group: [item]}))
    sweep.run(db, s)
    assert not db.one("SELECT 1 FROM passes WHERE id = 'nested'")
    state["names"][SHOP] = (SHOP, 2)
    sweep.run(db, s)
    row = db.one("SELECT * FROM passes WHERE id = 'nested'")
    assert views.read_report(db, row)[group][0]["actions"][0]["url"] == found(1)["url"]


@pytest.mark.parametrize("newest", [SHOP, STORE])
def test_conflicting_done_marks_leave_nothing_for_the_next_owner(watched, newest):
    s, db, state = watched
    for repo in (SHOP, STORE):
        db.run(
            "INSERT INTO settled (repo, pr, n, time, decision_id, pending_time) "
            "VALUES (?, 5, 1, ?, ?, ?)",
            repo,
            "2026-01-04" if repo == newest else "2026-01-01",
            repo,
            "2026-01-06" if repo == SHOP else "2026-01-05",
        )
    state["names"] = {SHOP: (SHOP, 2), STORE: (STORE, 1)}
    sweep.run(db, s)
    [row] = db.all("SELECT repo, time, decision_id, pending_time FROM settled")
    assert tuple(row) == (STORE, "2026-01-04", newest, "2026-01-06")


def test_interrupted_reuse_rolls_back_the_move_before_a_retry(watched):
    s, db, state = watched
    state["names"] = {SHOP: (SHOP, 2), STORE: (STORE, 1)}
    state["passes"].append(published("second", "03"))
    db.run(
        "CREATE TRIGGER interrupt BEFORE INSERT ON reused_names "
        "BEGIN SELECT RAISE(ABORT, 'interrupted'); END"
    )
    sweep.run(db, s)
    assert db.get("renames", {}) == {}
    assert actions(db) == {"first": SHOP}
    assert [tuple(r) for r in db.all("SELECT repo, repo_id FROM repositories")] == [(SHOP, 1)]
    assert [tuple(r) for r in db.all("SELECT repo, repo_id FROM prs")] == [(SHOP, 1)]
    db.run("DROP TRIGGER interrupt")
    sweep.run(db, s)
    assert actions(db) == {"first": STORE, "second": SHOP}
    assert not db.one("SELECT * FROM unresolved_names")


def test_an_original_owner_can_return_without_rebinding_earlier_passes(renamed):
    s, db, state = renamed
    state["names"] = {SHOP: (SHOP, 1), STORE: (SHOP, 1)}
    state["passes"].append(published("returned", "03"))
    sweep.run(db, s)
    assert db.get("renames", {}) == {STORE: SHOP}
    assert not db.one("SELECT * FROM reused_names")
    assert actions(db) == {"first": SHOP, "returned": SHOP}


def test_a_later_put_back_at_the_destination_still_overrides_done(watched):
    s, db, state = watched
    db.run(
        "INSERT INTO settled (repo, pr, n, time, decision_id) VALUES (?, 5, 1, '2026-01-01', 'a')",
        SHOP,
    )
    db.run("INSERT INTO put_backs VALUES (?, 5, 1, 'a', '2026-01-02')", STORE)
    state["names"] = {SHOP: (SHOP, 2), STORE: (STORE, 1)}
    sweep.run(db, s)
    assert not db.one("SELECT 1 FROM settled")
    assert tuple(db.one("SELECT repo, time FROM put_backs")) == (STORE, "2026-01-02")


def test_a_failed_pull_read_clears_checks_without_overwriting_a_known_pull(env):
    s, db, state = env
    sweep.run(db, s)
    state.update(open=[found(1, title="Another repository"), found(2)], ended={1: "error"})
    sweep.run(db, s)
    row = db.one("SELECT title, checks, repo_id FROM prs WHERE number = 1")
    assert tuple(row) == (found(1)["title"], "", 1)


@pytest.mark.parametrize("reason", [404, 403, "unwatched"])
def test_inaccessible_owner_preserves_history_without_blocking_the_replacement(
    watched, monkeypatch, reason
):
    s, db, state = watched
    client = TestClient(create_app(s, db), follow_redirects=False)
    [old] = forms(client, "/pr/acme/shop/1")
    assert client.post("/delegate", data=old).status_code == 303
    metadata = sweep.github.repository

    def lookup(repo, token):
        if repo != 1:
            return metadata(repo, token)
        if reason == "unwatched":
            return {"repo": "outside/shop", "repo_id": 1}
        raise inaccessible(reason)

    monkeypatch.setattr(sweep.github, "repository", lookup)
    state["names"] = {SHOP: (SHOP, 2), MARKET: (MARKET, 3)}
    state["passes"].append(published("second", "03"))
    issue = marked_item("issue", 5, "open", BODY)
    state["survey"] = [
        issue,
        {**issue, "repo": MARKET, "url": f"https://github.com/{MARKET}/issues/5"},
    ]
    for _ in range(2):
        db.put("logs_read_at", 0)
        sweep.run(db, s)
        assert actions(db) == {"first": "@unavailable/1", "second": SHOP}
        assert [(r["repo"], r["repo_id"]) for r in views.open_prs(db)] == [(SHOP, 2)]
        assert db.get("logs_read_at", 0) > 0
        assert {i["repo"] for i in db.get("recommendations", {})["items"]} == {SHOP, MARKET}
        assert client.get("/delegations").json() == []
        assert client.post("/delegate", data=old).status_code == 409
        report = views.read_report(db, db.one("SELECT * FROM passes WHERE id='first'"))
        [item] = report["needs_you"]
        assert not item.get("url") and not views.target(item)
    [current] = forms(client, "/pr/acme/shop/1")
    assert client.post("/delegate", data=current).status_code == 303
    # A later direct read of the original ID restores just its own records.
    state["names"][STORE] = (STORE, 1)
    state["open"].append({**found(1), "repo": STORE, "url": f"https://github.com/{STORE}/pull/1"})
    sweep.run(db, s)
    assert actions(db) == {"first": STORE, "second": SHOP}
    assert {r["repo"] for r in client.get("/delegations").json()} == {SHOP, STORE}


@pytest.mark.parametrize("repos", [(SHOP, STORE), (STORE, SHOP), (SHOP, STORE, MARKET)])
def test_a_swap_or_longer_cycle_moves_the_whole_history_in_one_sweep(watched, repos):
    s, db, state = watched
    ids = {SHOP: 1, STORE: 2, MARKET: 3}
    state["open"] = []
    for repo in repos:
        state["names"][repo] = (repo, ids[repo])
        state["open"].append({**found(1), "repo": repo, "url": f"https://github.com/{repo}/pull/1"})
        act = {"repo": repo, "pr": 1, "action": "left", "why": "before"}
        state["passes"].append(record(repo, [act]))
    sweep.run(db, s)
    moved = dict(zip(repos, repos[1:] + repos[:1]))
    state["names"] = {dest: (dest, ids[src]) for src, dest in moved.items()}
    state["passes"].append(published("fresh", "03"))
    for _ in range(2):
        sweep.run(db, s)
        assert actions(db) == {**moved, "first": moved[SHOP], "fresh": SHOP}
        assert {r["repo"]: r["repo_id"] for r in views.open_prs(db)} == {
            dest: ids[src] for src, dest in moved.items()
        }
        assert db.get("renames", {}) == {}
        assert len(db.all("SELECT * FROM reused_names")) == len(repos)
        assert not db.one("SELECT * FROM unresolved_names")


def test_reused_name_now_redirects_to_another_identity(watched):
    s, db, state = watched
    state.update(open=[], ended={1: "closed"}, survey=[marked_item("issue", 5, "open", BODY)])
    sweep.run(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    [old] = forms(client, "/recommendations/acme/shop/5/1")
    assert client.post("/delegate", data=old).status_code == 303
    state["names"] = {STORE: (STORE, 1), SHOP: (MARKET, 3), MARKET: (MARKET, 3)}
    state["passes"].append(published("second", "03"))
    sweep.run(db, s)
    assert actions(db) == {"first": STORE, "second": MARKET}
    assert db.get("renames", {}) == {SHOP: MARKET}
    assert client.post("/delegate", data=old).status_code == 409
    assert all(row["repo"] == STORE for row in client.get("/delegations").json())
    [fresh] = forms(client, "/recommendations/acme/market/5/1")
    assert fresh["repo_id"] == "3"


def test_unreadable_dormant_alias_does_not_mark_an_account_partial(renamed):
    s, db, state = renamed
    state["names"] = {}
    run = sweep.run(db, s)
    assert not state["reads"]
    assert not db.one("SELECT partial FROM run_sources WHERE run_id=? AND name='github:acme'", run)[
        "partial"
    ]


def inaccessible(status, headers=None, body=b""):
    error = net.StatusError("inaccessible")
    error.status = status
    error.response = net.Response(status, headers or {}, body, len(body), 1, 0)
    return error


@pytest.mark.parametrize("missing", [False, True])
def test_transfer_or_deletion_keeps_other_work_in_the_same_pass(watched, monkeypatch, missing):
    s, db, state = watched
    state.update(open=[], ended={1: "closed"})
    sweep.run(db, s)
    metadata = sweep.github.repository

    def lookup(repo, token):
        if repo in (SHOP, 1):
            if missing:
                raise inaccessible(404)
            return {"repo": "outside/shop", "repo_id": 1}
        return metadata(repo, token)

    monkeypatch.setattr(sweep.github, "repository", lookup)
    state["names"][MARKET] = (MARKET, 3)
    state["passes"].append(
        record(
            "both", [{"repo": r, "pr": 1, "action": "fixed", "why": "done"} for r in (SHOP, MARKET)]
        )
    )
    db.put("logs_read_at", 0)
    sweep.run(db, s)
    names = [
        r["repo"] for r in db.all("SELECT repo FROM actions WHERE pass_id='both' ORDER BY idx")
    ]
    assert names == ["@unavailable/" + SHOP if missing else SHOP, MARKET]
    assert db.get("logs_read_at", 0) > 0


def test_gone_legacy_target_cannot_block_a_confirmed_replacement(renamed, monkeypatch):
    s, db, state = renamed
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET repo_id=NULL")
    state["names"][SHOP] = (SHOP, 2)
    state["open"] = [found(1)]
    state["ended"].clear()
    state["passes"].append(published("new", "03"))
    state["survey"] = [marked_item("issue", 5, "open", BODY)]

    def gone(*_):
        raise inaccessible(404)

    monkeypatch.setattr(sweep.github, "repository", gone)
    sweep.run(db, s)
    assert actions(db)["first"].startswith("@unavailable/")
    assert actions(db)["new"] == SHOP
    assert [i["repo"] for i in db.get("recommendations", {})["items"]] == [SHOP]
    assert [p["repo_id"] for p in views.open_prs(db)] == [2]


@pytest.mark.parametrize(
    "headers,body",
    [
        ({"x-ratelimit-remaining": "0"}, b""),
        ({"retry-after": "120"}, b""),
        ({}, b"secondary rate limit"),
    ],
)
def test_rate_limits_are_retried_before_admitting_a_new_owner(watched, monkeypatch, headers, body):
    s, db, state = watched
    state["names"] = {SHOP: (SHOP, 2), STORE: (STORE, 1)}
    state["passes"].append(published("fresh", "03"))

    def limited(*_):
        raise inaccessible(403, headers, body)

    with monkeypatch.context() as patch:
        patch.setattr(sweep.github, "repository", limited)
        sweep.run(db, s)
    assert actions(db) == {"first": SHOP}
    assert db.one("SELECT checks FROM prs")["checks"] == ""
    sweep.run(db, s)
    assert actions(db) == {"first": STORE, "fresh": SHOP}


@pytest.mark.parametrize("source", ["survey", "pass"])
def test_unavailable_owner_can_recover_without_a_pull(watched, monkeypatch, source):
    s, db, state = watched
    state["names"] = {SHOP: (SHOP, 2)}

    def gone(*_):
        raise inaccessible(404)

    with monkeypatch.context() as patch:
        patch.setattr(sweep.github, "repository", gone)
        sweep.run(db, s)
    assert actions(db)["first"] == "@unavailable/1"
    state["names"][STORE] = (STORE, 1)
    if source == "survey":
        state["survey"] = [
            {
                **marked_item("issue", 5, "open", BODY),
                "repo": STORE,
                "url": f"https://github.com/{STORE}/issues/5",
            }
        ]
    else:
        state["passes"].append(
            record("again", [{"repo": STORE, "pr": 1, "action": "fixed", "why": "done"}])
        )
    sweep.run(db, s)
    assert actions(db)["first"] == STORE


def test_reused_name_transferred_outside_cannot_inherit_buttons(watched):
    s, db, state = watched
    state.update(open=[], ended={1: "closed"}, survey=[marked_item("issue", 5, "open", BODY)])
    sweep.run(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    [old] = forms(client, "/recommendations/acme/shop/5/1")
    assert client.post("/delegate", data=old).status_code == 303
    state["names"] = {STORE: (STORE, 1), SHOP: ("outside/shop", 3)}
    sweep.run(db, s)
    assert client.post("/delegate", data=old).status_code == 409
    assert all(row["repo"] == STORE for row in client.get("/delegations").json())
    assert actions(db) == {"first": STORE}


@pytest.mark.parametrize("status", [403, 404])
def test_unrelated_parked_owner_does_not_detach_a_first_seen_name(watched, monkeypatch, status):
    s, db, state = watched
    state["names"] = {SHOP: (SHOP, 2)}

    def gone(*_):
        raise inaccessible(status)

    with monkeypatch.context() as patch:
        patch.setattr(sweep.github, "repository", gone)
        sweep.run(db, s)
        assert actions(db)["first"] == "@unavailable/1"
        item = {"repo": MARKET, "pr": 3, "action": "fixed", "why": "new"}
        need = {"url": f"https://github.com/{MARKET}/pull/3", "key": "plan", "title": "New"}
        fresh = record("fresh", [item], {"needs_you": [need]})
        state["passes"].append({**fresh, "_time": "2026-01-03T12:00:00Z"})
        sweep.run(db, s)
        client = TestClient(create_app(s, db), follow_redirects=False)
        [shown] = client.get("/api/v1/needs").json()["needs_you"]
        assert shown["url"] == need["url"]
        assert shown["delegate"]["repo"] == MARKET
        [button] = forms(client, "/")
        assert client.post("/delegate", data=button).status_code == 303
    state["names"][MARKET] = (MARKET, 3)
    state["passes"].append(record("later", [item]))
    sweep.run(db, s)
    assert actions(db) == {"first": "@unavailable/1", "fresh": MARKET, "later": MARKET}
    assert [r["repo"] for r in client.get("/delegations").json()] == [MARKET]


@pytest.mark.parametrize("removed", [SHOP, STORE])
def test_removed_account_does_not_drop_the_rest_of_a_pass(renamed, monkeypatch, removed):
    s, db, state = renamed
    s = replace(s, owners=("other",), tokens={"other": "o" * 8}, recommend="")
    watched_repo = "other/park"
    state["open"] = []
    state["passes"].append(
        {
            **record(
                "mixed",
                [
                    {"repo": r, "pr": 3, "action": "fixed", "why": "work"}
                    for r in (removed, watched_repo)
                ],
                {
                    "needs_you": [
                        {"url": f"https://github.com/{r}/pull/3", "key": "plan", "title": r}
                        for r in (removed, watched_repo)
                    ]
                },
            ),
            "_time": "2026-01-04T12:00:00Z",
        }
    )

    def no_lookup(*_):
        pytest.fail("must not look up a removed account")

    monkeypatch.setattr(sweep.github, "repository", no_lookup)
    client = TestClient(create_app(s, db), follow_redirects=False)
    for _ in range(2):
        db.put("logs_read_at", 0)
        run_id = sweep.run(db, s)
        assert db.get("logs_read_at", 0) > 0
        assert db.one("SELECT * FROM actions WHERE pass_id='mixed' AND repo=?", watched_repo)
        assert not db.one(
            "SELECT partial FROM run_sources WHERE run_id=? AND name='loop records'", run_id
        )["partial"]
        [old, fresh] = client.get("/api/v1/needs").json()["needs_you"]
        assert old["delegate"] is None
        assert fresh["delegate"]["repo"] == watched_repo
    [button] = forms(client, "/")
    assert client.post("/delegate", data=button).status_code == 303
    assert [r["repo"] for r in client.get("/delegations").json()] == [watched_repo]


def test_unwatched_alias_cannot_apply_new_actions_to_another_watched_account(renamed, monkeypatch):
    s, db, state = renamed
    alias = "outside/store"
    db.put("renames", {SHOP: STORE, alias: STORE})
    state["passes"].append(
        {
            **record(
                "cross",
                [{"repo": alias, "pr": 5, "action": "done", "why": "rec-1 fixed"}],
                {
                    "needs_you": [
                        {
                            "title": "Look",
                            "actions": [{"url": f"https://github.com/{alias}/pull/1"}],
                        }
                    ]
                },
            ),
            "_time": "2026-01-04T12:00:00Z",
        }
    )
    for _ in range(2):
        sweep.run(db, s)
        assert actions(db)["first"] == STORE
        assert actions(db)["cross"] != STORE
        assert not db.one("SELECT * FROM settled WHERE repo = ?", STORE)
        [item] = views.latest_report(db)[0]["needs_you"]
        assert not item["actions"][0].get("url")

    # Re-adding the account discovers a replacement. Replaying the gap does
    # not assign its decisions to either owner, even under an identical URL.
    s = replace(s, owners=("acme", "outside"), tokens={**s.tokens, "outside": "o" * 8})

    def lookup(repo, token):
        if repo != alias or token != s.token("outside"):
            pytest.fail("wrong account")
        return {"repo": alias, "repo_id": 2}

    monkeypatch.setattr(sweep.github, "repository", lookup)
    state["passes"].append(
        record("later", [{"repo": alias, "pr": 5, "action": "left", "why": "new"}])
    )
    sweep.run(db, s)
    assert actions(db) == {"first": STORE, "cross": "@unavailable/" + alias, "later": alias}
    assert not db.one("SELECT * FROM unresolved_names")
    assert not db.one("SELECT * FROM settled")


def test_removed_account_legacy_alias_destination_does_not_block_a_new_owner(renamed):
    s, db, state = renamed
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET repo='outside/store', repo_id=NULL")
    db.run("UPDATE actions SET repo='outside/store'")
    db.put("renames", {SHOP: "outside/store"})
    state["names"][SHOP] = (SHOP, 2)
    state["passes"].append(published("new", "03"))
    sweep.run(db, s)
    assert actions(db)["new"] == SHOP
    assert actions(db)["first"].startswith("@unavailable/")


def test_survey_at_a_new_name_moves_a_closed_repositorys_done_and_history(watched):
    s, db, state = watched
    issue = marked_item("issue", 5, "open", BODY)
    state.update(open=[], ended={1: "closed"}, survey=[issue], passes=[])
    sweep.run(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    web = "/recommendations/done"
    [done] = forms(client, "/recommendations/acme/shop/5/1", web)
    assert client.post(web, data=done).status_code == 303
    state["reads"].clear()
    state["names"] = {STORE: (STORE, 1)}
    state["survey"] = [
        {**issue, "number": n, "repo": STORE, "url": f"https://github.com/{STORE}/issues/{n}"}
        for n in (5, 6)
    ]
    sweep.run(db, s)
    assert actions(db) == {"first": STORE}
    assert state["reads"] == ["repos/acme/store"]
    [mark] = client.get("/api/v1/recommendations").json()["processed"]
    assert mark["id"] == f"{STORE}/5/1"
    [undo] = forms(client, "/recommendations/acme/store/5/1", web)
    assert undo["repo_id"] == "1" and undo["undo"] == "1"


def test_survey_only_rename_and_reuse_reject_identical_stale_presses(env, monkeypatch):
    s, db, state = env
    s = replace(s, recommend="survey")
    state["open"] = []
    issue = marked_item("issue", 5, "open", BODY)
    items = [issue]
    monkeypatch.setattr(sweep.github, "marked", lambda *_: items)
    sweep.run(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    web = "/recommendations/done"
    path = "/recommendations/acme/shop/5"
    [old_done] = forms(client, path + "/1", web)
    [old_delegate] = forms(client, path + "/2")
    [first, second] = client.get("/api/v1/recommendations").json()["decisions"]
    done = {k: v for k, v in first["done"].items() if k != "label"}
    delegate = {k: v for k, v in second["delegate"].items() if k not in ("label", "delegated_text")}
    assert client.post(web, data=old_done).status_code == 303
    [undo] = forms(client, path + "/1", web)
    items[:] = [{**issue, "repo": STORE, "url": f"https://github.com/{STORE}/issues/5"}]
    sweep.run(db, s)
    state["ids"] = {SHOP: 2}
    items.append(issue)
    sweep.run(db, s)

    assert client.post(web, data=old_done).status_code == 409
    assert client.post(web, data=undo).status_code == 409
    assert client.post("/delegate", data=old_delegate).status_code == 409
    assert client.post("/api/v1/delegate", json=delegate).status_code == 409
    assert client.post("/api/v1/recommendations/done", json=done).status_code == 409
    assert done["repo_id"] == delegate["repo_id"] == 1
    assert db.one("SELECT repo FROM settled")["repo"] == STORE
    [fresh] = forms(client, path + "/1", web)
    assert fresh["repo_id"] == "2"
    assert client.post(web, data=fresh).status_code == 303


@pytest.mark.parametrize("spelling", [SHOP, SHOP.upper()])
def test_legacy_return_to_the_original_name_keeps_the_pull_identity(watched, spelling):
    s, db, state = watched
    client = TestClient(create_app(s, db), follow_redirects=False)
    [old] = forms(client, "/pr/acme/shop/1")
    assert client.post("/delegate", data=old).status_code == 303
    db.run("DELETE FROM repositories")
    db.put("renames", {SHOP: spelling, STORE: spelling})
    state["names"] = {SHOP: (SHOP, 2), MARKET: (MARKET, 1)}
    state["passes"].append(published("new", "03"))
    sweep.run(db, s)
    assert actions(db) == {"first": MARKET, "new": SHOP}
    assert db.get("renames", {}) == {STORE: MARKET}
    assert [r["repo"] for r in client.get("/delegations").json()] == [MARKET]
    assert client.post("/delegate", data=old).status_code == 409


def test_inaccessible_new_survey_cannot_offer_unverified_decisions(watched, monkeypatch):
    s, db, state = watched
    issue = marked_item("issue", 5, "open", BODY)
    state["survey"] = [issue]
    sweep.run(db, s)
    state["survey"] = [{**issue, "repo": STORE, "url": f"https://github.com/{STORE}/issues/5"}]

    def gone(*_):
        raise inaccessible(404)

    monkeypatch.setattr(sweep.github, "repository", gone)
    run = sweep.run(db, s)
    assert db.one("SELECT error FROM run_sources WHERE run_id=? AND name='recommendations'", run)[
        "error"
    ]
    assert [i["repo"] for i in db.get("recommendations", {})["items"]] == [SHOP]


def test_closed_survey_history_does_not_poll_or_block_an_open_decision(renamed, monkeypatch):
    s, db, state = renamed
    issue = marked_item("issue", 5, "open", BODY)
    state["survey"] = [
        {**issue, "repo": MARKET, "url": f"https://github.com/{MARKET}/issues/5"},
        marked_item("issue", 4, "closed"),
        marked_item("pr", 3, "merged"),
        {
            **marked_item("pr", 2, "closed"),
            "repo": "acme/old",
            "url": "https://github.com/acme/old/pull/2",
        },
    ]
    calls = []

    def metadata(repo, token):
        calls.append(repo)
        if repo != MARKET:
            raise inaccessible(404)
        assert token == s.token("acme")
        return {"repo": MARKET, "repo_id": 3}

    monkeypatch.setattr(sweep.github, "repository", metadata)
    for _ in range(2):
        sweep.run(db, s)
        assert calls == [MARKET]
        calls.clear()
        assert [i["repo"] for i in db.get("recommendations", {})["items"]] == [
            MARKET,
            STORE,
            STORE,
            "acme/old",
        ]


@pytest.mark.parametrize("history", ["alias", "moved", "missing"])
def test_inaccessible_name_does_not_credit_a_new_pass_to_a_former_owner(
    watched, monkeypatch, history
):
    s, db, state = watched
    state.update(open=[], ended={1: "closed"})
    if history == "alias":
        state["names"] = {SHOP: (STORE, 1), STORE: (STORE, 1)}
    sweep.run(db, s)
    state["names"] = {STORE: (STORE, 1)}
    missing = {"repo": SHOP, "pr": 5, "action": "done", "why": "rec-1 done"}
    need = {"url": f"https://github.com/{SHOP}/pull/5", "key": "plan", "title": "Check"}
    fresh = record("fresh", [missing], {"needs_you": [need]})
    state["passes"].append({**fresh, "_time": "2026-01-04T12:00:00Z"})
    metadata = sweep.github.repository

    def unavailable(repo, token):
        assert token == s.token("acme")
        if repo == SHOP or (repo == 1 and history == "missing"):
            raise inaccessible(404)
        return metadata(repo, token)

    with monkeypatch.context() as patch:
        patch.setattr(sweep.github, "repository", unavailable)
        sweep.run(db, s)
        former = "@unavailable/1" if history == "missing" else STORE
        assert actions(db) == {"first": former, "fresh": "@unavailable/" + SHOP}
        assert not db.one("SELECT * FROM settled")
        [shown] = views.latest_report(db)[0]["needs_you"]
        assert not shown["url"] and views.target(shown) is None
    # The original owner's return can only restore its own verified work.
    state["names"][SHOP] = (SHOP, 2)
    state["open"] = [
        {**found(1), "repo": STORE, "url": f"https://github.com/{STORE}/pull/1"},
        found(1),
    ]
    state["ended"].clear()
    state["passes"].append(published("later", "05"))
    sweep.run(db, s)
    assert actions(db) == {"first": STORE, "fresh": "@unavailable/" + SHOP, "later": SHOP}
    assert not db.one("SELECT * FROM settled")
    [old] = views.read_report(db, db.one("SELECT * FROM passes WHERE id='fresh'"))["needs_you"]
    assert not old["url"] and views.target(old) is None


@pytest.mark.parametrize("confirmed", [False, True])
def test_failed_pull_can_still_confirm_one_repo_for_the_pass_and_survey(
    watched, monkeypatch, confirmed
):
    s, db, state = watched
    state["ended"][1] = "error"
    state["passes"].append(
        record(
            "mixed",
            [
                {"repo": repo, "pr": 3, "action": "fixed", "why": "updated"}
                for repo in (SHOP, MARKET)
            ],
        )
    )
    state["survey"] = [marked_item("issue", 5, "open", BODY)]
    calls = []

    def lookup(repo, token):
        calls.append(repo)
        assert token == s.token("acme")
        if not confirmed:
            raise TimeoutError("lookup failed")
        return {"repo": SHOP, "repo_id": 1}

    monkeypatch.setattr(sweep.github, "repository", lookup)
    db.put("logs_read_at", 0)
    run = sweep.run(db, s)
    assert calls == [SHOP]
    assert db.one("SELECT partial FROM run_sources WHERE run_id=? AND name='github:acme'", run)[
        "partial"
    ]
    assert db.one("SELECT checks FROM prs")["checks"] == ""
    assert bool(db.get("logs_read_at", 0)) == confirmed
    assert bool(db.get("recommendations", {})["items"]) == confirmed
    assert {r["repo"] for r in db.all("SELECT * FROM actions WHERE pass_id='mixed'")} == (
        {SHOP, MARKET} if confirmed else set()
    )


@pytest.mark.parametrize("old_alias", [False, True])
def test_transferred_issue_cannot_supply_an_unwatched_decision(watched, monkeypatch, old_alias):
    s, db, state = watched
    outside = "outside/old"
    if old_alias:
        db.put("renames", {outside: SHOP})
    issue = marked_item("issue", 5, "open", BODY)
    state["survey"] = [
        {**issue, "repo": outside, "url": f"https://github.com/{outside}/issues/5"},
        marked_item("issue", 6, "open", BODY),
    ]

    def no_lookup(*_):
        pytest.fail("do not look up an unwatched issue or re-read a confirmed owner")

    monkeypatch.setattr(sweep.github, "repository", no_lookup)
    run = sweep.run(db, s)
    assert db.one("SELECT partial FROM run_sources WHERE run_id=? AND name='recommendations'", run)[
        "partial"
    ]
    assert [item["number"] for item in db.get("recommendations", {})["items"]] == [6]
    client = TestClient(create_app(s, db))
    assert {c["id"] for c in client.get("/api/v1/recommendations").json()["decisions"]} == {
        f"{SHOP}/6/1",
        f"{SHOP}/6/2",
    }


@pytest.mark.parametrize("duplicate", [False, True])
def test_upgrade_moves_only_identified_pulls_left_under_a_reused_alias(renamed, duplicate):
    s, db, state = renamed
    db.run("DELETE FROM repositories")
    # The old reader kept the first owner's actions at store. Its second
    # owner opened a same-number pull at shop and then moved again.
    insert = (
        "INSERT INTO prs(repo, number, title, state, repo_id, author, url, created, updated, first_seen, last_seen) "
        "VALUES (?, ?, ?, ?, ?, 'test', '', '2026-01-03', '', ?, '')"
    )
    db.run(insert, SHOP, 1, "second owner", "open", 2, "2026-01-03 12:00:00")
    db.run(insert, SHOP, 8, "different owner", "closed", 3, "2026-01-03 12:00:00")
    if duplicate:
        db.run(insert, MARKET, 1, "current", "merged", 2, "current")
    state["names"] = {SHOP: (MARKET, 2), STORE: (STORE, 1), MARKET: (MARKET, 2)}
    state["passes"].append(published("second", "03"))
    for _ in range(2):
        sweep.run(db, s)
        assert actions(db) == {"first": STORE, "second": MARKET}
        assert db.get("renames", {}) == {SHOP: MARKET}
        assert not db.one("SELECT * FROM prs WHERE repo=? AND number=1", SHOP)
        assert db.one("SELECT repo FROM prs WHERE repo_id=3")["repo"] == SHOP
        assert db.one("SELECT repo FROM prs WHERE repo_id=1")["repo"] == STORE
        [row] = db.all("SELECT * FROM prs WHERE repo_id=2")
        assert (row["repo"], row["number"], row["state"]) == (MARKET, 1, "merged")
        if duplicate:
            assert row["first_seen"] == "current" and row["title"] == "current"
        else:
            assert row["url"] == f"https://github.com/{MARKET}/pull/1"
            assert row["merged_by"] == "another"


@pytest.mark.parametrize("fresh", [None, SHOP, STORE])
def test_failed_alias_read_clears_only_stale_checks(watched, monkeypatch, fresh):
    s, db, state = watched
    current = {**found(1), "repo": STORE, "url": f"https://github.com/{STORE}/pull/1"}
    state.update(open=[current], names={SHOP: (STORE, 1), STORE: (STORE, 1)})
    sweep.run(db, s)
    db.run("UPDATE prs SET failing = 'old'")
    pull = sweep.github.pull

    def maybe_read(repo, number, token):
        if repo != fresh:
            raise TimeoutError("unreadable")
        return pull(repo, number, token)

    monkeypatch.setattr(sweep.github, "pull", maybe_read)
    monkeypatch.setattr(sweep.github, "checks", lambda *_: ("red", "fresh"))
    stale = found(1, "unverified")
    state["open"] = (
        [stale] if not fresh else [stale, current] if fresh == SHOP else [current, stale]
    )
    sweep.run(db, s)
    [row] = db.all("SELECT * FROM prs")
    assert (row["repo"], row["title"], row["state"]) == (STORE, found(1)["title"], "open")
    assert (row["checks"], row["failing"]) == (("red", "fresh") if fresh else ("", ""))


def test_closed_items_never_expose_an_unavailable_repository_in_a_fresh_survey(renamed):
    s, db, state = renamed
    db.put("renames", {SHOP: "@unavailable/1"})
    state["survey"] = [
        marked_item("issue", 4, "closed"),
        marked_item("pr", 2, "merged"),
        {
            **marked_item("issue", 3, "closed"),
            "repo": MARKET,
            "url": f"https://github.com/{MARKET}/issues/3",
        },
    ]
    sweep.run(db, s)
    assert not state["reads"]
    assert [i["repo"] for i in db.get("recommendations", {})["items"]] == [MARKET]
    client = TestClient(create_app(s, db))
    for path in ("/recommendations", "/api/v1/recommendations"):
        assert "@unavailable/" not in client.get(path).text
