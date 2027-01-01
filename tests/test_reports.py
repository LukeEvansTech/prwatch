"""The Reports page: each section's figures on a few invented pull requests, and its empty
words. ``tests/fixtures/phone/reports.json`` is the phone's exact answer to the same data;
every repository and figure here is made up.

``WRITE_FIXTURES=1 python -m pytest tests/test_reports.py`` writes it again; format it
with Prettier afterwards."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
import datetime as dt
import functools
import json
import os

import pytest
from fastapi.testclient import TestClient
from prwatch import config, reports
from prwatch.db import open_db
from prwatch.web import create_app
from test_phone import FIXTURES, act, fixture, pr

NOW = dt.datetime(2026, 3, 18, 12, tzinfo=dt.timezone.utc)  # a Wednesday
BEGAN = "2026-02-24 09:00:00"  # the first read, on a Tuesday: its week is a part week
W, G, S = "example/widgets", "example/gadgets", "example/sprockets"
# repository, number, opened, how it ended, when
PULLS = [
    (W, 1, "2026-02-24T08:00:00Z", "merged", "2026-02-24T10:00:00Z"),  # 2 hours, in the part week
    (W, 2, "2026-03-02T09:00:00Z", "merged", "2026-03-02T09:10:00Z"),  # 10 minutes
    (W, 3, "2026-03-03T09:00:00Z", "merged", "2026-03-03T09:40:00Z"),  # 40 minutes
    (G, 4, "2026-03-04T09:00:00Z", "merged", "2026-03-04T12:00:00Z"),  # 3 hours
    (G, 5, "2026-03-03T00:00:00Z", "merged", "2026-03-10T00:00:00Z"),  # 7 days to the second
    (G, 6, "2026-03-09T08:00:00Z", "merged", "2026-03-11T08:00:00Z"),  # 2 days
    (S, 7, "2026-03-12T08:00:00Z", "closed", "2026-03-12T20:00:00Z"),
    (S, 8, "2026-02-20T08:00:00Z", "open", ""),  # open since before the first read
    (W, 9, "2026-03-14T08:00:00Z", "open", ""),
    (W, 10, "2026-03-17T02:00:00Z", "merged", "2026-03-17T10:00:00Z"),  # the week in progress
    (S, 11, "2026-03-15T10:00:00Z", "open", ""),
]
# repository, number, what the loop did, on which pass
ACTIONS = [
    (W, 1, "merged", "2026-02-24T10:00:01.123456789Z"),
    ("Example/Widgets", 2, "reran", "2026-03-02T09:05:00Z"),  # GitHub names ignore case
    (W, 2, "merged", "2026-03-02T09:10:00Z"),
    (W, 3, "handed-over", "2026-03-03T09:30:00Z"),  # and a person merged it
    (G, 5, "left", "2026-03-04T06:00:00Z"),
    (G, 5, "left", "2026-03-05T06:00:00Z"),  # left twice is one pull request left
    (G, 6, "handed-over", "2026-03-10T06:00:00Z"),
    (G, 6, "merged", "2026-03-11T08:00:00Z"),  # handed over, then the loop's to merge after all
    (S, 7, "closed", "2026-03-12T20:00:00Z"),
    (G, 99, "merged", "2026-03-13T06:00:00Z"),  # opened and merged between two reads: no row
]


@pytest.fixture
def blank(tmp_path, monkeypatch):
    monkeypatch.setenv("PRWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("PRWATCH_OWNERS", "example")
    monkeypatch.setenv("PRWATCH_GITHUB_TOKEN_EXAMPLE", "t" * 8)  # not a real token's shape
    s = config.load()
    return s, open_db(s.common.db_path)


@pytest.fixture
def seeded(blank):
    _, db = blank
    for repo, number, created, state, closed in PULLS:
        pr(db, repo, number, f"Change {number}", "renovate[bot]", created)
        db.run(
            "UPDATE prs SET state = ?, closed_at = ?, first_seen = ? WHERE repo = ? AND number = ?",
            *(state, closed, BEGAN, repo, number),
        )
    for idx, (repo, number, action, time) in enumerate(ACTIONS):
        act(db, idx, time, repo, number, action, "An invented reason")
    return blank


def built(env, now=NOW):
    s, db = env
    with db.tx() as con:
        return reports.build(con, tz=s.common.timezone, now=now)


def section(env, title, now=NOW):
    return next(one for one in built(env, now) if one["title"] == title)


def drawn(one):
    """What a section has to draw, whatever its kind."""
    if one["kind"] == "trend":
        return [p for panel in one["panels"] for p in panel["points"]]
    return one["items"] if one["kind"] == "stats" else one["rows"]


def bars(one):
    return [(r["label"], r["value"]) for r in one["rows"]]


def points(one):
    (panel,) = one["panels"]
    return [(p["at"], p["value"]) for p in panel["points"]]


def test_the_tiles_split_the_merged_by_what_the_loop_recorded(seeded):
    one = section(seeded, "The loop against you")
    assert one["items"] == [
        {"label": "Merged", "value": "7", "note": "since 24 Feb 2026"},
        # the one it handed over and then merged itself is the loop's
        {"label": "Merged by the loop", "value": "3", "note": "43% of merged"},
        {"label": "Handed to you", "value": "1", "note": "14% of merged"},
        # no action at all, or only left alone: a person or a bot's own auto-merge
        {"label": "Merged another way", "value": "3", "note": "43% of merged"},
    ]
    assert one["note"].startswith("Covers the pull requests merged since 24 Feb 2026,")


def test_a_share_too_small_to_round_is_not_nothing():
    assert reports.share(0, 500) == "0% of merged"
    assert reports.share(2, 500) == "under 1% of merged"
    assert reports.share(3, 500) == "1% of merged"


def test_merged_each_week_counts_whole_weeks_after_the_first_read(seeded):
    one = section(seeded, "Merged each week")
    assert points(one) == [("2026-03-02", 3.0), ("2026-03-09", 2.0)]
    assert one["panels"][0]["sentence"] == (
        "2 pull requests in the last whole week, against 3 in the week before."
    )
    assert "The week of 24 Feb 2026," in one["note"]


def test_a_week_with_no_merge_since_the_first_read_is_a_week_at_nought(blank):
    _, db = blank
    pr(db, W, 1, "Change 1", "someone", "2026-02-24T08:00:00Z", first_seen=BEGAN)
    assert points(section(blank, "Merged each week")) == [("2026-03-02", 0.0), ("2026-03-09", 0.0)]


def test_what_the_loop_did_counts_pull_requests_and_not_actions(seeded):
    one = section(seeded, "What the loop did")
    assert bars(one) == [
        ("Merged", 4),  # the one the app never stored is still the loop's work
        ("Handed to you", 2),
        ("Closed", 1),
        ("Left", 1),
        ("Checks rerun", 1),
    ]
    assert [r.get("tone") for r in one["rows"]] == ["ok", "bad", "warn", None, "warn"]
    assert one["note"] == (
        "Each bar counts pull requests, not actions, since 24 Feb 2026: one the loop left on"
        " three passes is one under Left. 7 pull requests in all, and one can be under more"
        " than one bar."
    )


def test_time_to_merge_is_in_bands_of_hours_then_days(seeded):
    one = section(seeded, "Time to merge")
    assert bars(one) == [
        ("Under 15 minutes", 1),
        ("15 minutes to 1 hour", 1),
        ("1 to 6 hours", 2),
        ("6 to 24 hours", 1),
        ("1 to 3 days", 1),
        ("3 to 7 days", 0),
        ("7 days or more", 1),  # a length on an edge is in the band that starts there
    ]
    assert one["note"].startswith(
        "From opened to merged, for the 7 pull requests merged since 24 Feb 2026."
        " Half were merged within 3 h."
    )


def test_a_time_that_cannot_be_read_is_no_length(blank):
    _, db = blank
    for number, created, closed in (
        (1, "not a time", "2026-03-02T09:00:00Z"),
        (2, "2026-03-03T09:00:00Z", "2026-03-02T09:00:00Z"),  # ends before it starts
    ):
        pr(db, W, number, "Change", "someone", created, state="merged", closed_at=closed)
    one = section(blank, "Time to merge")
    assert one["rows"] == [] and "note" not in one


def test_the_busiest_repositories_count_every_pull_request(seeded):
    one = section(seeded, "Busiest repositories")
    assert bars(one) == [(W, 5), (G, 3), (S, 3)]
    assert one["note"] == (
        "Every repository with a pull request seen since 24 Feb 2026: open, merged and closed"
        " alike."
    )


def test_past_ten_repositories_the_note_says_what_the_ten_hold(blank):
    _, db = blank
    for n in range(12):
        for number in range(1, n + 2):
            pr(db, f"example/repo-{n:02}", number, "Change", "someone", "2026-03-02T09:00:00Z")
    pr(db, "@unavailable/example/gone", 1, "Change", "someone", "2026-03-02T09:00:00Z")
    one = section(blank, "Busiest repositories")
    assert bars(one)[0] == ("example/repo-11", 12) and len(one["rows"]) == 10
    assert one["note"].endswith("They hold 75 of the 78 in 12 repositories.")


def test_the_backlog_is_what_was_open_at_each_weeks_end(seeded):
    one = section(seeded, "Open backlog over time")
    # from the first read: the week that ended before it is not drawn
    assert points(one) == [("2026-03-01", 1.0), ("2026-03-08", 2.0), ("2026-03-15", 3.0)]
    (panel,) = one["panels"]
    assert panel["sentence"] == "3 open at the end of last week, against 2 the week before."
    assert panel["points"][-1]["label"] == "Week ending 15 Mar 2026 · 3 open"
    assert panel["line"]["points"] == [{"at": at, "value": n} for at, n in points(one)]
    assert "It starts at 24 Feb 2026," in one["note"]


def test_a_week_ends_at_midnight_in_the_apps_zone(blank, monkeypatch):
    monkeypatch.setenv("PRWATCH_TZ", "Europe/London")
    db = blank[1]
    env = (config.load(), db)
    # Sunday 23:30 in UTC is Monday 00:30 in a London summer: still open as the week ended
    for number, closed in ((1, "2026-06-07T23:30:00Z"), (2, "2026-06-07T22:30:00Z")):
        pr(db, W, number, "Change", "someone", "2026-06-01T12:00:00Z")
        db.run(
            "UPDATE prs SET state = 'merged', closed_at = ?, first_seen = ? WHERE number = ?",
            *(closed, "2026-06-01 12:00:00", number),
        )
    now = dt.datetime(2026, 6, 10, 12, tzinfo=dt.timezone.utc)
    one = section(env, "Open backlog over time", now)
    assert points(one) == [("2026-06-07", 1.0)]
    assert one["panels"][0]["sentence"] == "1 open at the end of last week."


def test_an_empty_database_says_so_in_every_section(blank):
    s, db = blank
    sections = built(blank)
    assert [drawn(one) for one in sections] == [[]] * 6
    page = TestClient(create_app(s, db)).get("/reports")
    assert page.status_code == 200
    for one in sections:
        assert one["empty"] != "Nothing to show yet." and one["empty"] in page.text


def test_the_page_has_its_tab_and_the_phone_is_sent_the_same_sections(seeded, monkeypatch):
    s, db = seeded
    monkeypatch.setattr(reports, "build", functools.partial(reports.build, now=NOW))
    c = TestClient(create_app(s, db))
    page = c.get("/reports")
    assert page.status_code == 200
    assert page.text.index('href="/recommendations"') < page.text.index('href="/reports"')
    assert page.text.index('href="/reports"') < page.text.index('href="/runs"')
    assert 'aria-current="page">Reports' in page.text
    assert "43% of merged" in page.text and "15 minutes to 1 hour" in page.text
    sent = c.get("/api/v1/reports").json()
    assert dt.datetime.fromisoformat(sent["generated"])
    assert sent["sections"] == built(seeded)
    sent["generated"] = "2026-03-18T12:00:00Z"
    if os.environ.get("WRITE_FIXTURES"):
        (FIXTURES / "reports.json").write_text(json.dumps(sent, indent=2) + "\n", encoding="utf-8")
    assert sent == fixture("reports.json")
