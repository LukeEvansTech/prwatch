"""Presses from older pages cannot act on a different owner of the same name."""

import pytest
import test_app
from fastapi.testclient import TestClient
from prwatch import config, sweep
from prwatch.web import create_app
from test_app import BODY, found, marked_item
from test_shown import forms

env = test_app.env


@pytest.fixture
def buttons(env, monkeypatch):
    _, db, state = env
    monkeypatch.setenv("PRWATCH_RECOMMEND", "survey")
    settings = config.load()
    state["ids"] = {"acme/shop": 2}
    state["open"] = [found(1)]
    monkeypatch.setattr(sweep.github, "marked", lambda *_: [marked_item("issue", 5, "open", BODY)])
    sweep.run(db, settings)
    client = TestClient(create_app(settings, db), follow_redirects=False)
    done = client.get("/api/v1/recommendations").json()["decisions"][0]["done"]
    del done["label"]
    return client, db, done


def test_decision_and_undo_check_the_owner_even_for_identical_sections(buttons):
    client, db, done = buttons
    phone = "/api/v1/recommendations/done"
    web = "/recommendations/done"
    db.run("UPDATE repositories SET reused = 1 WHERE repo = ?", done["repo"])
    legacy = {key: value for key, value in done.items() if key != "repo_id"}
    assert client.post(phone, json=legacy).status_code == 409
    stale = {**done, "repo_id": 1}
    assert client.post(phone, json=stale).status_code == 409
    assert client.post(web, data=stale).status_code == 409
    assert not db.one("SELECT 1 FROM settled")
    assert done["repo_id"] == 2
    assert client.post(phone, json=done).status_code == 200
    assert client.post(web, data={**stale, "undo": "1"}).status_code == 409
    assert db.one("SELECT 1 FROM settled")
    [undo] = forms(client, "/recommendations/acme/shop/5/1", web)
    assert undo["repo_id"] == "2" and undo["undo"] == "1"
    assert client.post(web, data=undo).status_code == 303
    assert not db.one("SELECT 1 FROM settled")


def test_buttons_require_positive_integer_ids_when_provided(buttons):
    client, db, done = buttons
    delegate = {"repo": "acme/shop", "pr": 1, "key": "pr"}
    for url, body in (("/delegate", delegate), ("/recommendations/done", done)):
        for bad in (False, True, -1, 0, None, "2", 1.0, 10**20):
            response = client.post("/api/v1" + url, json={**body, "repo_id": bad})
            assert response.status_code == 400
        for bad in ("true", "0", "-1", "1.5", "9" * 20):
            assert client.post(url, data={**body, "repo_id": bad}).status_code == 400
    assert not db.one("SELECT 1 FROM settled")
    assert not db.one("SELECT 1 FROM delegations")
