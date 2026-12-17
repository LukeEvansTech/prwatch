"""A loop reports the number it completed. Only a fresh survey can identify the decision."""

import json

import pytest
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
        "state": "open",
        "created": "2026-01-01T00:00:00Z",
        "updated": "2026-01-01T00:00:00Z",
        "body": BODY,
    }
    passes = []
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
