"""A loop reports the number it completed. Only a fresh survey can identify the decision."""

import json

import pytest
from fastapi.testclient import TestClient
from prwatch import config, sweep, web
from prwatch.db import open_db
from prwatch.web import create_app

BODY = """## 1. Quiet the logs

## 2. Swap the history app
"""


@pytest.fixture
def survey(tmp_path, monkeypatch):
    monkeypatch.setenv("PRWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("PRWATCH_OWNERS", "acme")
    monkeypatch.setenv("PRWATCH_GITHUB_TOKEN_ACME", "t" * 8)
    monkeypatch.setenv("PRWATCH_LOGS_URL", "https://logs.example.test")
    monkeypatch.setenv("PRWATCH_RECOMMEND", "survey")
    s = config.load()
    item = {
        "kind": "issue",
        "repo": "acme/shop",
        "number": 5,
        "url": "https://github.com/acme/shop/issues/5",
        "state": "open",
        "created": "2026-01-01T00:00:00Z",
        "updated": "2026-01-01T00:00:00Z",
        "body": BODY,
    }
    passes = []
    monkeypatch.setattr(
        sweep.github, "repository", lambda repo, token: {"repo": repo, "repo_id": 1}
    )
    monkeypatch.setattr(sweep.github, "marked", lambda *a: [item])
    monkeypatch.setattr(sweep.github, "open_prs", lambda *a: [])
    monkeypatch.setattr(sweep.logs, "passes", lambda *a: passes)
    monkeypatch.setattr(sweep.logs, "loop_runs", lambda *a: [])
    return s, open_db(s.common.db_path), item, passes


def loop_done(run, when):
    action = {"repo": "acme/shop", "pr": 5, "action": "done", "why": "rec-2 done: on main"}
    body = {"actions": [action], "report": {}}
    return {"id": run, "_time": when, "pass": json.dumps(body)}


def test_fresh_pass_settles_revised_section_only_after_the_survey_is_read(survey, monkeypatch):
    s, db, item, passes = survey
    passes[:] = [loop_done("first", "2026-01-02T00:00:00Z")]
    sweep.run(db, s)
    assert web.recommendations(db)["count"] == 1

    item.update(
        body=BODY.replace("Swap the history app", "New task"), updated="2026-01-03T00:00:00Z"
    )
    sweep.run(db, s)
    assert web.recommendations(db)["count"] == 2

    # The first read of these passes succeeds but the survey is unavailable.
    fresh = loop_done("fresh", "2026-01-04T00:00:00Z")
    passes[:] = [fresh, loop_done("late", item["updated"])]

    def unavailable(*_):
        raise TimeoutError("GitHub down")

    with monkeypatch.context() as patch:
        patch.setattr(sweep.github, "marked", unavailable)
        sweep.run(db, s)
    assert web.recommendations(db)["count"] == 2
    db = open_db(s.common.db_path)
    sweep.run(db, s)
    result = web.recommendations(db)
    assert result["count"] == 1
    assert [(d["title"], d["closed"]) for d in result["done"]] == [("New task", fresh["_time"])]

    # A replay after Put back must not settle it a second time.
    decision = result["waiting"][0]["decisions"][1]
    create_app(s, db).state.settle(item["repo"], 5, 2, decision["decision_id"], undo=True)
    sweep.run(db, s)
    assert web.recommendations(db)["count"] == 2


def test_an_unverified_pass_preserves_the_mark_for_the_original_section(survey):
    s, db, item, _ = survey
    sweep.store_pass(db, loop_done("original", "2026-01-02T00:00:00Z"))
    sweep.read_recommendations(db, s)
    original = web.recommendations(db)["done"][0]["closed"]

    item["updated"] = "2026-01-03T00:00:00Z"
    sweep.store_pass(db, loop_done("same-instant", "2026-01-03T01:00:00+01:00"))
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["done"][0]["closed"] == original
    item["body"] = BODY.replace("Swap the history app", "New task")
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["count"] == 2


@pytest.mark.parametrize("already_bound", [False, True])
def test_loop_cannot_pick_between_repeated_section_numbers(survey, already_bound):
    s, db, item, _ = survey
    sweep.store_pass(db, loop_done("duplicate", "2026-01-02T00:00:00Z"))
    if already_bound:
        sweep.read_recommendations(db, s)
        assert web.recommendations(db)["count"] == 1
    item["body"] = BODY.replace("## 1.", "## 2.")
    sweep.read_recommendations(db, s)
    result = web.recommendations(db)
    assert result["count"] == 2
    assert all(d["review"] for d in result["waiting"][0]["decisions"])


@pytest.mark.parametrize("changed", [False, True])
def test_put_back_only_cancels_a_pending_pass_for_that_decision(survey, changed):
    s, db, item, _ = survey
    sweep.store_pass(db, loop_done("old", "2026-01-02T00:00:00Z"))
    sweep.read_recommendations(db, s)
    previous = web.recommendations(db)["waiting"][0]["decisions"][1]
    # A newer pass arrives before the survey is available. Put back targets the cached section.
    event = loop_done("later", "2026-01-04T00:00:00Z")
    sweep.store_pass(db, event)
    create_app(s, db).state.settle(item["repo"], 5, 2, previous["decision_id"], undo=True)
    assert web.recommendations(db)["count"] == 2
    if changed:
        item.update(
            body=BODY.replace("Swap the history app", "New task"), updated="2026-01-03T00:00:00Z"
        )
    sweep.store_pass(db, event)
    sweep.read_recommendations(db, s)
    result = web.recommendations(db)
    assert [d["title"] for d in result["done"]] == (["New task"] if changed else [])
    assert "review" not in result["waiting"][0]["decisions"][1]


def test_ambiguous_sections_have_separate_read_only_pages(survey):
    s, db, item, _ = survey
    item["body"] = BODY.replace("## 1.", "## 2.")
    sweep.read_recommendations(db, s)
    client = TestClient(create_app(s, db))
    first, second = client.get("/api/v1/recommendations").json()["decisions"]
    assert first["id"] != second["id"]
    listing = client.get("/recommendations").text
    for entry in (first, second):
        assert not entry["done"] and not entry["delegate"] and entry["review"]
        link = "/recommendations/" + entry["id"]
        assert f'href="{link}"' in listing
        detail = client.get(link)
        assert detail.status_code == 200 and entry["title"] in detail.text
        for page in (listing, detail.text):
            assert 'action="/delegate"' not in page
            assert 'action="/recommendations/done"' not in page
    assert client.get("/recommendations/acme/shop/5/2").status_code == 404
    stale = {"repo": "acme/shop", "pr": 5, "key": "rec-2"}
    assert client.post("/api/v1/delegate", json=stale).status_code == 404
    assert client.post("/delegate", data=stale).status_code == 404
    assert not db.all("SELECT * FROM delegations")


def test_manual_done_on_cached_text_keeps_an_unread_replacements_completion(survey):
    s, db, item, _ = survey
    sweep.read_recommendations(db, s)
    old = web.recommendations(db)["waiting"][0]["decisions"][1]
    sweep.store_pass(db, loop_done("replacement", "2026-01-04T00:00:00Z"))
    create_app(s, db).state.settle(item["repo"], 5, 2, old["decision_id"])
    item.update(
        body=BODY.replace("Swap the history app", "New task"), updated="2026-01-03T00:00:00Z"
    )
    sweep.read_recommendations(db, s)
    assert [d["title"] for d in web.recommendations(db)["done"]] == ["New task"]


def test_replacement_receipt_can_arrive_after_a_later_manual_action(survey):
    s, db, item, _ = survey
    sweep.read_recommendations(db, s)
    previous = web.recommendations(db)["waiting"][0]["decisions"][1]
    create_app(s, db).state.settle(item["repo"], 5, 2, previous["decision_id"])
    item.update(
        body=BODY.replace("Swap the history app", "New task"), updated="2026-01-03T00:00:00Z"
    )
    sweep.store_pass(db, loop_done("delayed", "2026-01-04T00:00:00Z"))
    sweep.read_recommendations(db, s)
    assert [d["title"] for d in web.recommendations(db)["done"]] == ["New task"]


def test_migration_preserves_unverified_completion_across_a_manual_mark(survey):
    s, db, item, _ = survey
    sweep.read_recommendations(db, s)
    previous = web.recommendations(db)["waiting"][0]["decisions"][1]
    with db.tx() as c:
        c.execute("ALTER TABLE settled DROP COLUMN pending_time")
        c.execute("DROP TABLE put_backs")
        c.execute(
            "INSERT INTO settled (repo, pr, n, time) VALUES ('acme/shop', 5, 2, '2026-01-04T00:00:00Z')"
        )
    db = open_db(s.common.db_path)
    create_app(s, db).state.settle(item["repo"], 5, 2, previous["decision_id"])
    item.update(
        body=BODY.replace("Swap the history app", "New task"), updated="2026-01-03T00:00:00Z"
    )
    sweep.read_recommendations(db, s)
    assert [d["title"] for d in web.recommendations(db)["done"]] == ["New task"]


@pytest.mark.parametrize("key", ["rec", "rec-2"])
def test_ambiguous_survey_withdraws_delegation_even_if_a_report_repeats_it(survey, key):
    s, db, item, _ = survey
    if key == "rec":
        item.update(title="Survey", body="One choice")
    sweep.read_recommendations(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    sections = web.recommendations(db)["waiting"][0]["decisions"]
    revision = web.rec_target(item, sections[1] if sections else None)["revision"]
    form = {"repo": "acme/shop", "pr": 5, "key": key, "revision": revision}
    assert client.post("/delegate", data=form).status_code == 303
    assert len(client.get("/delegations").json()) == 1
    item.update(body=BODY.replace("## 1.", "## 2."), updated="")
    sweep.read_recommendations(db, s)
    assert client.get("/delegations").json() == []
    assert client.post("/delegate", data=form).status_code == 404
    db.run(
        "INSERT INTO passes (id, time, report) VALUES ('again', '2026-01-03', ?)",
        json.dumps({"needs_you": [form]}),
    )
    assert client.post("/api/v1/delegate", json=form).status_code == 404
    assert client.post("/delegate", data=form).status_code == 404
    assert client.get("/delegations").json() == []


def test_lagging_search_does_not_consume_a_replacements_pass(survey):
    s, db, item, _ = survey
    sweep.store_pass(db, loop_done("first", "2026-01-02T00:00:00Z"))
    sweep.read_recommendations(db, s)
    sweep.store_pass(db, loop_done("replacement", "2026-01-04T00:00:00Z"))
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["done"][0]["closed"] == "2026-01-02T00:00:00Z"
    item.update(
        body=BODY.replace("Swap the history app", "New task"), updated="2026-01-03T00:00:00Z"
    )
    sweep.read_recommendations(db, s)
    assert [d["title"] for d in web.recommendations(db)["done"]] == ["New task"]


@pytest.mark.parametrize("pending", [False, True])
def test_delayed_pass_cannot_overrule_put_back_but_a_later_pass_can(survey, pending):
    s, db, item, _ = survey
    sweep.store_pass(db, loop_done("first", "2026-01-02T00:00:00Z"))
    sweep.read_recommendations(db, s)
    decision = web.recommendations(db)["waiting"][0]["decisions"][1]
    if pending:
        sweep.store_pass(db, loop_done("pending", "2026-01-04T00:00:00Z"))
    create_app(s, db).state.settle(item["repo"], 5, 2, decision["decision_id"], undo=True)
    db = open_db(s.common.db_path)
    sweep.store_pass(db, loop_done("late", "2026-01-05T00:00:00Z"))
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["count"] == 2
    sweep.store_pass(db, loop_done("new", "2099-01-05T00:00:00Z"))
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["count"] == 1


@pytest.mark.parametrize("named", [True, False])
def test_old_report_cannot_delegate_ambiguous_section_after_restart(survey, named):
    s, db, item, _ = survey
    item["body"] = BODY.replace("## 1.", "## 2.")
    sweep.read_recommendations(db, s)
    form = {"repo": "acme/shop" if named else "", "pr": 5 if named else 0, "key": "rec-5-2"}
    need = {**form, "repo": "acme/shop", "title": "Already declined"}
    db.run(
        "INSERT INTO passes (id, time, report) VALUES ('r', '2026-01-03', ?)",
        json.dumps({"needs_you": [need]}),
    )
    insert = "INSERT INTO delegations (repo, pr, key, time) VALUES (?, ?, ?, '2099-01-01')"
    db.run(insert, *form.values())
    db.run(insert, "acme/shop", 5, "rec-2")
    db = open_db(s.common.db_path)
    client = TestClient(create_app(s, db), follow_redirects=False)
    assert client.get("/delegations").json() == []
    assert not client.get("/api/v1/needs").json()["needs_you"][0]["delegate"]
    assert client.post("/delegate", data=form).status_code == 404
    assert client.post("/api/v1/delegate", json=form).status_code == 404
    sweep.read_recommendations(db, s)
    assert not db.all("SELECT * FROM delegations")


def test_zero_is_not_a_whole_issue_delegation(survey):
    s, db, item, _ = survey
    item["body"] = BODY.replace("## 2.", "## 0.")
    sweep.read_recommendations(db, s)
    client = TestClient(create_app(s, db))
    first, zero = client.get("/api/v1/recommendations").json()["decisions"]
    assert first["delegate"] and not zero["delegate"] and not zero["done"]
    assert 'action="/delegate"' not in client.get("/recommendations/" + zero["id"]).text


def test_search_hit_must_be_confirmed_against_current_issue(monkeypatch):
    result = {
        "id": 1,
        "repository_url": "https://api.github.com/repos/acme/shop",
        "number": 5,
        "state": "open",
        "body": "## 2. Intermediate",
        "title": "Title",
        "html_url": "https://github.com/acme/shop/issues/5",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-02T00:00:00Z",
        "labels": [{"name": "survey"}],
    }

    def get(path, token, **params):
        assert token == "token"
        if path == "search/issues":
            items = [result] if "is:issue" in params["q"] else []
            return {"total_count": len(items), "items": items}
        assert path == "repos/acme/shop/issues/5"
        return {**result, "body": "## 2. Final", "updated_at": "2026-01-03T00:00:00Z"}

    monkeypatch.setattr(sweep.github, "_get", get)
    issue = sweep.github.marked("acme", "survey", "token")[0]
    assert issue["body"] == "## 2. Final"
    assert issue["updated"] == "2026-01-03T00:00:00Z"


def test_an_older_unseen_pass_cannot_replace_a_verified_one(survey):
    s, db, item, _ = survey
    item["updated"] = "2026-01-03T00:00:00Z"
    sweep.store_pass(db, loop_done("fresh", "2026-01-04T00:00:00Z"))
    sweep.read_recommendations(db, s)
    item.update(body=BODY + "Previous text", updated="2026-01-01T00:00:00Z")
    sweep.store_pass(db, loop_done("late", "2026-01-02T00:00:00Z"))
    sweep.read_recommendations(db, s)
    assert not web.recommendations(db)["done"]
    item.update(body=BODY, updated="2026-01-03T00:00:00Z")
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["done"][0]["closed"] == "2026-01-04T00:00:00Z"


def test_renamed_survey_keeps_withdrawal_and_removes_obsolete_delegation(survey, monkeypatch):
    s, db, item, _ = survey
    sweep.store_pass(db, loop_done("first", "2026-01-02T00:00:00Z"))
    sweep.read_recommendations(db, s)
    section = web.recommendations(db)["waiting"][0]["decisions"][1]
    create_app(s, db).state.settle(item["repo"], 5, 2, section["decision_id"], undo=True)
    db.run(
        "INSERT INTO delegations (repo, pr, key, time)"
        " VALUES ('acme/shop', 5, 'rec-2', '2099-01-01')"
    )
    db.run(
        "INSERT INTO prs (repo, number, title, author, url, created, updated, state, first_seen, "
        "last_seen) VALUES ('acme/shop', 1, 'test', 'me', '', '', '', 'open', '', '')"
    )
    monkeypatch.setattr(
        sweep.github,
        "pull",
        lambda *a: {"repo": "acme/store", "repo_id": 1, "state": "open", "head_sha": "1"},
    )
    monkeypatch.setattr(sweep.github, "repository", lambda *_: {"repo": "acme/store", "repo_id": 1})
    sweep.read_owner(db, s, "acme")
    item["body"] = BODY.replace("## 1.", "## 2.")
    sweep.read_recommendations(db, s)
    assert not db.all("SELECT * FROM delegations")
    item.update(repo="acme/store", body=BODY)
    sweep.store_pass(db, loop_done("late", "2026-01-05T00:00:00Z"))
    sweep.read_recommendations(db, s)
    assert not web.recommendations(db)["done"]


def test_new_unverified_pass_deserves_a_warning_after_put_back(survey):
    s, db, item, _ = survey
    sweep.store_pass(db, loop_done("first", "2026-01-02T00:00:00Z"))
    sweep.read_recommendations(db, s)
    section = web.recommendations(db)["waiting"][0]["decisions"][1]
    create_app(s, db).state.settle(item["repo"], 5, 2, section["decision_id"], undo=True)
    item["updated"] = "2099-01-06T00:00:00Z"
    sweep.store_pass(db, loop_done("later", "2099-01-05T00:00:00Z"))
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["waiting"][0]["decisions"][1].get("review")


def test_whole_issue_report_keys_respect_repo_and_disabled_survey(survey, monkeypatch):
    s, db, _, _ = survey
    sweep.read_recommendations(db, s)
    needs = [{"repo": "acme/shop", "pr": 5, "key": "rec-5"}, {"repo": "acme/other", "key": "rec-5"}]
    db.run(
        "INSERT INTO passes (id, time, report) VALUES ('r','2026-01-03',?)",
        json.dumps({"needs_you": needs}),
    )
    db.run(
        "INSERT INTO delegations (repo, pr, key, time)"
        " VALUES ('acme/shop', 5, 'rec-5', '2099-01-01')"
    )
    client = TestClient(create_app(s, db))
    first, other = client.get("/api/v1/needs").json()["needs_you"]
    assert not first["delegate"] and other["delegate"]["repo"] == "acme/other"
    assert not client.get("/delegations").json()
    assert client.post("/api/v1/delegate", json=needs[0]).status_code == 404
    body = {k: other["delegate"][k] for k in ("repo", "pr", "key")}
    assert client.post("/api/v1/delegate", json=body).status_code == 200
    sweep.read_recommendations(db, s)
    assert [r["repo"] for r in client.get("/delegations").json()] == ["acme/other"]
    monkeypatch.delenv("PRWATCH_RECOMMEND")
    disabled = TestClient(create_app(config.load(), db))
    assert disabled.get("/api/v1/needs").json()["needs_you"][0]["delegate"]


@pytest.mark.parametrize("order", ["signed", "pending", "settled"])
def test_pass_time_correction_does_not_close_a_newer_edit(survey, order):
    s, db, item, _ = survey
    item["updated"] = "2026-01-02T12:02:00Z"
    event = loop_done("one", "2026-01-02T12:05:00Z")
    if order != "signed":
        assert sweep.store_pass(db, event)
    if order == "settled":
        sweep.read_recommendations(db, s)
        assert web.recommendations(db)["count"] == 1
    assert sweep.store_pass(db, event, signed_at="2026-01-02T12:00:00Z")
    assert sweep.store_pass(db, event)
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["count"] == 2


@pytest.mark.parametrize("later", ["2026-01-02T12:03:00Z", "2026-01-02T12:06:00Z"])
def test_correcting_one_pass_keeps_an_independent_completion(survey, later):
    s, db, item, _ = survey
    item["updated"] = "2026-01-02T12:02:00Z"
    event = loop_done("one", "2026-01-02T12:05:00Z")
    sweep.store_pass(db, event)
    sweep.store_pass(db, loop_done("two", later))
    sweep.store_pass(db, event, signed_at="2026-01-02T12:00:00Z")
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["done"][0]["closed"] == later


def test_corrected_time_before_put_back_cannot_close_the_decision(survey):
    s, db, item, _ = survey
    sweep.store_pass(db, loop_done("first", "2026-01-02T00:00:00Z"))
    sweep.read_recommendations(db, s)
    decision = web.recommendations(db)["waiting"][0]["decisions"][1]
    create_app(s, db).state.settle(item["repo"], 5, 2, decision["decision_id"], undo=True)
    db = open_db(s.common.db_path)
    event = loop_done("later", "2099-01-05T00:00:00Z")
    sweep.store_pass(db, event)
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["count"] == 1
    sweep.store_pass(db, event, signed_at="2026-01-05T00:00:00Z")
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["count"] == 2


def test_correcting_a_pass_does_not_undo_put_back(survey):
    s, db, item, _ = survey
    event = loop_done("one", "2026-01-02T12:05:00Z")
    sweep.store_pass(db, event)
    sweep.read_recommendations(db, s)
    decision = web.recommendations(db)["waiting"][0]["decisions"][1]
    create_app(s, db).state.settle(item["repo"], 5, 2, decision["decision_id"], undo=True)
    sweep.store_pass(db, event, signed_at="2026-01-02T12:00:00Z")
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["count"] == 2


@pytest.mark.parametrize("independent", [False, True])
def test_correction_keeps_a_valid_decision_after_an_unrelated_edit(survey, independent):
    s, db, item, _ = survey
    item["updated"] = "2026-01-02T12:02:00Z"
    event = loop_done("one", "2026-01-02T12:05:00Z")
    sweep.store_pass(db, event)
    if independent:
        sweep.store_pass(db, loop_done("two", "2026-01-02T12:03:00Z"))
    sweep.read_recommendations(db, s)
    item["updated"] = "2026-01-02T13:00:00Z"
    item["body"] = BODY.replace("Quiet the logs", "Unrelated change")
    sweep.read_recommendations(db, s)
    stamp = "2026-01-02T12:00:00Z" if independent else "2026-01-02T12:04:00Z"
    sweep.store_pass(db, event, signed_at=stamp)
    sweep.read_recommendations(db, s)
    expected = "2026-01-02T12:03:00Z" if independent else stamp
    assert web.recommendations(db)["done"][0]["closed"] == expected


def test_corrected_loop_time_does_not_block_a_pass_after_a_manual_mark(survey):
    s, db, item, _ = survey
    event = loop_done("one", "2026-01-02T12:05:00Z")
    sweep.store_pass(db, event)
    sweep.read_recommendations(db, s)
    with db.tx() as c:
        row = c.execute("SELECT decision_id FROM settled").fetchone()
        sweep.recs.mark_done(c, item["repo"], 5, 2, "2026-01-02T12:07:00Z", row[0])
    sweep.store_pass(db, event, signed_at="2026-01-02T12:00:00Z")
    assert web.recommendations(db)["done"][0]["closed"] == "2026-01-02T12:07:00Z"
    item.update(body=BODY.replace("Swap the history app", "New"), updated="2026-01-02T12:02:00Z")
    sweep.store_pass(db, loop_done("next", "2026-01-02T12:04:00Z"))
    sweep.read_recommendations(db, s)
    assert web.recommendations(db)["done"][0]["closed"] == "2026-01-02T12:04:00Z"
