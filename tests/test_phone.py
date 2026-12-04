"""The phone's JSON. ``tests/fixtures/phone/*.json`` are the exact answers to invented data; the
phone app decodes copies of the same files."""

import datetime as dt
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from prwatch import config, web
from prwatch.db import open_db
from prwatch.web import create_app

FIXTURES = Path(__file__).parent / "fixtures" / "phone"
NEXT = dt.datetime(2026, 1, 3, 7, 15, tzinfo=dt.timezone.utc)
GH = "https://github.com/example"


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def made(tmp_path, monkeypatch):
    for name in list(__import__("os").environ):
        if name.startswith("PRWATCH_") or name in ("APPRISE_URLS", "APP_VERSION"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("PRWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("PRWATCH_OWNERS", "example")
    monkeypatch.setenv("PRWATCH_GITHUB_TOKEN_EXAMPLE", "t" * 8)  # not a real token's shape
    monkeypatch.setenv("PRWATCH_LESSONS_REPO", "example/loops")
    monkeypatch.setattr(web.scheduler, "next_time", lambda *a: NEXT)
    s = config.load()
    db = open_db(s.common.db_path)
    return TestClient(create_app(s, db)), db


def pr(db, repo, number, title, author, created, **kw):
    row = {
        "repo": repo,
        "number": number,
        "title": title,
        "author": author,
        "url": f"https://github.com/{repo}/pull/{number}",
        "head_ref": "renovate/widget" if author == "renovate[bot]" else "fix-layout",
        "created": created,
        "updated": created,
        "first_seen": created,
        "last_seen": created,
        **kw,
    }
    cols = ", ".join(row)
    db.run(f"INSERT INTO prs ({cols}) VALUES ({', '.join('?' * len(row))})", *row.values())


def act(db, idx, time, repo, number, action, why, **kw):
    row = {"pass_id": "pass-2", "idx": idx, "time": time, "repo": repo, "pr": number}
    row |= {"action": action, "why": why, **kw}
    cols = ", ".join(row)
    db.run(f"INSERT INTO actions ({cols}) VALUES ({', '.join('?' * len(row))})", *row.values())


REPORT_1 = {"date": "2026-01-01", "headline": "Quiet night: two merged", "needs_you": []}
REPORT_2 = {
    "date": "2026-01-02",
    "headline": "One thing needs you, one major went through",
    "needs_you": [
        {
            "title": "example/widgets#12 plan shows a replace",
            "url": f"{GH}/widgets/pull/12",
            "why": "The plan replaces a resource; merging needs your say.",
            "actions": [
                {"label": "Open the plan", "url": f"{GH}/widgets/pull/12/checks", "primary": True},
                {"label": "Not a GitHub link", "url": "https://elsewhere.example/x"},
            ],
            "command": "gh pr merge 12 -R example/widgets --squash",
        },
        {"title": "A run waits for approval", "url": "javascript:alert(1)", "why": "<b>x</b>"},
    ],
    "majors": [
        {
            "repo": "example/gadgets",
            "pr": 7,
            "url": f"{GH}/gadgets/pull/7",
            "package": "sprocket",
            "from": "3.4.0",
            "to": "4.0.0",
            "outcome": "merged",
            "what_changed": "Drops the old config keys.",
            "detail": "No key in use was dropped.",
            "live_check": "The page answers 200 after the deploy.",
        }
    ],
    "handwritten": [
        {
            "title": "example/widgets#9 tidy the layout",
            "url": f"{GH}/widgets/pull/9",
            "age_days": 4,
            "checks": "green",
            "open_threads": 2,
        }
    ],
    "footer": "Next pass at 12:35.",
}


def seed(db):
    """Two invented days of the loop's work on two invented repositories."""
    pr(db, "example/widgets", 12, "Update terraform plan", "renovate[bot]", "2026-01-01T09:00:00Z")
    db.run("UPDATE prs SET checks = 'red', failing = 'plan' WHERE number = 12")
    pr(db, "example/widgets", 9, "Tidy the layout", "someone", "2025-12-29T10:30:00Z")
    db.run("UPDATE prs SET checks = 'green', mergeable = 'dirty', same_repo = 1 WHERE number = 9")
    pr(
        db,
        "example/gadgets",
        8,
        "Update sprocket to v4.0.1",
        "renovate[bot]",
        "2026-01-02T05:00:00Z",
    )
    db.run("UPDATE prs SET checks = 'pending', draft = 1 WHERE number = 8")
    pr(db, "example/gadgets", 7, "Update sprocket to v4", "renovate[bot]", "2025-12-30T08:00:00Z")
    db.run(
        "UPDATE prs SET state = 'merged', closed_at = '2026-01-02T06:35:00Z', merged_by = 'bot'"
        " WHERE number = 7"
    )
    for pid, time, report in (
        ("pass-1", "2026-01-01T06:40:00Z", REPORT_1),
        ("pass-2", "2026-01-02T06:40:00.123456789Z", REPORT_2),
        (
            "pass-3",
            "2026-01-02T12:41:00Z",
            {**REPORT_2, "headline": "Later pass: one still needs you"},
        ),
    ):
        db.run(
            "INSERT INTO passes (id, time, report) VALUES (?, ?, ?)", pid, time, json.dumps(report)
        )
    act(
        db,
        0,
        "2026-01-02T06:35:00Z",
        "example/gadgets",
        7,
        "merged",
        "Major bump, live check passed",
        package="sprocket",
        from_v="3.4.0",
        to_v="4.0.0",
        major=1,
        deploy="rolled out",
    )
    act(
        db,
        1,
        "2026-01-02T06:38:00Z",
        "example/widgets",
        12,
        "handed-over",
        "Plan replaces a resource",
    )
    act(
        db,
        2,
        "2026-01-02T06:39:00Z",
        "example/widgets",
        12,
        "reran",
        "Flaky plan check",
        package="planner",
    )
    db.put(
        "lessons",
        {
            "text": "# Lessons\n\n## Terraform\n- A replace in a plan always goes to a person.\nRead before merging.",
            "read": "2026-01-02 12:00:00",
        },
    )
    db.run(
        "INSERT INTO runs (id, started, finished, status, trigger, listings, alerts, error)"
        " VALUES (1, '2026-01-02 12:30:00', '2026-01-02 12:30:09', 'success', 'schedule', 3, '', NULL)"
    )
    db.run(
        "INSERT INTO run_sources (run_id, name, count, error, seconds, partial)"
        " VALUES (1, 'github:example', 3, NULL, 2.5, 0), (1, 'loop records', 3, NULL, 0.75, 0)"
    )


@pytest.mark.parametrize(
    "path, name",
    [
        ("/api/v1/status", "status.json"),
        ("/api/v1/runs", "runs.json"),
        ("/api/v1/needs", "needs.json"),
        ("/api/v1/pulls", "pulls.json"),
        ("/api/v1/history", "history.json"),
        ("/api/v1/newsletters", "newsletters.json"),
        ("/api/v1/newsletters/pass-2", "newsletter.json"),
        ("/api/v1/lessons", "lessons.json"),
    ],
)
def test_answers_are_the_recorded_ones(made, path, name):
    client, db = made
    seed(db)
    assert client.get(path).json() == fixture(name)


def test_only_github_links_are_sent(made):
    client, db = made
    seed(db)
    text = client.get("/api/v1/needs").text
    assert "javascript:" not in text and "elsewhere.example" not in text


def test_nothing_published_yet_is_said_so(made):
    client, _ = made
    got = client.get("/api/v1/needs").json()
    assert got == {"published": False, "as_of": None, "headline": "", "needs_you": [], "majors": []}
    assert client.get("/api/v1/pulls").json()["items"] == []


def test_a_missing_newsletter_and_a_bad_page_are_errors_in_the_phone_shape(made):
    client, db = made
    seed(db)
    missing = client.get("/api/v1/newsletters/nope")
    assert (missing.status_code, missing.json()) == (404, {"error": "No newsletter by that id."})
    bad = client.get("/api/v1/history?page=0")
    assert bad.status_code == 400 and "error" in bad.json()
    assert client.get("/api/v1/history?page=2").json()["items"] == []


def test_pages_still_render_after_the_shared_queries(made):
    client, db = made
    seed(db)
    for path in (
        "/",
        "/prs",
        "/history",
        "/newsletters",
        "/newsletters/pass-2",
        "/lessons",
        "/runs",
    ):
        assert client.get(path).status_code == 200, path
