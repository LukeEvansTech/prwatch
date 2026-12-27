"""The phone's JSON. ``tests/fixtures/phone/*.json`` are the exact answers to invented data; the
phone app decodes copies of the same files."""

import datetime as dt
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from prwatch import config, views, web
from prwatch.db import open_db
from prwatch.recs import sources
from prwatch.views import NO_NEWSLETTER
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
    # The first need and its pull request were handed to the loop; nothing else was.
    db.run(
        "INSERT INTO delegations (repo, pr, key, time) VALUES ('example/widgets', 12, 'pr', ?)",
        ago(hours=2, minutes=30).isoformat(),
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
    assert (missing.status_code, missing.json()) == (404, {"error": NO_NEWSLETTER})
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


SURVEY = """Intro words.

## 1. Quiet the resolver logs

[ana 1a2b3c4](https://github.com/ana/lab/commit/1a2b3c4) — `fix: quiet resolver logs`

**What it does.** Sets one field on the resolver.

**What blocks it.** A node change first.

## 2. Swap the clock app

**What it does.** Replaces one app with another.
"""


def ago(**kw):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(**kw)).replace(microsecond=0)


def survey(db, items, delegate=None):
    """Stored survey items, as a sweep keeps them; delegate is (pr, key) delegated 2 h ago."""
    for i in items:
        if i["kind"] == "pr":
            i["sources"] = sources(i["body"], i["repo"])
    db.put("recommendations", {"items": items, "read": "2026-01-02T12:00:00Z"})
    if delegate:
        db.run(
            "INSERT INTO delegations (repo, pr, key, time) VALUES (?, ?, ?, ?)",
            "example/garden",
            *delegate,
            ago(hours=2, minutes=30).isoformat(),
        )


def marked(kind, number, state, created, body="", closed=""):
    path = "issues" if kind == "issue" else "pull"
    return {
        "kind": kind,
        "repo": "example/garden",
        "number": number,
        "title": f"Survey {kind} {number}",
        "url": f"{GH}/garden/{path}/{number}",
        "state": state,
        "created": created,
        "closed": closed,
        "body": body,
    }


def stored(db):
    survey(
        db,
        [
            marked("issue", 40, "open", ago(hours=7, minutes=30).isoformat(), SURVEY),
            marked(
                "pr",
                41,
                "open",
                ago(hours=3, minutes=30).isoformat(),
                "From [b](https://github.com/bo/ops/pull/77).",
            ),
            marked("pr", 30, "merged", "2026-01-01T09:00:00Z", closed="2026-01-02T14:00:00Z"),
        ],
        delegate=(40, "rec-2"),
    )


@pytest.fixture
def recs(made, monkeypatch):
    _, db = made
    monkeypatch.setenv("PRWATCH_RECOMMEND", "survey")
    return TestClient(create_app(config.load(), db)), db


def test_recommendations_answer_is_the_recorded_one(recs):
    client, db = recs
    stored(db)
    assert client.get("/api/v1/recommendations").json() == fixture("recommendations.json")


def test_recommendations_say_what_the_page_says(recs):
    client, db = recs
    stored(db)
    got = client.get("/api/v1/recommendations").json()
    page = client.get("/recommendations").text
    assert got["decisions_text"] == "2 decisions" and "2 decisions</span>" in page
    src = got["decisions"][0]["sources"][0]
    assert f'rel="noopener noreferrer">{src["text"]}</a>' in page
    assert got["decisions"][1]["delegated_text"] == "Delegated 2 h ago"
    assert ">Delegated 2 h ago</span>" in page
    for key in ("decisions_title", "waiting_title", "processed_title"):
        assert f"<h2>{got[key]}</h2>" in page
    assert f'<b>{got["blocks_label"]}</b> {got["decisions"][0]["blocks"]}' in page
    assert [w["id"] for w in got["waiting"]] == ["example/garden/41"]
    assert [p["id"] for p in got["processed"]] == ["example/garden/30"]
    assert got["decisions"][0]["raised_text"] in page
    assert got["waiting"][0]["note"] in page
    one = client.get("/recommendations/example/garden/40/1").text
    for line in src["lines"]:
        assert f"<dt>{line['label']}</dt><dd>{line['value']}</dd>" in one
    for para in got["decisions"][0]["paragraphs"]:
        assert para.split(". ", 1)[-1] in one
    assert f'<b>{got["what_label"]}</b> {got["decisions"][0]["what"]}' in one


def test_a_decision_with_two_sources_and_an_issue_with_no_sections(recs):
    client, db = recs
    two = (
        "## 1. Two\n\n[a](https://github.com/a/x/commit/2c553c0) and"
        " [b](https://github.com/b/y/pull/9).\n\n**What it does.** Two.\n"
    )
    survey(
        db,
        [
            marked("issue", 50, "open", "2026-01-02T00:00:00Z", two),
            marked("issue", 51, "open", "2026-01-01T00:00:00Z", "Just words.\n\nMore words."),
        ],
        delegate=(51, "rec"),
    )
    got = client.get("/api/v1/recommendations").json()
    first, whole = got["decisions"]
    assert [x["text"] for x in first["sources"]] == ["From a/x 2c553c0", "From b/y #9"]
    assert first["sources"][1]["lines"] == [
        {"label": "By", "value": "b"},
        {"label": "Repository", "value": "b/y"},
    ]  # no subject line when there is none
    assert first["blocks"] is None and first["delegated_text"] is None
    assert whole["id"] == "example/garden/51/0" and whole["sources"] == []
    assert whole["paragraphs"] == ["Just words.", "More words."]
    assert whole["what"] is None and whole["delegated_text"] == "Delegated 2 h ago"
    assert got["decisions_text"] == "2 decisions"
    assert got["waiting"] == [] and got["processed"] == []


def test_recommendations_empty_and_not_configured(made, recs):
    client, db = recs
    got = client.get("/api/v1/recommendations").json()
    assert got == {
        "decisions_title": "Needs your decision",
        "waiting_title": "Recommended, waiting to merge",
        "processed_title": "Processed",
        "what_label": "What it does.",
        "blocks_label": "What blocks it.",
        "decisions_text": "0 decisions",
        "decisions": [],
        "waiting": [],
        "processed": [],
        "empty_text": "Recommendations not read yet",
    }
    assert "Recommendations not read yet" in client.get("/recommendations").text
    survey(db, [])
    assert client.get("/api/v1/recommendations").json()["empty_text"] == "Nothing to decide"

    # Not configured: an earlier survey's items are not shown, on the page or the phone.
    stored(db)
    plain, _ = made
    got = plain.get("/api/v1/recommendations").json()
    assert got["decisions"] == got["waiting"] == got["processed"] == []
    assert got["empty_text"] == "No survey configured"
    assert "No survey configured" in plain.get("/recommendations").text
    assert plain.post("/api/v1/recommendations").status_code == 405


def buttons(client):
    """Every Delegate object the three lists send, with the list it came from."""
    needs = client.get("/api/v1/needs").json()["needs_you"]
    pulls = client.get("/api/v1/pulls").json()["items"]
    decided = client.get("/api/v1/recommendations").json()["decisions"]
    return [("needs", n["delegate"]) for n in needs] + [
        (kind, i["delegate"]) for kind, rows in (("pulls", pulls), ("recs", decided)) for i in rows
    ]


def test_the_phone_sends_the_button_the_page_draws(recs):
    client, db = recs
    seed(db)
    stored(db)
    page = client.get("/").text
    assert ">Delegate again</button>" in page and "Delegated 2 h ago" in page
    got = client.get("/api/v1/needs").json()["needs_you"]
    assert got[0]["delegate"]["label"] == "Delegate again" and got[1]["delegate"] is None
    assert (
        f'>{fixture("pulls.json")["items"][0]["delegate"]["label"]}</button>'
        in client.get("/pr/example/widgets/9").text
    )
    assert "Delegate" not in client.get("/pr/example/gadgets/7").text  # merged: no button


def test_every_button_posted_back_is_recorded_and_shown(recs):
    client, db = recs
    seed(db)
    stored(db)
    sent = [(kind, b) for kind, b in buttons(client) if b]
    assert {kind for kind, _ in sent} == {"needs", "pulls", "recs"}
    for kind, b in sent:
        body = {k: b[k] for k in ("repo", "pr", "key")}
        got = client.post("/api/v1/delegate", json=body)
        assert (got.status_code, got.json()) == (200, fixture("delegate_ok.json")), (kind, b)
        listed = client.get("/delegations").json()
        assert [d for d in listed if (d["repo"], d["pr"], d["key"]) == tuple(body.values())], b
    after = [b for _, b in buttons(client) if b]
    assert {b["delegated_text"] for b in after} == {"Delegated just now"}
    assert {b["label"] for b in after} == {"Delegate again"}


@pytest.mark.parametrize(
    "body, status, error",
    [
        (b"not json", 400, "BODY"),
        (b"[]", 400, "BODY"),
        (b'"pr"', 400, "BODY"),
        ({"repo": "example/widgets", "pr": 12}, 400, "BODY"),
        ({"repo": "example/widgets", "pr": 12, "key": "pr", "back": "/"}, 400, "BODY"),
        ({"repo": "example/widgets", "pr": "12", "key": "pr"}, 400, "BODY"),
        ({"repo": "example/widgets", "pr": True, "key": "pr"}, 400, "BODY"),
        ({"repo": "example/widgets", "pr": 12.0, "key": "pr"}, 400, "BODY"),
        ({"repo": None, "pr": 12, "key": "pr"}, 400, "BODY"),
        ({"repo": "example/widgets", "pr": 12, "key": "Not A Key"}, 400, "NOT_HANDED"),
        ({"repo": "example/widgets", "pr": 0, "key": "pr"}, 400, "NOT_HANDED"),
        ({"repo": "", "pr": 12, "key": "pr"}, 400, "NOT_HANDED"),
        ({"repo": "example/widgets", "pr": -12, "key": "pr"}, 400, "NOT_HANDED"),
        ({"repo": "example/widgets", "pr": 10**8, "key": "pr"}, 400, "NOT_HANDED"),
        ({"repo": "not a repo", "pr": 12, "key": "pr"}, 400, "NOT_HANDED"),
        ({"repo": "example/gadgets", "pr": 7, "key": "pr"}, 404, "NOT_LISTED"),  # merged
        ({"repo": "example/nowhere", "pr": 12, "key": "pr"}, 404, "NOT_LISTED"),
        ({"repo": "example/widgets", "pr": 12, "key": "rec-1"}, 404, "NOT_LISTED"),
        ({"repo": "example/garden", "pr": 40, "key": "rec-9"}, 404, "NOT_LISTED"),
        ({"repo": "example/garden", "pr": 40, "key": "rec"}, 404, "NOT_LISTED"),
        ({"repo": "", "pr": 0, "key": "shop-plan"}, 404, "NOT_LISTED"),
    ],
)
def test_a_delegation_the_pages_do_not_offer_is_refused_and_changes_nothing(
    recs, body, status, error
):
    client, db = recs
    seed(db)
    stored(db)
    before = db.all("SELECT * FROM delegations ORDER BY repo, pr, key")
    kw = {"json": body} if not isinstance(body, bytes) else {"content": body}
    got = client.post("/api/v1/delegate", headers={"content-type": "application/json"}, **kw)
    assert (got.status_code, got.json()) == (status, {"error": getattr(views, error)})
    assert db.all("SELECT * FROM delegations ORDER BY repo, pr, key") == before


def test_a_refusal_is_the_recorded_one(recs):
    client, db = recs
    seed(db)
    got = client.post("/api/v1/delegate", json={"repo": "example/nowhere", "pr": 1, "key": "pr"})
    assert (got.status_code, got.json()) == (404, fixture("delegate_refused.json"))


def test_what_the_loop_reads_keeps_its_four_fields_first(made):
    client, db = made
    seed(db)
    # The time seed() stored, not a second clock read that can land in the next second.
    when = db.one("SELECT * FROM delegations")[3]
    old = f'"time":"{when}","repo":"example/widgets","pr":12,"key":"pr"'
    new = '"revision":"","entry_id":""'
    assert client.get("/delegations").text == f"[{{{old},{new}}}]"


def test_a_delegated_recommendation_shows_the_loops_reply(recs):
    client, db = recs
    stored(db)
    need = {"key": "rec-40-2", "repo": "example/garden", "title": "t", "why": "Not built: X"}
    # A pass before the press says nothing about it; one after replaces "next pass".
    for pid, when in (("old", ago(hours=5)), ("new", ago(hours=1))):
        db.run(
            "INSERT INTO passes (id, time, report) VALUES (?, ?, ?)",
            pid,
            when.isoformat(),
            json.dumps({"needs_you": [need] if pid == "new" else []}),
        )
    got = client.get("/api/v1/recommendations").json()["decisions"][1]["delegate"]
    assert got["reply"] == "Not built: X"
    assert got["reply_text"] == "The loop replied: Not built: X"  # the phone shows this as sent
    page = client.get("/recommendations").text
    assert "The loop replied: Not built: X" in page and "next pass" not in page
    assert any("Not built: X" in row.split('"')[0] for row in page.split('data-q="')[1:])
    db.run("DELETE FROM passes WHERE id = 'new'")
    db.run(
        "INSERT INTO passes (id, time, report) VALUES (?, ?, ?)",
        "stale",
        ago(hours=4).isoformat(),
        json.dumps({"needs_you": [need]}),
    )
    assert "reply" not in client.get("/api/v1/recommendations").json()["decisions"][1]["delegate"]


def test_a_decision_can_be_marked_done_and_a_declined_one_says_why(recs):
    client, db = recs
    stored(db)
    waiting = "The loop takes it on its next pass."
    assert waiting in client.get("/recommendations").text
    # A pass that declines a recommendation without raising a need says so in its action.
    act(db, 0, ago(hours=1).isoformat(), "example/garden", 40, "left", "rec-2 not built: old node")
    got = client.get("/api/v1/recommendations").json()["decisions"]
    assert (
        got[1]["delegate"]["reply"] == "not built: old node" and "reply" not in got[0]["delegate"]
    )
    page = client.get("/recommendations").text
    assert "The loop replied: not built: old node" in page and waiting not in page

    done = got[0]["done"]
    assert done == fixture("recommendations.json")["decisions"][0]["done"]
    assert client.post("/api/v1/recommendations/done", json=done).status_code == 400  # label
    del done["label"]
    for bad in ({**done, "n": 3}, {**done, "pr": 30}, {**done, "n": 0}):
        assert client.post("/api/v1/recommendations/done", json=bad).status_code == 404
    sent = client.post("/api/v1/recommendations/done", json=done)
    assert sent.json() == {"message": "Marked done."}
    got = client.get("/api/v1/recommendations").json()
    assert [d["id"] for d in got["decisions"]] == ["example/garden/40/2"]
    assert got["decisions_text"] == "1 decision"
    first = got["processed"][0]
    assert (first["id"], first["outcome"]) == ("example/garden/40/1", "Done")
    again = {"repo": "example/garden", "pr": 40, "key": "rec-1"}
    assert client.post("/api/v1/delegate", json=again).status_code == 404
    assert "Quiet the resolver logs</a></b>" not in client.get("/recommendations").text

    # Its own page still opens, and puts it back.
    one = client.get("/recommendations/example/garden/40/1").text
    assert "Put back" in one and 'name="key" value="rec-1"' not in one
    form = {**done, "undo": "1", "back": "/recommendations"}
    assert (
        client.post("/recommendations/done", data=form, follow_redirects=False).status_code == 303
    )
    assert len(client.get("/api/v1/recommendations").json()["decisions"]) == 2


@pytest.mark.parametrize(
    "before, after",
    [
        ("Quiet the resolver logs", "Apply a different change"),
        ("Sets one field", "Clears a field"),
        ("commit/1a2b3c4", "commit/72af614"),
        ("## 1.", "## 2."),
    ],
)
def test_changed_decision_does_not_inherit_a_mark_or_accept_a_stale_write(recs, before, after):
    client, db = recs
    stored(db)
    path = "/api/v1/recommendations"
    done = client.get(path).json()["decisions"][0]["done"]
    del done["label"]
    assert (
        f'name="decision_id" value="{done["decision_id"]}"' in client.get("/recommendations").text
    )
    assert client.post(path + "/done", json=done).status_code == 200

    record = db.get("recommendations", {})
    item = record["items"][0]
    item["body"] = item["body"].replace("\n", "\r\n")
    db.put("recommendations", record)
    assert client.get(path).json()["decisions_text"] == "1 decision"
    if before == "## 1.":
        item["body"] = (
            item["body"].replace("## 2.", "## 3.").replace(before, after).replace("## 3.", before)
        )
    else:
        item["body"] = item["body"].replace(before, after)
    db.put("recommendations", record)
    got = client.get(path).json()
    assert got["decisions_text"] == "2 decisions"
    changed = next(d for d in got["decisions"] if d["done"]["n"] == 1)
    assert changed["review"] in client.get("/recommendations").text
    assert client.post(path + "/done", json=done).status_code == 409
    assert client.post("/recommendations/done", data=done).status_code == 409
    new = changed["done"]
    del new["label"]
    assert client.post(path + "/done", json=new).status_code == 200
    assert client.post("/recommendations/done", data={**done, "undo": "1"}).status_code == 409
    assert client.get(path).json()["decisions_text"] == "1 decision"


def test_previously_recorded_mark_still_hides_only_its_own_decision_and_can_be_undone(recs):
    client, db = recs
    stored(db)
    section = SURVEY.split("## 1. ", 1)[1].split("## 2.", 1)[0]
    title, body = section.split("\n", 1)
    previous = hashlib.sha256((title.strip() + "\n" + body.strip()).encode()).hexdigest()
    path = "/api/v1/recommendations"
    done = client.get(path).json()["decisions"][0]["done"]
    assert done["decision_id"] == previous
    db.run(
        "INSERT INTO settled (repo, pr, n, time, decision_id) VALUES (?, ?, ?, ?, ?)",
        "example/garden",
        40,
        1,
        "2026-01-01T00:00:00Z",
        previous,
    )
    assert [d["done"]["n"] for d in client.get(path).json()["decisions"]] == [2]
    form = {"repo": "example/garden", "pr": 40, "n": 1, "decision_id": previous, "undo": "1"}
    assert (
        client.post("/recommendations/done", data=form, follow_redirects=False).status_code == 303
    )
    assert not db.all("SELECT * FROM settled")


def test_even_an_exact_fingerprint_cannot_settle_a_repeated_section_number(recs):
    client, db = recs
    stored(db)
    path = "/api/v1/recommendations"
    done = client.get(path).json()["decisions"][0]["done"]
    del done["label"]
    record = db.get("recommendations", {})
    record["items"][0]["body"] = SURVEY.replace("## 2.", "## 1.")
    db.put("recommendations", record)
    assert client.post(path + "/done", json=done).status_code == 409
    assert client.post("/recommendations/done", data=done).status_code == 409
    assert not db.all("SELECT * FROM settled")


def test_unverified_legacy_mark_needs_review_and_old_clients_cannot_settle_by_number(recs):
    client, db = recs
    stored(db)
    db.run(
        "INSERT INTO settled (repo, pr, n, time) VALUES ('example/garden', 40, 1, '2026-01-01T00:00:00Z')"
    )
    path = "/api/v1/recommendations"
    got = client.get(path).json()
    assert got["decisions_text"] == "2 decisions" and got["decisions"][0]["review"]
    old = {"repo": "example/garden", "pr": 40, "n": 1}
    assert client.post(path + "/done", json=old).status_code == 400
    assert client.post("/recommendations/done", data=old).status_code == 409
