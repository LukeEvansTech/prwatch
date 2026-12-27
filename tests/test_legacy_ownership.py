"""Old names can hide different repository IDs when the reader is upgraded."""

import pytest
import test_ownership_changes
from fastapi.testclient import TestClient
from prwatch import sweep
from prwatch.web import create_app
from test_app import found, record
from test_ownership_changes import MARKET, SHOP, STORE, actions, inaccessible, published

env = test_ownership_changes.env
watched = test_ownership_changes.watched
renamed = test_ownership_changes.renamed


@pytest.mark.parametrize("next_owner", [1, 3])
def test_upgrade_keeps_same_number_pulls_when_the_alias_is_reclaimed(renamed, next_owner):
    s, db, state = renamed
    db.run("DELETE FROM repositories")
    db.run("UPDATE prs SET first_seen='original'")
    db.run(
        "INSERT INTO prs(repo, number, title, state, repo_id, author, url, created, updated, first_seen, last_seen) "
        "VALUES (?, 1, 'second owner', 'open', 2, 'test', '', '', '', 'second', '')",
        SHOP,
    )
    first = SHOP if next_owner == 1 else STORE
    state.update(open=[found(1)], ended={}, names={SHOP: (SHOP, next_owner), STORE: (first, 1)})
    state["passes"].append(published("after", "03"))
    sweep.run(db, s)
    assert actions(db) == {"first": first, "after": SHOP}
    row = db.one("SELECT * FROM prs WHERE repo_id=2 AND number=1")
    assert row and row["first_seen"] == "second" and row["state"] == "unavailable"
    assert db.one("SELECT first_seen FROM prs WHERE repo_id=1")["first_seen"] == "original"

    state["names"][MARKET] = (MARKET, 2)
    state["open"].append({**found(1), "repo": MARKET, "url": f"https://github.com/{MARKET}/pull/1"})
    for _ in range(2):
        sweep.run(db, s)
        rows = {r["repo_id"]: r for r in db.all("SELECT * FROM prs WHERE number=1")}
        assert rows[1]["repo"] == first and rows[1]["first_seen"] == "original"
        assert rows[2]["repo"] == MARKET and rows[2]["first_seen"] == "second"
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
    db.run("UPDATE prs SET state = 'closed', first_seen = 'first'")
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
        assert actions(db)["new"] == destination
    state["names"][MARKET] = (MARKET, 2)
    state["open"].append({**found(9), "repo": MARKET, "url": f"https://github.com/{MARKET}/pull/9"})
    sweep.run(db, s)
    assert tuple(db.one("SELECT repo, first_seen FROM prs WHERE repo_id=2")) == (MARKET, "second")
    assert db.one("SELECT first_seen FROM prs WHERE number=1")["first_seen"] == "first"


@pytest.mark.parametrize("locate", [True, False])
def test_outcome_from_a_new_owner_cannot_leave_a_green_actionable_pull(
    watched, monkeypatch, locate
):
    s, db, state = watched
    client = TestClient(create_app(s, db), follow_redirects=False)
    [old] = test_ownership_changes.forms(client, "/pr/acme/shop/1")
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
    [old] = test_ownership_changes.forms(client, "/pr/acme/shop/1")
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
    [fresh] = test_ownership_changes.forms(client, "/pr/acme/shop/1")
    assert client.post("/delegate", data=fresh).status_code == 303
