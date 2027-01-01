"""The Reports page's figures, as the sections ``fieldkit.reports`` draws and the phone reads.

The app's record starts at its first read of GitHub. A pull request is stored once a read
finds it open, so one that closed before the first read, or opened and ended between two
reads, is in no figure here. What the loop did is read from its own log of actions, never
from who GitHub says merged: the loop and a person can merge under one account."""

from __future__ import annotations

import bisect
import datetime as dt
import sqlite3
import statistics
from typing import Any
from zoneinfo import ZoneInfo

from fieldkit import pages
from fieldkit import reports as fk
from fieldkit.db import DB

from .repos import UNAVAILABLE
from .views import ACTION_TONES, action_word, parse_time

TOP = 10  # the rows of the busiest repositories
WEEKS = 26  # how far back the backlog is drawn
# Time to merge in hours, cut to fit the real spread: the middle is about an hour, a quarter
# merge inside 15 minutes and one in twenty takes over a day.
EDGES = (0.25, 1, 6, 24, 72, 168)
SPANS = (
    "Under 15 minutes",
    "15 minutes to 1 hour",
    "1 to 6 hours",
    "6 to 24 hours",
    "1 to 3 days",
    "3 to 7 days",
    "7 days or more",
)
UNSEEN = "One that opened and merged between two reads was never seen"
# One pull request, whatever the case of its repository's name: joined text has no collation.
PULL = "lower(repo) || '#' || pr"


def share(n: int, whole: int) -> str:
    """A count as a share of the merged pull requests: a few in thousands is not 0%."""
    pct = round(100 * n / whole) if whole else 0  # no merge yet: the tiles are not shown
    return f"{'under 1' if n and not pct else pct}% of merged"


def against(con: sqlite3.Connection, since: str) -> dict[str, Any]:
    """Of the pull requests merged, how many the loop merged itself, how many it handed over
    and how many were merged with neither on record."""
    row = con.execute(
        "SELECT COUNT(*) merged, COALESCE(SUM(by_loop), 0) by_loop,"
        " COALESCE(SUM(handed AND NOT by_loop), 0) handed FROM ("
        "SELECT EXISTS (SELECT 1 FROM actions a WHERE a.repo = p.repo AND a.pr = p.number"
        " AND a.action = 'merged') by_loop,"
        " EXISTS (SELECT 1 FROM actions a WHERE a.repo = p.repo AND a.pr = p.number"
        " AND a.action = 'handed-over') handed"
        " FROM prs p WHERE p.state = 'merged')"
    ).fetchone()
    merged, by_loop, handed = row["merged"], row["by_loop"], row["handed"]
    other = merged - by_loop - handed
    tiles = [
        ("Merged", merged, f"since {since}"),
        ("Merged by the loop", by_loop, share(by_loop, merged)),
        ("Handed to you", handed, share(handed, merged)),
        ("Merged another way", other, share(other, merged)),
    ]
    return fk.stats(
        "The loop against you",
        tiles if merged else [],
        note=f"Covers the pull requests merged since {since}, when this app first read GitHub."
        " Merged by the loop: the loop recorded the merge itself. Handed to you: the loop handed"
        " it over and did not merge it. Merged another way: the loop recorded neither, so a"
        f" person or a bot's own auto-merge did it. {UNSEEN}, and is not counted.",
        empty="No pull request has been merged since this app first read GitHub.",
    )


def merged_weekly(
    con: sqlite3.Connection, began: str | None, since: str, tz: str, now: dt.datetime
) -> dict[str, Any]:
    """Pull requests merged in each whole week. The first read says when counting began:
    ``weekly`` leaves that week out as a part week, so its stamp is never a point."""
    # only the weeks that can be drawn are read, so the page does not slow as the record grows
    back = (now - dt.timedelta(weeks=14)).strftime("%Y-%m-%dT%H:%M:%SZ")
    merged = con.execute(
        "SELECT closed_at FROM prs WHERE state = 'merged' AND closed_at >= ?", (back,)
    )
    return fk.weekly(
        "Merged each week",
        ([began] if began else []) + [r["closed_at"] for r in merged],
        noun="pull request",
        tz=tz,
        now=now,
        note="Pull requests merged in each whole week, Monday to Sunday, whoever merged them."
        f" The week of {since}, when this app first read GitHub, is a part week and is left out.",
        empty="No whole week of reading GitHub yet.",
    )


def did(con: sqlite3.Connection, tz: str) -> dict[str, Any]:
    """How many pull requests the loop did each thing to: a pull request, not each action."""
    rows = con.execute(
        f"SELECT action, COUNT(DISTINCT {PULL}) n FROM actions"  # nosec B608
        " GROUP BY action ORDER BY n DESC, action"
    ).fetchall()
    every = con.execute(
        f"SELECT COUNT(DISTINCT {PULL}) n, MIN(time) t FROM actions"  # nosec B608
    ).fetchone()
    return fk.bars(
        "What the loop did",
        [(action_word(r["action"]), r["n"], "", ACTION_TONES.get(r["action"], "")) for r in rows],
        note=f"Each bar counts pull requests, not actions, since {day(every['t'], tz)}: one the"
        " loop left on three passes is one under Left."
        f" {pages.count(every['n'], 'pull request', sep=True)} in all, and one can be under"
        " more than one bar.",
        empty="The loop has recorded no action yet.",
    )


def took(con: sqlite3.Connection, since: str) -> dict[str, Any]:
    """How long the merged pull requests were open, in bands of hours and then days."""
    found = con.execute(
        "SELECT (julianday(closed_at) - julianday(created)) * 24 h FROM prs WHERE state = 'merged'"
    )
    # a date that cannot be read gives no length, and one that ends before it starts is wrong
    hours = [r["h"] for r in found if r["h"] is not None and r["h"] >= 0]
    note = ""
    if hours:
        note = (
            "From opened to merged, for the"
            f" {pages.count(len(hours), 'pull request', sep=True)} merged since {since}."
            f" Half were merged within {pages.duration(statistics.median(hours) * 3600)}."
            f" {UNSEEN}, so the quickest are undercounted."
        )
    return fk.bars(
        "Time to merge",
        [(span, n) for span, (_, n) in zip(SPANS, fk.bands(hours, EDGES))],
        note=note,
        empty="No pull request has been merged since this app first read GitHub.",
    )


def busiest(con: sqlite3.Connection, since: str) -> dict[str, Any]:
    """The repositories with the most pull requests, whatever became of them."""
    known = (UNAVAILABLE + "%",)  # an unavailable address is an internal key, not a repository
    rows = con.execute(
        "SELECT repo, COUNT(*) n FROM prs WHERE repo NOT LIKE ?"
        " GROUP BY repo ORDER BY n DESC, repo LIMIT ?",
        (*known, TOP),
    ).fetchall()
    every = con.execute(
        "SELECT COUNT(*) n, COUNT(DISTINCT repo) repos FROM prs WHERE repo NOT LIKE ?", known
    ).fetchone()
    kinds = f"seen since {since}: open, merged and closed alike."
    note = f"Every repository with a pull request {kinds}"
    if every["repos"] > TOP:
        note = (
            f"The {TOP} repositories with the most pull requests {kinds} They hold"
            f" {sum(r['n'] for r in rows):,} of the {every['n']:,} in {every['repos']:,}"
            " repositories."
        )
    return fk.bars(
        "Busiest repositories",
        [(r["repo"], r["n"]) for r in rows],
        note=note,
        empty="No pull request has been seen yet.",
    )


def backlog(
    con: sqlite3.Connection, began: str | None, since: str, tz: str, now: dt.datetime
) -> dict[str, Any]:
    """Pull requests open at the end of each week, from when each was opened and closed. It
    starts at the first read: one closed before then was never stored, so an earlier count
    would be too low."""
    zone, start = ZoneInfo(tz), pages.moment(began)
    today = now.astimezone(zone).date()
    monday = today - dt.timedelta(days=today.weekday())
    ends = []  # each week's Sunday, and the instant it ends as GitHub writes a time
    for back in range(WEEKS - 1, -1, -1):
        week = monday - dt.timedelta(weeks=back)
        at = dt.datetime.combine(week, dt.time(), zone)
        if start and at >= start:
            stamp = at.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            ends.append((week - dt.timedelta(days=1), stamp))
    stamps = [stamp for _, stamp in ends]
    open_at = [0] * len(ends)
    if ends:
        # One read of what was open in the span, each row placed by search. An unavailable
        # pull request with no time closed has no known end, and is left out.
        lasted = con.execute(
            "SELECT created, closed_at, state FROM prs WHERE state = 'open' OR closed_at > ?",
            (stamps[0],),
        )
        for row in lasted:
            still = row["state"] == "open"
            upto = len(ends) if still else bisect.bisect_left(stamps, row["closed_at"])
            for i in range(bisect.bisect_left(stamps, row["created"]), upto):
                open_at[i] += 1
    drawn = [(sunday, n) for (sunday, _), n in zip(ends, open_at)]
    empty = "No week has ended since this app first read GitHub."
    said = ""
    if drawn:
        said = f"{open_at[-1]:,} open at the end of last week"
        said += f", against {open_at[-2]:,} the week before." if len(drawn) > 1 else "."
    # trend words a median over days and leaves its points apart: a level read once a week
    # is one line, said week against week
    one = fk.panel("", drawn, sentence=said, empty=empty, join=True)
    for point, (sunday, n) in zip(one["points"], drawn):
        point["label"] = f"Week ending {dmy(sunday)} · {n:,} open"
    return fk.trend(
        "Open backlog over time",
        [],
        note="Pull requests open at the end of each week, Sunday night, worked out from when"
        f" each was opened and closed. It starts at {since}, when this app first read GitHub:"
        " one closed before then was never stored, so an earlier count would be too low.",
        empty=empty,
    ) | {"panels": [one]}


def dmy(date: dt.date) -> str:
    return f"{date.day} {date:%b %Y}"


def day(stamp: str | None, tz: str) -> str:
    """``2 Dec 2026`` in the app's zone, for a note. The log store writes nine digits of a
    second, which ``parse_time`` reads."""
    at = parse_time(stamp or "")
    if not at:
        return "an unknown day"
    return dmy(at.astimezone(ZoneInfo(tz)))


def build(
    con: sqlite3.Connection, *, tz: str = "UTC", now: dt.datetime | None = None
) -> list[dict[str, Any]]:
    """Every section, the most telling first, each read on the one connection ``mount`` gives.
    ``now`` is for a test that must not hang on the clock."""
    now = now or dt.datetime.now(dt.timezone.utc)
    began = con.execute("SELECT MIN(first_seen) t FROM prs").fetchone()["t"]
    since = day(began, tz)
    return [
        against(con, since),
        merged_weekly(con, began, since, tz, now),
        did(con, tz),
        took(con, since),
        busiest(con, since),
        backlog(con, began, since, tz, now),
    ]


def mount(app: Any, templates: Any, db: DB, tz: str, context: Any) -> None:
    """The Reports page and the phone's route. fieldkit calls ``build`` inside one read
    transaction, so every query runs on the connection it is given."""
    fk.mount(app, templates, build=lambda con: build(con, tz=tz), db=db, context=context)
