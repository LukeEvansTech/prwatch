"""One odd record from the log store does not stop the others from being read, or a page."""

import json

import pytest
from fastapi.testclient import TestClient
from prwatch import sweep
from prwatch.web import create_app
from test_report_entry import fixture_made, record  # noqa: F401  # pylint: disable=unused-import

HALF = "\ud800"  # half of a UTF-16 pair: valid in JSON as an escape, and in no UTF-8 text
AT = "2026-01-02T06:40:00Z"


def read(db, s, monkeypatch, passes=(), runs=()):
    monkeypatch.setattr(sweep.logs, "passes", lambda *a: list(passes))
    monkeypatch.setattr(sweep.logs, "loop_runs", lambda *a: list(runs))
    return sweep.read_logs(db, s)


def ended(run, **more):
    return {"_time": AT, "run": run, "event": "finish", "outcome": "ok", "_msg": "Done"} | more


def test_half_a_character_in_a_pass_costs_that_character_only(made, monkeypatch):
    s, db = made
    need = {"key": "plan", "title": f"Look {HALF} here", "why": "w", HALF: "x"}
    odd = record("run-2", report={"needs_you": [need]})
    odd["pass"] = odd["pass"].replace('"why": "ok"', f'"why": {json.dumps("a" + HALF + "b")}')
    assert read(db, s, monkeypatch, [odd, record("run-1")]) == (2, False)
    whys = db.all("SELECT why FROM actions ORDER BY pass_id")
    assert [r["why"] for r in whys] == ["ok", "a?b"]
    db.run("DELETE FROM passes WHERE id = 'run-1'")
    client = TestClient(create_app(s, db))
    page = client.get("/")
    assert page.status_code == 200 and "Look ? here" in page.text
    # another alphabet and a whole pair are kept as they are
    assert read(db, s, monkeypatch, [record("run-3", report={"note": "żółć 🚀"})]) == (1, False)
    kept = db.one("SELECT report FROM passes WHERE id = 'run-3'")["report"]
    assert json.loads(kept) == {"note": "żółć 🚀"}


def test_a_pass_nested_past_the_reader_s_limit_is_skipped(made, monkeypatch):
    s, db = made
    deep = {"_time": AT, "id": "run-2", "pass": "[" * 200_000}
    assert read(db, s, monkeypatch, [deep, record("run-1")]) == (1, True)
    assert [r["id"] for r in db.all("SELECT id FROM passes")] == ["run-1"]


@pytest.mark.parametrize("number", [str(2**63), "-" + "9" * 30, "9" * 5000, "soon"])
def test_a_number_too_long_to_store_reads_as_none_given(made, monkeypatch, number):
    s, db = made
    begun = {"_time": AT, "run": "a", "event": "start", "every_s": number, "max_age_s": number}
    found = [begun, ended("a", duration_s=number), ended("b", duration_s="12")]
    assert read(db, s, monkeypatch, runs=found) == (2, False)
    rows = db.all("SELECT run, every_s, max_age_s, duration_s FROM loop_runs ORDER BY run")
    assert [tuple(r) for r in rows] == [("a", 0, 0, 0), ("b", 0, 0, 12)]


def test_the_longest_number_that_fits_and_half_a_character_in_a_run_are_stored(made, monkeypatch):
    s, db = made
    found = [ended("a", duration_s=str(2**63 - 1), _msg=f"Done {HALF}", outcome=HALF)]
    assert read(db, s, monkeypatch, runs=found) == (1, False)
    [row] = db.all("SELECT duration_s, summary, outcome FROM loop_runs")
    assert tuple(row) == (2**63 - 1, "Done ?", "?")
