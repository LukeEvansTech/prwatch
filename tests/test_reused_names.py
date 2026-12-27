"""A repository can take a name that previously belonged to another one."""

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
