"""A repository can take a name that previously belonged to another one."""

from dataclasses import replace

import pytest
import test_app
from fastapi.testclient import TestClient
from prwatch import config, sweep, views
from prwatch.db import open_db
from prwatch.web import create_app
from test_app import BODY, found, marked_item, record
from test_shown import forms

env = test_app.env


def test_reusing_a_renamed_repositorys_name_keeps_old_and_new_work_separate(env, monkeypatch):
    _, db, state = env
    monkeypatch.setenv("PRWATCH_RECOMMEND", "survey")
    s = config.load()
    shop, store = "acme/shop", "acme/store"
    survey = [marked_item("issue", 5, "open", BODY)]
    monkeypatch.setattr(sweep.github, "marked", lambda *_: survey)
    # Both repositories will have the same pull number, head, issue number and sections.
    state["open"] = [found(1)]
    need = {"url": found(1)["url"], "key": "plan", "title": "First plan"}
    act = {"repo": shop, "pr": 1, "action": "fixed", "why": "original"}
    old = record("old", [act], {"needs_you": [need]})
    state["passes"] = [old]
    sweep.run(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    [pull] = forms(client, "/pr/acme/shop/1")
    [decision] = forms(client, "/recommendations/acme/shop/5/1")
    [plan] = forms(client, "/")
    assert client.post("/delegate", data=plan).status_code == 303

    state["renamed"] = store
    state["open"] = [{**found(1), "repo": store, "url": f"https://github.com/{store}/pull/1"}]
    survey[0] = {**survey[0], "repo": store, "url": f"https://github.com/{store}/issues/5"}
    sweep.run(db, s)
    assert db.get("renames", {}) == {shop: store}
    assert client.get("/delegations").json()[0]["repo"] == store

    del state["renamed"]
    state["ids"] = {shop: 2}
    state["open"].append(found(1))
    survey.append(marked_item("issue", 5, "open", BODY))
    # Replay the earlier pass after the new one. Publication time need not be arrival order.
    fresh = record("fresh", [{**act, "repo": shop.upper(), "why": "replacement"}])
    fresh["_time"] = "2026-01-02T06:39:00Z"
    state["passes"] = [fresh, old]
    sweep.run(db, s)
    assert db.get("renames", {}) == {}
    assert [(r["repo"], r["repo_id"]) for r in views.open_prs(db)] == [(shop, 2), (store, 1)]
    for repo, why in ((shop, "replacement"), (store, "original")):
        history = client.get("/api/v1/history", params={"repo": repo, "pr": 1}).json()
        assert [i["why"] for i in history["items"]] == [why]
    [current] = forms(client, "/")
    assert current["repo"] == store and current["repo_id"] == "1"
    assert client.get("/api/v1/needs").json()["needs_you"][0]["url"] == state["open"][0]["url"]
    assert client.get("/delegations").json()[0]["repo"] == store
    for stale in (pull, decision, plan):
        assert client.post("/delegate", data=stale).status_code == 409
    legacy = {"repo": shop, "pr": 1, "key": "pr", "revision": "abc"}
    assert client.post("/api/v1/delegate", json=legacy).status_code == 409
    [new_pull] = forms(client, "/pr/acme/shop/1")
    assert new_pull["repo_id"] == "2"
    assert client.post("/delegate", data=new_pull).status_code == 303
    choices = client.get("/api/v1/recommendations").json()["decisions"]
    buttons = {c["id"]: c["delegate"] for c in choices}
    assert set(buttons) == {f"{r}/5/{n}" for r in (shop, store) for n in (1, 2)}
    new = buttons[f"{shop}/5/1"]
    assert new["repo_id"] == 2 and new["delegated_text"] is None
    body = {k: new[k] for k in ("repo", "repo_id", "pr", "key", "revision")}
    assert client.post("/api/v1/delegate", json=body).status_code == 200
    sweep.run(open_db(db.path), s)
    assert {(d["repo"], d["key"]) for d in client.get("/delegations").json()} == {
        (store, "plan"),
        (shop, "pr"),
        (shop, "rec-1"),
    }


def test_only_a_confirmed_new_identity_ends_a_redirect_and_history_follows_later_moves(
    env, monkeypatch
):
    _, db, state = env
    monkeypatch.setenv("PRWATCH_RECOMMEND", "survey")
    s = config.load()
    survey = [marked_item("issue", 5, "open", BODY)]
    monkeypatch.setattr(sweep.github, "marked", lambda *_: survey)
    shop, store, market = "acme/shop", "acme/store", "acme/market"
    act = {"repo": shop, "pr": 1, "action": "fixed", "why": "original"}
    state["passes"] = [record("first", [act])]
    state["open"] = [found(1)]
    sweep.run(db, s)
    state["renamed"] = store
    state["open"] = [{**found(1), "repo": store}]
    sweep.run(db, s)
    del state["renamed"]
    state["open"].append(found(2))
    state["ended"][2] = "error"
    state["passes"].append(record("second", [{**act, "pr": 2}]))
    survey.append(marked_item("issue", 6, "open", BODY))
    sweep.run(db, s)
    assert db.get("renames", {}) == {shop: store}
    assert not db.one("SELECT 1 FROM prs WHERE repo = ?", shop)
    assert not db.one("SELECT 1 FROM actions WHERE pass_id = 'second'")
    assert [i["repo"] for i in db.get("recommendations", {})["items"]] == [store]

    state["ended"].clear()
    state["ids"] = {shop: 2}
    survey[0] = {**survey[0], "repo": store, "url": f"https://github.com/{store}/issues/5"}
    sweep.run(db, s)
    pull = sweep.github.pull

    def moved(repo, number, token):
        return pull(market if repo == store else repo, number, token)

    monkeypatch.setattr(sweep.github, "pull", moved)
    monkeypatch.setattr(sweep.github, "_get", lambda *_: {"full_name": market, "id": 1})
    state["open"][0] = {**found(1), "repo": market}
    sweep.run(db, s)
    assert db.get("renames", {}) == {store: market}
    assert {r["pass_id"]: r["repo"] for r in db.all("SELECT * FROM actions")} == {
        "first": market,
        "second": shop,
    }


def test_old_phone_button_stays_stale_after_the_original_pull_closes(env):
    settings, db, state = env
    shop, store = "acme/shop", "acme/store"
    state["open"] = [found(1)]
    sweep.run(db, settings)
    state["renamed"] = store
    state["open"] = [{**found(1), "repo": store}]
    sweep.run(db, settings)
    del state["renamed"]
    state["ids"] = {shop: 2}
    state["open"].append(found(1))
    sweep.run(db, settings)
    db.run("UPDATE prs SET state = 'closed' WHERE repo = ?", store)
    client = TestClient(create_app(settings, db))
    legacy = {"repo": shop, "pr": 1, "key": "pr", "revision": "abc"}
    assert client.post("/api/v1/delegate", json=legacy).status_code == 409
    assert client.get("/delegations").json() == []
    assert client.post("/api/v1/delegate", json={**legacy, "repo_id": 2}).status_code == 200


@pytest.fixture
def renamed(env):
    s, db, state = env
    act = {"repo": "acme/shop", "pr": 1, "action": "fixed", "why": "original"}
    state["passes"] = [record("old", [act])]
    sweep.run(db, s)
    state["renamed"] = "acme/store"
    state["open"] = [{**found(n), "repo": "acme/store"} for n in (1, 2)]
    sweep.run(db, s)
    del state["renamed"]
    assert db.get("renames", {}) == {"acme/shop": "acme/store"}
    return s, db, state


@pytest.mark.parametrize("source", ["survey", "pass"])
def test_reuse_with_no_open_pulls_at_the_old_name(renamed, monkeypatch, source):
    s, db, state = renamed
    calls = []

    def metadata(path, token):
        calls.append(path)
        assert token == s.token("acme")
        return {"full_name": "acme/shop", "id": 2}

    monkeypatch.setattr(sweep.github, "_get", metadata)
    if source == "survey":
        s = replace(s, recommend="survey")
        issue = marked_item("issue", 5, "open", BODY)
        monkeypatch.setattr(sweep.github, "marked", lambda *_: [issue])
        page = "/recommendations/acme/shop/5/1"
    else:
        act = {"repo": "acme/shop", "pr": 1, "action": "left", "why": "second"}
        need = {"url": found(1)["url"], "key": "plan", "title": "New plan"}
        new = record("new", [act], {"needs_you": [need]})
        new["_time"] = "2026-01-03T06:00:00Z"
        state["passes"].append(new)
        page = "/"
    sweep.run(db, s)
    assert calls == ["repos/acme/shop"]
    assert not db.one("SELECT 1 FROM prs WHERE repo = 'acme/shop'")
    assert db.one("SELECT repo FROM actions WHERE pass_id = 'old'")["repo"] == "acme/store"
    if source == "pass":
        assert db.one("SELECT repo FROM actions WHERE pass_id = 'new'")["repo"] == "acme/shop"
    client = TestClient(create_app(s, open_db(db.path)), follow_redirects=False)
    [button] = forms(client, page)
    assert (button["repo"], button["repo_id"]) == ("acme/shop", "2")
    assert client.post("/delegate", data=button).status_code == 303
    assert client.get("/delegations").json()[0]["repo"] == "acme/shop"


def test_an_unreadable_alias_does_not_bind_a_new_pass_until_confirmed(renamed, monkeypatch):
    s, db, state = renamed
    act = {"repo": "acme/shop", "pr": 2, "action": "left", "why": "waiting"}
    state["passes"].append(record("new", [act]))

    def unavailable(*_):
        raise TimeoutError("GitHub down")

    monkeypatch.setattr(sweep.github, "_get", unavailable)
    sweep.run(db, s)
    assert not db.one("SELECT 1 FROM actions WHERE pass_id = 'new'")
    assert db.get("renames", {}) == {"acme/shop": "acme/store"}
    monkeypatch.setattr(sweep.github, "_get", lambda *_: {"full_name": "acme/store", "id": 1})
    sweep.run(db, s)
    assert db.one("SELECT repo FROM actions WHERE pass_id = 'new'")["repo"] == "acme/store"


def test_a_direct_pull_identifies_the_current_owner_among_mixed_histories(env):
    s, db, state = env
    sweep.run(db, s)
    db.run("UPDATE prs SET state = 'closed'")
    state["ids"] = {"acme/shop": 2}
    state["open"] = [{**found(1), "repo": "acme/store"}, found(9)]
    sweep.run(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    [button] = forms(client, "/pr/acme/shop/9")
    assert button["repo_id"] == "2"
    legacy = {"repo": "acme/shop", "pr": 9, "key": "pr"}
    assert client.post("/api/v1/delegate", json=legacy).status_code == 409
    assert client.post("/delegate", data={**button, "repo_id": "1"}).status_code == 409
    assert client.post("/delegate", data=button).status_code == 303


def test_last_pull_closes_as_another_repository_takes_the_old_name(renamed, monkeypatch):
    s, db, state = renamed
    state["ids"] = {"acme/depot": 2}
    state["open"].append({**found(9), "repo": "acme/depot"})
    monkeypatch.setattr(sweep.github, "_get", lambda *_: {"full_name": "acme/store", "id": 1})
    sweep.run(db, s)
    state["open"].pop()
    state["ended"][9] = "closed"
    state["ids"]["acme/shop"] = 2
    pull = sweep.github.pull

    def moved(repo, number, token):
        row = pull(repo, number, token)
        return {**row, "repo": "acme/shop"} if repo == "acme/depot" else row

    monkeypatch.setattr(sweep.github, "pull", moved)
    monkeypatch.setattr(sweep.github, "_get", lambda *_: {"full_name": "acme/shop", "id": 2})
    for _ in range(2):
        sweep.run(db, s)
        assert db.get("renames", {}) == {"acme/depot": "acme/shop"}
        assert db.one("SELECT repo FROM actions WHERE pass_id = 'old'")["repo"] == "acme/store"
        row = db.one("SELECT repo, repo_id, state FROM prs WHERE number = 9")
        assert tuple(row) == ("acme/shop", 2, "closed")


@pytest.mark.parametrize("mixed", [False, True])
def test_old_alias_with_no_reliable_identity_waits_for_confirmation(renamed, mixed, monkeypatch):
    s, db, state = renamed
    # Upgrade with no pass bindings, no direct repository reads and incomplete pull history.
    db.run("ALTER TABLE passes DROP COLUMN generation")
    db.run("ALTER TABLE passes DROP COLUMN unwatched")
    db = open_db(db.path)
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET state = 'closed', repo_id = CASE WHEN ? THEN number END", mixed)

    def unavailable(*_):
        raise TimeoutError("GitHub down")

    state["ids"] = {"acme/shop": 3}
    state["open"] = [found(9)]
    act = {"repo": "acme/shop", "pr": 9, "action": "left", "why": "new owner"}
    state["passes"].append(record("new", [act]))
    with monkeypatch.context() as patch:
        patch.setattr(sweep.github, "_get", unavailable)
        sweep.run(db, s)
    assert db.get("renames", {}) == {"acme/shop": "acme/store"}
    assert not db.one("SELECT 1 FROM actions WHERE pass_id = 'new'")
    sweep.run(db, s)
    assert db.one("SELECT repo FROM actions WHERE pass_id = 'new'")["repo"] == "acme/shop"
    assert db.one("SELECT repo FROM actions WHERE pass_id = 'old'")["repo"] == "acme/store"


def test_unwatched_alias_allows_replays_and_other_accounts_to_progress(renamed, monkeypatch):
    s, db, state = renamed
    s = replace(s, owners=("other",), tokens={"other": "t" * 8})
    state["open"] = []
    # A different alias on the watched account failed but no new pass depends on it.
    db.put("renames", {**db.get("renames", {}), "other/fruits": "other/market"})

    def metadata(path, token):
        if path != "repos/other/fruits" or token != s.token("other"):
            pytest.fail("unwatched account")
        raise TimeoutError("GitHub down")

    monkeypatch.setattr(sweep.github, "_get", metadata)
    act = {"repo": "other/mall", "pr": 3, "action": "left", "why": "new item"}
    state["passes"].append(record("other", [act]))
    for unwatched in (False, True):
        if unwatched:
            state["passes"].append(record("unknown", [{**act, "repo": "acme/shop"}]))
        db.put("logs_read_at", 0)
        run = sweep.run(db, s)
        logs = db.one(
            "SELECT count, partial FROM run_sources WHERE run_id = ? AND name = 'loop records'", run
        )
        assert tuple(logs) == (2 + int(unwatched), False)
        assert db.get("logs_read_at", 0) > 0
        assert {r["pass_id"]: r["repo"] for r in db.all("SELECT * FROM actions")} == {
            "old": "acme/store",
            "other": "other/mall",
            **({"unknown": "@unavailable/acme/shop"} if unwatched else {}),
        }
