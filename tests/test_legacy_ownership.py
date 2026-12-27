"""Old names can hide different repository IDs when the reader is upgraded."""

import pytest
import test_ownership_changes
from fastapi.testclient import TestClient
from prwatch import sweep, views
from prwatch.db import open_db
from prwatch.web import create_app
from test_app import BODY, found, marked_item, record
from test_ownership_changes import MARKET, SHOP, STORE, actions, inaccessible, published
from test_shown import forms

env = test_ownership_changes.env
watched = test_ownership_changes.watched
renamed = test_ownership_changes.renamed


@pytest.mark.parametrize("next_owner", [1, 3])
def test_upgrade_keeps_same_number_pulls_when_the_alias_is_reclaimed(renamed, next_owner):
    s, db, state = renamed
    db.run("DELETE FROM repositories")
    # The first pass predates the creation of the second owner's pull.
    original, second = "2026-01-01 12:00:00", "2026-01-03 12:00:00"
    db.run("UPDATE prs SET first_seen=?", original)
    db.run(
        "INSERT INTO prs(repo, number, title, state, repo_id, author, url, created, updated, first_seen, last_seen) "
        "VALUES (?, 1, 'second owner', 'open', 2, 'test', '', '2026-01-03', '', ?, '')",
        SHOP,
        second,
    )
    first = SHOP if next_owner == 1 else STORE
    state.update(open=[found(1)], ended={}, names={SHOP: (SHOP, next_owner), STORE: (first, 1)})
    state["passes"].append(published("after", "03"))
    sweep.run(db, s)
    assert actions(db) == {"first": first, "after": SHOP}
    row = db.one("SELECT * FROM prs WHERE repo_id=2 AND number=1")
    assert row and row["first_seen"] == second and row["state"] == "unavailable"
    assert db.one("SELECT first_seen FROM prs WHERE repo_id=1")["first_seen"] == original

    state["names"][MARKET] = (MARKET, 2)
    state["open"].append({**found(1), "repo": MARKET, "url": f"https://github.com/{MARKET}/pull/1"})
    for _ in range(2):
        sweep.run(db, s)
        rows = {r["repo_id"]: r for r in db.all("SELECT * FROM prs WHERE number=1")}
        assert rows[1]["repo"] == first and rows[1]["first_seen"] == original
        assert rows[2]["repo"] == MARKET and rows[2]["first_seen"] == second
        assert rows[2]["state"] == "open"
        assert rows[next_owner]["repo"] == SHOP
        assert not db.one("SELECT * FROM prs WHERE repo LIKE '@unavailable/%'")


def test_rejected_identity_clears_checks_on_a_legacy_alias_pull(renamed, monkeypatch):
    s, db, state = renamed
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET repo_id=NULL")
    db.run(
        "INSERT INTO prs(repo, number, title, checks, failing, repo_id, author, url, created, updated, first_seen, last_seen) "
        "VALUES (?, 9, 'saved', 'green', 'old', 2, 'test', '', '', '', '', '')",
        SHOP,
    )
    state["names"][SHOP] = (SHOP, 2)
    state["open"] = [found(9, title="unverified")]

    def unavailable(*_):
        raise TimeoutError("lookup failed")

    monkeypatch.setattr(sweep.github, "repository", unavailable)
    sweep.run(db, s)
    assert db.one("SELECT 1 FROM unresolved_names WHERE repo=?", SHOP)
    assert tuple(db.one("SELECT title, checks, failing FROM prs WHERE number=9")) == (
        "saved",
        "",
        "",
    )


def test_rejected_alias_does_not_clear_a_fresh_destination_read(renamed):
    s, db, state = renamed
    state.update(
        names={STORE: (STORE, 1), SHOP: (SHOP, 1)},
        open=[{**found(9), "repo": STORE}, found(9, title="unverified")],
    )
    sweep.run(db, s)
    assert tuple(db.one("SELECT repo, checks FROM prs WHERE number=9")) == (STORE, "green")


def test_unavailable_history_and_majors_show_a_label_without_a_link(watched, monkeypatch):
    s, db, state = watched
    major = {"repo": SHOP, "pr": 1, "url": found(1)["url"], "package": "widget"}
    bump = record("bump", report={"majors": [major]})
    state["passes"].append({**bump, "_time": "2026-01-03T12:00:00Z"})
    sweep.run(db, s)
    state["names"][SHOP] = (SHOP, 2)

    def missing(*_):
        raise inaccessible(404)

    monkeypatch.setattr(sweep.github, "repository", missing)
    sweep.run(db, s)
    assert actions(db) == {"first": "@unavailable/1"}
    client = TestClient(create_app(s, db))
    for path in (
        "/history",
        "/",
        "/newsletters/bump",
        "/api/v1/history",
        "/api/v1/needs",
        "/api/v1/newsletters/bump",
    ):
        response = client.get(path)
        assert response.status_code == 200
        assert "@unavailable/" not in response.text and "Unavailable repository" in response.text
    assert client.get("/api/v1/needs").json()["majors"][0]["url"] is None
    assert client.get("/api/v1/history").json()["items"][0]["url"] is None


@pytest.mark.parametrize("next_owner", [1, 3])
@pytest.mark.parametrize("redirect", [False, True])
def test_mixed_legacy_name_without_an_alias_does_not_block_incoming_pulls(
    watched, next_owner, redirect
):
    s, db, state = watched
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET state = 'closed', first_seen = '2026-01-01 00:01:00'")
    insert = (
        "INSERT INTO prs(repo, number, title, state, repo_id, author, url, created, updated, first_seen, last_seen) "
        "VALUES (?, 9, 'legacy pull', 'closed', ?, 'test', '', '', '', ?, '')"
    )
    db.run(insert, SHOP, 2, "second")
    db.run(insert, STORE, next_owner, "arriving")
    assert not db.get("renames", {})
    destination = STORE if redirect else SHOP
    state.update(
        open=[found(9)], names={SHOP: (destination, next_owner), STORE: (destination, next_owner)}
    )
    state["passes"].append(published("new", "03"))
    for _ in range(2):
        sweep.run(db, s)
        rows = {r["repo_id"]: r for r in db.all("SELECT * FROM prs WHERE number=9")}
        assert rows[next_owner]["repo"] == destination
        assert rows[next_owner]["first_seen"] == "arriving"
        assert rows[next_owner]["state"] == "open"
        assert rows[2]["first_seen"] == "second" and rows[2]["repo"] != destination
        assert actions(db) == {
            "first": destination if next_owner == 1 else "@unavailable/1",
            "new": destination,
        }
        db = open_db(db.path)
    state["names"][MARKET] = (MARKET, 2)
    state["open"].append({**found(9), "repo": MARKET, "url": f"https://github.com/{MARKET}/pull/9"})
    sweep.run(db, s)
    assert tuple(db.one("SELECT repo, first_seen FROM prs WHERE repo_id=2")) == (MARKET, "second")
    assert (
        db.one("SELECT first_seen FROM prs WHERE number=1")["first_seen"] == "2026-01-01 00:01:00"
    )
    if next_owner == 3:
        depot = "acme/depot"
        state["names"][depot] = (depot, 1)
        state["open"].append(
            {**found(1), "repo": depot, "url": f"https://github.com/{depot}/pull/1"}
        )
        sweep.run(db, s)
        assert actions(db) == {"first": depot, "new": destination}


@pytest.mark.parametrize("locate", [True, False])
def test_outcome_from_a_new_owner_cannot_leave_a_green_actionable_pull(
    watched, monkeypatch, locate
):
    s, db, state = watched
    client = TestClient(create_app(s, db), follow_redirects=False)
    [old] = forms(client, "/pr/acme/shop/1")
    assert db.one("SELECT checks FROM prs")["checks"] == "green"
    state.update(open=[], names={SHOP: (SHOP, 2), STORE: (STORE, 1)})

    def unavailable(name, _token):
        if locate and name == 1:
            return {"repo": STORE, "repo_id": 1}
        raise TimeoutError("metadata unavailable")

    monkeypatch.setattr(sweep.github, "repository", unavailable)
    sweep.run(db, s)
    row = db.one("SELECT repo, checks, failing, state FROM prs WHERE repo_id=1")
    assert tuple(row) == (STORE if locate else SHOP, "", "", "open")
    assert client.post("/delegate", data=old).status_code == 409
    assert not client.get("/delegations").json()


def test_conflicting_outcome_and_metadata_block_presses_until_next_confirmation(
    watched, monkeypatch
):
    s, db, state = watched
    client = TestClient(create_app(s, db), follow_redirects=False)
    [old] = forms(client, "/pr/acme/shop/1")
    state.update(open=[], names={SHOP: (SHOP, 2), STORE: (STORE, 1)})
    state["passes"].append(published("uncertain", "03"))
    with monkeypatch.context() as m:
        m.setattr(sweep.github, "repository", lambda *_: {"repo": SHOP, "repo_id": 1})
        sweep.run(db, s)
    assert client.post("/delegate", data=old).status_code == 409
    assert "uncertain" not in actions(db)
    state["open"] = [found(1)]
    sweep.run(db, s)
    assert actions(db) == {"first": STORE, "uncertain": SHOP}
    [fresh] = forms(client, "/pr/acme/shop/1")
    assert client.post("/delegate", data=fresh).status_code == 303


@pytest.mark.parametrize("outcome", ["error", "closed", "legacy"])
def test_conflicting_locations_withhold_existing_work_until_confirmed(watched, outcome):
    s, db, state = watched
    client = TestClient(create_app(s, db), follow_redirects=False)
    [old] = forms(client, "/pr/acme/shop/1")
    assert client.post("/delegate", data=old).status_code == 303
    if outcome == "legacy":
        db.run("UPDATE prs SET repo_id=NULL")
    state.update(
        names={SHOP: (SHOP, 2), MARKET: (MARKET, 2), STORE: (STORE, 1)},
        open=[{**found(9), "repo": MARKET, "url": f"https://github.com/{MARKET}/pull/9"}],
        ended={1: "error" if outcome == "error" else "closed"},
    )
    sweep.run(db, s)
    row = db.one("SELECT state, checks FROM prs WHERE repo=?", SHOP)
    assert tuple(row) == ("open", "")
    assert not client.get("/delegations").json()
    assert client.post("/delegate", data=old).status_code == 409
    assert db.one("SELECT checks FROM prs WHERE repo=?", MARKET)["checks"] == "green"

    state.update(
        names={SHOP: (SHOP, 2), MARKET: (SHOP, 2), STORE: (STORE, 1)}, open=[found(1)], ended={}
    )
    sweep.run(db, s)
    assert [r["repo"] for r in client.get("/delegations").json()] == [STORE]
    assert actions(db) == {"first": STORE}


@pytest.mark.parametrize("alias", [False, True])
@pytest.mark.parametrize("upgrade", [False, True])
def test_mixed_name_withholds_old_delegations_before_confirmation(
    watched, monkeypatch, alias, upgrade
):
    s, db, state = watched
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET state='closed'")
    db.run(
        "INSERT INTO prs(repo,number,title,state,repo_id,author,url,created,updated,first_seen,last_seen) "
        "VALUES (?,9,'other owner','closed',2,'test','','','','','')",
        SHOP,
    )
    if alias:
        db.put("renames", {MARKET: SHOP})
    db.run(
        "INSERT INTO delegations(repo,pr,key,time) VALUES (?,1,'pr',datetime('now')), "
        "(?,7,'pr',datetime('now'))",
        SHOP.upper(),
        STORE,
    )
    if upgrade:
        db.run("ALTER TABLE passes DROP COLUMN generation")
        db = open_db(db.path)
    client = TestClient(create_app(s, db))
    assert [r["repo"] for r in client.get("/delegations").json()] == [STORE]

    def timeout(*_):
        raise TimeoutError("temporary failure")

    state.update(open=[], passes=[])
    with monkeypatch.context() as m:
        m.setattr(sweep.github, "repository", timeout)
        sweep.run(db, s)
    assert [r["repo"] for r in client.get("/delegations").json()] == [STORE]
    assert db.one("SELECT revision FROM delegations WHERE repo=?", SHOP)["revision"] == ""


@pytest.mark.parametrize("destination", [SHOP, MARKET])
def test_mixed_history_follows_known_pull_ids_but_detaches_unidentified_decisions(
    watched, destination
):
    s, db, state = watched
    state["survey"] = [marked_item("issue", 5, "open", BODY)]
    reply = {"repo": SHOP, "pr": 1, "action": "left", "why": "rec-1 deferred"}
    state["passes"].append(record("reply", [reply]))
    state["passes"].append(record("whole", [{**reply, "why": "rec: deferred"}]))
    state["passes"].append(record("bare", [{**reply, "why": "rec"}]))
    sweep.run(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    [old] = forms(client, "/pr/acme/shop/1")
    assert client.post("/delegate", data=old).status_code == 303
    web = "/recommendations/done"
    path = "/recommendations/acme/shop/5/"
    [mark] = forms(client, path + "1", web)
    assert client.post(web, data=mark).status_code == 303
    [second] = forms(client, path + "2", web)
    assert client.post(web, data=second).status_code == 303
    [undo] = forms(client, path + "2", web)
    assert client.post(web, data=undo).status_code == 303
    [issue] = forms(client, path + "2")
    assert client.post("/delegate", data=issue).status_code == 303
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET state='closed'")
    db.run(
        "INSERT INTO prs(repo, number, title, state, repo_id, author, url, created, updated, first_seen, last_seen) "
        "VALUES (?, 9, 'another owner', 'closed', 2, 'test', '', '', '', 'second', ''), "
        "(?, 8, 'original owner', 'closed', 1, 'test', '', '', '', 'first', '')",
        SHOP,
        STORE,
    )
    state.update(
        names={SHOP: (destination, 2), STORE: (STORE, 1), MARKET: (destination, 2)},
        open=[found(1)],
    )
    state["passes"].insert(0, published("new", "03"))
    for _ in range(2):
        sweep.run(db, s)
        db = open_db(db.path)
        client = TestClient(create_app(s, db), follow_redirects=False)
        history = actions(db)
        assert history["first"] == STORE and history["new"] == destination
        assert history["reply"].startswith("@unavailable/")
        assert history["whole"].startswith("@unavailable/")
        assert history["bare"].startswith("@unavailable/")
        assert {(r["repo"], r["key"]) for r in client.get("/delegations").json()} == {(STORE, "pr")}
        assert db.one("SELECT repo FROM settled")["repo"].startswith("@unavailable/")
        assert db.one("SELECT repo FROM put_backs")["repo"].startswith("@unavailable/")
        assert not client.get("/api/v1/recommendations").json()["processed"]
        [need] = client.get("/api/v1/newsletters/first").json()["needs_you"]
        assert not need.get("delegate") and not need.get("url")
        assert client.post("/delegate", data=old).status_code == 409
        assert client.post("/delegate", data=issue).status_code == 409
        assert client.post(web, data=mark).status_code == 409
        assert client.post(web, data=undo).status_code == 409
        assert (
            client.post(
                "/delegate", data={k: v for k, v in old.items() if k != "repo_id"}
            ).status_code
            == 409
        )


@pytest.mark.parametrize(
    "change,keep_action,keep_press",
    [
        ({"when": "2026-01-01T00:30:00+01:00"}, False, False),
        ({"seen": "2025-12-31 23:59:59"}, False, False),
        ({"when": "2026-02-30T00:00:00Z"}, False, False),
        ({"created": "invalid"}, False, False),
        ({"seen": ""}, False, False),
        ({"head": "def"}, True, False),
        ({"revision": "", "head": ""}, True, False),
        ({"when": "2025-12-31T23:00:00-01:00"}, True, True),
    ],
)
def test_overwritten_legacy_pull_needs_consistent_dates_and_revision(
    watched, change, keep_action, keep_press
):
    created = change.get("created", "2026-01-01T00:00:00Z")
    seen = change.get("seen", "2026-01-01 12:00:00")
    when = change.get("when", "2026-01-02T00:00:00Z")
    head = change.get("head", "abc")
    revision = change.get("revision", "abc")
    s, db, state = watched
    # An old reader overwrote shop#1 in place, leaving shop#2 on the first owner.
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET repo_id=2, created=?, first_seen=?, head_sha=?", created, seen, head)
    db.run(
        "INSERT INTO prs(repo, number, title, state, repo_id, author, url, created, updated, first_seen, last_seen) "
        "VALUES (?, 2, 'first owner', 'closed', 1, 'test', '', '', '', '', '')",
        SHOP,
    )
    db.run("UPDATE actions SET time=?", when)
    state["passes"][0]["_time"] = when
    db.run(
        "INSERT INTO delegations(repo, pr, key, time, revision) VALUES (?, 1, 'pr', ?, ?)",
        SHOP,
        when,
        revision,
    )
    state.update(names={SHOP: (SHOP, 2), STORE: (STORE, 1)}, open=[found(1)])
    for _ in range(2):
        sweep.run(db, s)
        action = actions(db)["first"]
        press = db.one("SELECT repo FROM delegations")["repo"]
        assert action == SHOP if keep_action else action.startswith("@unavailable/")
        assert press == SHOP if keep_press else press.startswith("@unavailable/")


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("alias", [True, False])
def test_inaccessible_mixed_name_recovers_each_identity_after_restart(
    watched, monkeypatch, status, alias
):
    s, db, state = watched
    if alias:
        state.update(names={SHOP: (STORE, 1), STORE: (STORE, 1)})
        sweep.run(db, s)
    name = STORE if alias else SHOP
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET first_seen='2026-01-01 01:00:00'")
    db.run(
        "INSERT INTO prs(repo, number, title, repo_id, author, url, created, updated, first_seen, last_seen) "
        "VALUES (?, 2, 'second owner', 2, 'test', '', '2026-01-01', '', '2026-01-01 02:00:00', ''), "
        "(?, 3, 'unknown', NULL, 'test', '', '', '', '', '')",
        name,
        name,
    )
    state.update(open=[], ended={1: "error", 2: "error", 3: "error"})

    def missing(*_):
        raise inaccessible(status)

    with monkeypatch.context() as m:
        m.setattr(sweep.github, "repository", missing)
        sweep.run(db, s)
    assert actions(db)["first"] == "@unavailable/1"
    assert db.one("SELECT repo FROM prs WHERE number=2")["repo"] == "@unavailable/2"
    assert db.one("SELECT repo FROM prs WHERE number=3")["repo"].startswith("@unavailable/mixed/")

    db = open_db(db.path)
    state.update(
        open=[{**found(1), "repo": MARKET, "url": f"https://github.com/{MARKET}/pull/1"}, found(2)],
        ended={},
        names={MARKET: (MARKET, 1), SHOP: (SHOP, 2)},
    )
    for _ in range(2):
        sweep.run(db, s)
        assert actions(db)["first"] == MARKET
        rows = db.all("SELECT repo, first_seen, repo_id FROM prs ORDER BY number")
        assert len(rows) == 3
        assert tuple(rows[0]) == (MARKET, "2026-01-01 01:00:00", 1)
        assert tuple(rows[1]) == (SHOP, "2026-01-01 02:00:00", 2)
        assert rows[2]["repo_id"] is None and rows[2]["repo"].startswith("@unavailable/")


@pytest.mark.parametrize("outcome", ["closed", "open"])
@pytest.mark.parametrize("destination", [SHOP, MARKET])
def test_mixed_name_unknown_pull_cannot_use_another_owners_outcome(
    watched, monkeypatch, outcome, destination
):
    s, db, state = watched
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET state='closed'")
    db.run(
        "INSERT INTO prs(repo, number, title, state, repo_id, author, url, created, updated, first_seen, last_seen) "
        "VALUES (?, 2, 'other', 'closed', 2, 'test', '', '', '', '', ''), "
        "(?, 3, 'unknown', 'open', NULL, 'test', '', '', '', '', ''), "
        "(?, 4, 'unknown', 'open', NULL, 'test', '', '', '', '', '')",
        SHOP,
        SHOP,
        SHOP,
    )
    state.update(open=[], names={SHOP: (destination, 2)}, ended={3: outcome, 4: outcome})
    reads = []
    pull = sweep.github.pull

    def read(*args):
        reads.append(args)
        return pull(*args)

    def timeout(*_):
        raise TimeoutError("unavailable metadata")

    monkeypatch.setattr(sweep.github, "repository", timeout)
    monkeypatch.setattr(sweep.github, "pull", read)
    sweep.run(db, s)
    assert len(reads) == 1
    rows = db.all("SELECT repo, title, state, repo_id FROM prs WHERE number IN (3,4)")
    assert len(rows) == 2
    for row in rows:
        assert row["repo"].startswith("@unavailable/mixed/")
        assert (row["title"], row["state"], row["repo_id"]) == ("unknown", "unavailable", None)
    assert actions(db)["first"] == "@unavailable/1"


@pytest.mark.parametrize("overlap", [False, True])
@pytest.mark.parametrize("destination", [SHOP, MARKET])
@pytest.mark.parametrize("startup", [False, True])
def test_old_alias_with_replacement_pulls_separates_actions_and_blocks_old_decisions(
    renamed, startup, destination, overlap
):
    s, db, state = renamed
    # The earlier reader applied renames to actions and presses, leaving
    # the original link only in the pass report and the cached issue.
    db.run("DELETE FROM repositories")
    insert = (
        "INSERT INTO prs(repo,number,title,state,repo_id,author,url,created,updated,first_seen,last_seen) "
        "VALUES (?,9,'old pull','closed',?,'test','','2026-01-03','','2026-01-03','')"
    )
    db.run(insert, SHOP, 2)
    if overlap:
        db.run(insert, STORE, 1)
    url = found(9)["url"]
    need = {"key": "plan", "title": "review", "url": url, "actions": [{"url": url + "#discussion"}]}
    action = {"repo": SHOP, "pr": 9, "action": "left", "why": "review"}
    old = {**record("old", [action], {"needs_you": [need]}), "_time": "2026-01-04T12:00:00Z"}
    state["passes"].append(old)
    assert sweep.store_pass(db, old)
    assert actions(db) == {"first": STORE, "old": STORE}
    db.run(
        "INSERT INTO delegations(repo,pr,key,time,revision) VALUES (?,9,'pr',datetime('now'),'abc')",
        STORE,
    )
    db.run("INSERT INTO settled(repo,pr,n,time) VALUES (?,5,1,'2026-01-04')", STORE)
    db.run("INSERT INTO put_backs VALUES (?,5,2,'section','2026-01-04')", STORE)
    issue = {**marked_item("issue", 5, "open", BODY), "repo": STORE}
    db.put("recommendations", {"items": [issue]})
    if startup:
        db.run("ALTER TABLE passes DROP COLUMN generation")
        db.run("ALTER TABLE passes DROP COLUMN unwatched")
        db.run("DROP TABLE repositories")
        db.run("DROP TABLE unresolved_names")
        db.run("DROP TABLE reused_names")
        db = open_db(db.path)
    else:
        sweep.Ownership(db, s)
    report = views.read_report(db, db.one("SELECT * FROM passes WHERE id='old'"))
    [need] = report["needs_you"]
    assert need["_blocked"] and not need["url"] and not need["actions"][0]["url"]
    assert not db.get("recommendations", {})["items"]
    for table in ("delegations", "settled", "put_backs"):
        row = db.one(f"SELECT repo FROM {table}")  # nosec B608
        assert row["repo"].startswith("@unavailable/")
    assert not TestClient(create_app(s, db)).get("/delegations").json()
    state.update(
        open=[found(9)],
        names={SHOP: (destination, 2), STORE: (STORE, 1), MARKET: (destination, 2)},
        ended={},
    )
    state["passes"].append({**old, "id": "new", "_time": "2026-01-05T12:00:00Z"})
    for _ in range(2):
        sweep.run(db, s)
        db = open_db(db.path)
        history = actions(db)
        assert history["first"] == STORE and history["new"] == destination
        assert (
            history["old"].startswith("@unavailable/") if overlap else history["old"] == destination
        )
        old_report = views.read_report(db, db.one("SELECT * FROM passes WHERE id='old'"))
        assert not old_report["needs_you"][0]["url"]
        fresh = views.read_report(db, db.one("SELECT * FROM passes WHERE id='new'"))
        assert fresh["needs_you"][0]["url"] == f"https://github.com/{destination}/pull/9"

    # A later owner takes the original spelling while the recovered action
    # and the first verified pass follow ID 2 together, even on replay.
    depot = "acme/depot"
    state["names"].update({SHOP: (SHOP, 3), MARKET: (depot, 2), depot: (depot, 2)})
    state["open"] = [
        {**found(9), "repo": depot, "url": f"https://github.com/{depot}/pull/9"},
        found(9),
    ]
    state["passes"].append({**old, "id": "latest", "_time": "2026-01-06T12:00:00Z"})
    for _ in range(2):
        sweep.run(db, s)
        history = actions(db)
        assert history["first"] == STORE and history["latest"] == SHOP
        assert history["new"] == depot
        assert history["old"].startswith("@unavailable/") if overlap else history["old"] == depot


@pytest.mark.parametrize(
    "report",
    [
        "{",
        "null",
        '{"needs_you":null,"handwritten":[null,3]}',
        '{"needs_you":"wrong","majors":[{"url":true}]}',
        '{"needs_you":[{"url":"https://github.com/acme/store/pull/9"}]}',
        '{"needs_you":[{"repo":"acme/store","url":"https://github.com/acme/shop/pull/9"}]}',
    ],
)
def test_malformed_or_contradictory_alias_evidence_stays_detached_on_startup(renamed, report):
    _, db, _ = renamed
    db.run("DELETE FROM repositories")
    db.run(
        "INSERT INTO prs(repo,number,title,state,repo_id,author,url,created,updated,first_seen,last_seen) "
        "VALUES (?,9,'old pull','closed',2,'test','','2026-01-01','','2026-01-01','')",
        SHOP,
    )
    db.run("UPDATE actions SET pr=9")
    db.run("UPDATE passes SET report=?", report)
    db.run("ALTER TABLE passes DROP COLUMN generation")
    db = open_db(db.path)
    assert actions(db)["first"].startswith("@unavailable/mixed/")


def test_confirmed_reader_bindings_survive_another_legacy_alias_pull(renamed):
    s, db, _ = renamed
    db.run(
        "INSERT INTO prs(repo,number,title,state,repo_id,author,url,created,updated,first_seen,last_seen) "
        "VALUES (?,9,'stale pull','closed',2,'test','','2026-01-03','','2026-01-03','')",
        SHOP,
    )
    db.run("INSERT INTO settled(repo,pr,n,time) VALUES (?,5,1,'2026-01-04')", STORE)
    db = open_db(db.path)
    sweep.run(db, s)
    assert db.one("SELECT repo FROM settled")["repo"] == STORE
    report = views.read_report(db, db.one("SELECT * FROM passes WHERE id='first'"))
    assert report["needs_you"][0]["url"] == f"https://github.com/{STORE}/pull/1"


@pytest.fixture
def incomplete_alias(renamed):
    """The old alias predates repository IDs, but a later read identified shop#9."""
    s, db, state = renamed
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET repo_id=NULL")
    db.run(
        "INSERT INTO prs(repo,number,title,state,repo_id,author,url,created,updated,first_seen,last_seen) "
        "VALUES (?,9,'later pull','closed',2,'test','','2026-01-03','','2026-01-03','')",
        SHOP,
    )
    action = {"repo": SHOP, "pr": 9, "action": "left", "why": "review"}
    report = {"needs_you": [{"key": "plan", "title": "review", "url": found(9)["url"]}]}
    old = {**record("old", [action], report), "_time": "2026-01-04T12:00:00Z"}
    state["passes"].append(old)
    assert sweep.store_pass(db, old)
    issue = {**marked_item("issue", 5, "open", BODY), "repo": STORE}
    db.put("recommendations", {"items": [issue]})
    client = TestClient(create_app(s, db), follow_redirects=False)
    [done] = forms(client, "/recommendations/acme/store/5/1", "/recommendations/done")
    [delegate] = forms(client, "/recommendations/acme/store/5/2")
    assert "repo_id" not in done and "repo_id" not in delegate
    assert client.post("/recommendations/done", data=done).status_code == 303
    [undo] = forms(client, "/recommendations/acme/store/5/1", "/recommendations/done")
    assert client.post("/delegate", data=delegate).status_code == 303
    state["names"][SHOP] = (SHOP, 2)
    return s, db, state, undo, delegate


@pytest.mark.parametrize("order", [(SHOP, STORE), (STORE, SHOP)])
@pytest.mark.parametrize("target", ["unknown", "absent", "same"])
@pytest.mark.parametrize("startup", [True, False])
def test_alias_waits_for_an_unknown_destination_before_serving_old_presses(
    incomplete_alias, order, target, startup
):
    s, db, state, undo, delegate = incomplete_alias
    if target == "absent":
        db.run("DELETE FROM prs WHERE repo=?", STORE)
    if target == "same":
        state["names"] = {SHOP: (STORE, 2), STORE: (STORE, 2)}
    if startup:
        db.run("ALTER TABLE passes DROP COLUMN generation")
        db = open_db(db.path)
    else:
        sweep.Ownership(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    assert not client.get("/delegations").json()
    assert client.post("/delegate", data=delegate).status_code == 409
    assert client.post("/recommendations/done", data=undo).status_code == 409
    proof = sweep.Ownership(db, s)
    for name in order:
        assert proof.check(name)
    same = target == "same"
    for _ in range(2):
        db = open_db(db.path)
        for rec in state["passes"]:
            assert sweep.store_pass(db, rec)
        assert actions(db)["old"] == (STORE if same else SHOP)
        if target != "absent":
            assert actions(db)["first"] == STORE
        report = views.read_report(db, db.one("SELECT * FROM passes WHERE id='old'"))
        assert bool(report["needs_you"][0]["url"]) == same
        assert bool(client.get("/delegations").json()) == same
        assert (db.one("SELECT repo FROM settled")["repo"] == STORE) == same
    assert client.post("/recommendations/done", data=undo).status_code == (303 if same else 409)


@pytest.mark.parametrize("missing", [False, True])
def test_pending_alias_keeps_evidence_across_an_unreadable_target_and_other_repairs(
    incomplete_alias, monkeypatch, missing
):
    s, db, state, _, _ = incomplete_alias
    db.put("renames", {SHOP: STORE, "acme/old": "acme/new"})
    db.run(
        "INSERT INTO prs(repo,number,title,state,repo_id,author,url,created,updated,first_seen,last_seen) "
        "VALUES ('acme/old',1,'other','closed',3,'test','','','','',''), "
        "('acme/new',1,'other','closed',4,'test','','','','','')"
    )
    db.run("ALTER TABLE passes DROP COLUMN generation")
    db = open_db(db.path)
    assert db.one("SELECT 1 FROM reused_names WHERE name='acme/old'")
    assert not db.one("SELECT 1 FROM reused_names WHERE name=?", SHOP)
    initial = sweep.github.repository

    def unreadable(name, token):
        if name != STORE:
            return initial(name, token)
        if missing:
            raise inaccessible(404)
        raise TimeoutError("metadata unavailable")

    with monkeypatch.context() as m:
        m.setattr(sweep.github, "repository", unreadable)
        assert sweep.Ownership(db, s).check(SHOP) == missing
        assert not TestClient(create_app(s, db)).get("/delegations").json()
    db = open_db(db.path)
    assert sweep.Ownership(db, s).check(SHOP)
    for rec in state["passes"]:
        assert sweep.store_pass(db, rec)
    assert actions(db)["old"] == SHOP
    assert db.one("SELECT repo FROM settled")["repo"].startswith("@unavailable/")


def test_a_new_location_cannot_move_the_only_alias_evidence_before_repair(
    incomplete_alias, monkeypatch
):
    s, db, state, _, _ = incomplete_alias
    state["names"].update({SHOP: (MARKET, 2), MARKET: (MARKET, 2)})
    incoming = {"repo": MARKET, "repo_id": 2}

    def timeout(*_):
        raise TimeoutError("temporary failure")

    with monkeypatch.context() as m:
        m.setattr(sweep.github, "repository", timeout)
        assert not sweep.Ownership(db, s).check(MARKET, incoming)
    assert db.one("SELECT repo FROM prs WHERE repo_id=2")["repo"] == SHOP
    db = open_db(db.path)
    assert sweep.Ownership(db, s).check(MARKET, incoming)
    for rec in state["passes"]:
        assert sweep.store_pass(db, rec)
    assert actions(db) == {"first": STORE, "old": MARKET}
    assert db.one("SELECT repo FROM prs WHERE repo_id=2")["repo"] == MARKET


def test_a_target_outcome_after_metadata_timeout_resolves_the_group_before_saving(
    incomplete_alias, monkeypatch
):
    s, db, _, _, _ = incomplete_alias
    db.run("UPDATE prs SET state='open' WHERE repo=?", STORE)

    def timeout(*_):
        raise TimeoutError("temporary failure")

    with monkeypatch.context() as m:
        m.setattr(sweep.github, "repository", timeout)
        sweep.run(db, s)
    assert actions(db)["old"] == "@unavailable/2"
    assert db.one("SELECT repo FROM settled")["repo"].startswith("@unavailable/")
    db = open_db(db.path)
    assert sweep.Ownership(db, s).check(SHOP)
    assert actions(db)["old"] == SHOP
    assert actions(db)["first"] == STORE


@pytest.mark.parametrize("order", [(SHOP, STORE), (STORE, SHOP)])
@pytest.mark.parametrize("target", ["known", "unknown", "absent", "overlap", "same", "same-empty"])
@pytest.mark.parametrize("startup", [True, False])
def test_a_pull_without_an_id_at_an_alias_requires_both_owners(
    incomplete_alias, order, target, startup
):
    s, db, state, undo, delegate = incomplete_alias
    db.run("UPDATE prs SET repo_id=NULL WHERE repo=?", SHOP)
    if target in ("known", "overlap", "same"):
        db.run("UPDATE prs SET repo_id=1 WHERE repo=?", STORE)
    if target in ("absent", "same-empty"):
        db.run("DELETE FROM prs WHERE repo=?", STORE)
    if target == "overlap":
        db.run(
            "INSERT INTO prs(repo,number,title,state,repo_id,author,url,created,updated,first_seen,last_seen) "
            "VALUES (?,9,'original','closed',1,'test','','2026-01-02','','2026-01-02','')",
            STORE,
        )
    same = target.startswith("same")
    if same:
        state["names"][SHOP] = (STORE, 1)
    db.run(
        "INSERT INTO delegations(repo,pr,key,time,revision) VALUES (?,9,'pr',datetime('now'),'abc')",
        STORE,
    )
    if startup:
        db.run("ALTER TABLE passes DROP COLUMN generation")
        db = open_db(db.path)
    else:
        sweep.Ownership(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    assert not client.get("/delegations").json()
    assert client.post("/delegate", data=delegate).status_code == 409
    assert client.post("/recommendations/done", data=undo).status_code == 409
    proof = sweep.Ownership(db, s)
    for name in order:
        assert proof.check(name)
    for _ in range(2):
        db = open_db(db.path)
        for rec in state["passes"]:
            assert sweep.store_pass(db, rec)
        old = actions(db)["old"]
        assert old == STORE if same else old.startswith("@unavailable/mixed/")
        assert bool(client.get("/delegations").json()) == same
        assert (db.one("SELECT repo FROM settled")["repo"] == STORE) == same
        row = db.one("SELECT repo,repo_id FROM prs WHERE title='later pull'")
        if same:
            assert tuple(row) == (STORE, 1)
        else:
            assert row["repo"].startswith("@unavailable/") and row["repo_id"] is None
        report = views.read_report(db, db.one("SELECT * FROM passes WHERE id='old'"))
        assert bool(report["needs_you"][0]["url"]) == same
    assert client.post("/recommendations/done", data=undo).status_code == (303 if same else 409)


@pytest.mark.parametrize("unavailable", [False, True])
def test_one_unidentified_alias_keeps_the_group_blocked_until_a_read(
    incomplete_alias, monkeypatch, unavailable
):
    s, db, state, _, _ = incomplete_alias
    db.run("UPDATE prs SET repo_id=2 WHERE repo=?", STORE)
    db.put("renames", {SHOP: STORE, MARKET: STORE})
    db.run(
        "INSERT INTO prs(repo,number,title,state,repo_id,author,url,created,updated,first_seen,last_seen) "
        "VALUES (?,7,'unidentified','open',NULL,'test','','2026-01-02','','2026-01-02','')",
        MARKET,
    )
    state["names"] = {SHOP: (STORE, 2), STORE: (STORE, 2), MARKET: (MARKET, 3)}
    db.run("ALTER TABLE passes DROP COLUMN generation")
    db = open_db(db.path)
    initial = sweep.github.repository

    def unreadable(name, token):
        if name != MARKET:
            return initial(name, token)
        if unavailable:
            raise inaccessible(404)
        raise TimeoutError("alias lookup failed")

    with monkeypatch.context() as m:
        m.setattr(sweep.github, "repository", unreadable)
        assert sweep.Ownership(db, s).check(STORE) == unavailable
        assert not TestClient(create_app(s, db)).get("/delegations").json()
        if not unavailable:
            assert db.one("SELECT repo FROM settled")["repo"] == STORE
            assert not db.one("SELECT 1 FROM reused_names")
    db = open_db(db.path)
    assert sweep.Ownership(db, s).check(MARKET)
    assert db.one("SELECT repo FROM settled")["repo"].startswith("@unavailable/")
    assert actions(db)["old"] == STORE


def test_unknown_alias_pull_cannot_require_credentials_for_a_removed_destination(
    incomplete_alias, monkeypatch
):
    s, db, _, _, _ = incomplete_alias
    db.run("UPDATE prs SET repo_id=NULL WHERE repo=?", SHOP)
    db.run("UPDATE prs SET repo='outside/store', repo_id=1 WHERE repo=?", STORE)
    db.run("UPDATE actions SET repo='outside/store' WHERE repo=?", STORE)
    db.put("renames", {SHOP: "outside/store"})

    def no_lookup(*_):
        pytest.fail("no token for the removed destination")

    monkeypatch.setattr(sweep.github, "repository", no_lookup)
    assert sweep.Ownership(db, s).check(SHOP, {"repo": SHOP, "repo_id": 2})
    assert actions(db)["old"].startswith("@unavailable/mixed/")
