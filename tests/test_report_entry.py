"""What an entry of a pass record needs before its button hands anything over."""

import json

import pytest
from fastapi.testclient import TestClient
from prwatch import config, sweep, views
from prwatch.db import open_db
from prwatch.web import create_app


@pytest.fixture(name="made")
def fixture_made(tmp_path, monkeypatch):
    monkeypatch.setenv("PRWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("PRWATCH_OWNERS", "acme")
    monkeypatch.setenv("PRWATCH_LOGS_URL", "https://logs.example.test")
    s = config.load()
    return s, open_db(s.common.db_path)


def record(run, number="1", report=None):
    """A pass with one action, its number written into the JSON as given."""
    act = json.dumps({"repo": "acme/shop", "action": "merged", "why": "ok"})[:-1]
    actions = f'[{act}, "pr": {number}}}]'
    body = f'{{"actions": {actions}, "report": {json.dumps(report or {})}}}'
    return {"_time": "2026-01-02T06:40:00Z", "id": run, "pass": body}


def test_a_report_item_names_what_the_button_sends():
    link = "https://github.com/acme/shop/pull/7"
    assert views.target({"key": "mam"}) == {"repo": "", "pr": 0, "key": "mam"}
    linked = views.target({"url": link + "#issuecomment-1"})
    assert linked == {"repo": "acme/shop", "pr": 7, "key": "pr"}
    plan = {"key": "plan", "repo": "acme/shop", "pr": 7}
    for url in (link, link + "/checks", link + "?w=1", "https://github.com/acme/shop/issues/7"):
        assert views.target({**plan, "url": url}) == plan, url
    assert views.target({"key": "Not A Key", "url": "https://example.com/acme/shop/pull/7"}) is None
    # Fields naming one pull request and a link to another: no button.
    assert views.target({"repo": "acme/other", "pr": 12, "url": link}) is None
    assert views.target({"repo": "ACME/shop", "pr": 7, "url": link})["pr"] == 7
    # So do fields with no link, and a link to anything but that pull request or issue.
    assert views.target(plan) is None
    for url in (
        "https://github.com/acme/shop/issues/8",
        "https://github.com/acme/other/issues/7",
        "https://github.com/acme/shop/actions/runs/7",
        "https://github.com/acme/shop",
        link + "/../8",
        "https://example.com/acme/shop/pull/7",
    ):
        assert views.target({**plan, "url": url}) is None, url
    assert views.target({**plan, "pr": True, "url": "https://github.com/acme/shop/issues/1"}) == {
        "repo": "",
        "pr": 0,
        "key": "plan",
    }


def test_a_recommendations_key_names_its_issue_and_a_link_has_to_agree():
    need = {"key": "rec-105-2", "repo": "acme/shop"}
    sent = {"repo": "acme/shop", "pr": 105, "key": "rec-2"}
    issue = "https://github.com/acme/shop/issues/"
    assert views.target(need) == sent
    assert views.target({**need, "pr": 105}) == sent
    assert views.target({**need, "url": issue + "105"}) == sent
    assert views.target({**need, "url": issue + "106"}) is None
    assert views.target({**need, "url": "https://github.com/acme/shop/actions"}) is None
    assert views.target({**need, "pr": 105, "url": issue + "105"}) == sent
    for key in ("rec-105", "rec-105-2"):
        assert views.target({**need, "key": key, "pr": 106, "url": issue + "106"}) is None
    # Handed on as a pull request of its own, the entry is about that pull request.
    pull = {"pr": 9, "url": "https://github.com/acme/shop/pull/9"}
    assert views.target({**need, **pull}) == {"repo": "acme/shop", "pr": 9, "key": "rec-105-2"}


@pytest.mark.parametrize("number", ["0", "-1", "10000000", "1e999", "1.5", "true", '"1"', "null"])
def test_a_pass_with_an_action_on_no_real_number_is_skipped_and_the_rest_are_read(
    made, monkeypatch, number
):
    s, db = made
    found = [record("run-2", number), record("run-1", "9999999")]
    monkeypatch.setattr(sweep.logs, "passes", lambda *a: found)
    monkeypatch.setattr(sweep.logs, "loop_runs", lambda *a: [])
    assert sweep.read_logs(db, s) == (1, True)  # one stored, and read in part
    assert [r["id"] for r in db.all("SELECT id FROM passes")] == ["run-1"]
    assert [r["pr"] for r in db.all("SELECT pr FROM actions")] == [9999999]


def test_a_press_for_a_pull_request_that_is_not_listed_is_refused(made):
    s, db = made
    need = {"key": "pr", "repo": "acme/other", "pr": 7, "title": "other#7", "why": "w"}
    need["url"] = "https://github.com/acme/other/pull/7"
    assert sweep.store_pass(db, record("run-1", report={"needs_you": [need]}))
    for number, state in ((1, "open"), (2, "merged")):
        db.run(
            "INSERT INTO prs (repo, number, title, author, url, created, updated, first_seen,"
            " last_seen, state) VALUES ('acme/shop', ?, 't', 'a', '', '', '', '', '', ?)",
            number,
            state,
        )
    client = TestClient(create_app(s, db), follow_redirects=False)
    for repo, number, status in (
        ("acme/shop", 1, 303),  # open
        ("acme/other", 7, 303),  # in the last report
        ("acme/shop", 2, 404),  # merged
        ("acme/shop", 99, 404),
        ("acme/nowhere", 1, 404),
    ):
        form = {"repo": repo, "pr": number, "key": "pr"}
        if number == 7:
            form["entry_id"] = views.entry_id(need)
        assert client.post("/delegate", data=form).status_code == status, form
    assert db.one("SELECT COUNT(*) n FROM delegations")["n"] == 2


@pytest.mark.parametrize("number", [True, 0, 10_000_000, 2**64])
def test_report_numbers_are_checked_on_write_and_on_the_phone(made, number):
    s, db = made
    for group in ("needs_you", "majors"):
        report = {group: [{"pr": number}]}
        assert not sweep.store_pass(db, record("bad", report=report))
    valid = {"majors": [{}, {"pr": None}, {"pr": 7}]}
    assert sweep.store_pass(db, record("good", report=valid))
    # Reports kept before the number check remain readable.
    old = {"majors": [{"pr": number}, *valid["majors"]]}
    db.run("UPDATE passes SET report = ?", json.dumps(old))
    majors = TestClient(create_app(s, db)).get("/api/v1/needs").json()["majors"]
    assert [m["pr"] for m in majors] == [None, None, None, 7]
