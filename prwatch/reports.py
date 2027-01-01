"""The Reports page's figures, as the sections ``fieldkit.reports`` draws and the phone reads.

The app's record starts at its first read of GitHub. A pull request is stored once a read
finds it open, so one that closed before the first read is in no figure counted from pull
requests, and one that opened and ended between two reads is there only if the search still
listed it. What the loop did is read from its own log of actions, which can name one of
those, and never from who GitHub says merged: the loop and a person can merge under one
account."""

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

from .recs import REPLY_KEY
from .repos import UNAVAILABLE
from .sweep import DELIVERED
from .views import ACTION_TONES, action_word, parse_time

TOP = 10  # the rows of the busiest repositories
WEEKS = 26  # how far back the backlog is drawn
# Time to merge in whole seconds, cut to fit the real spread: the middle is about an hour, a
# quarter merge inside 15 minutes and one in twenty takes over a day.
EDGES = (900, 3600, 6 * 3600, 86400, 3 * 86400, 7 * 86400)
SPANS = (
    "Under 15 minutes",
    "15 minutes to 1 hour",
    "1 to 6 hours",
    "6 to 24 hours",
    "1 to 3 days",
    "3 to 7 days",
    "7 days or more",
)
UNSEEN = "One that opened and merged between two reads may never have been seen"
# One pull request, whatever the case of its repository's name: joined text has no collation.
PULL = "lower(repo) || '#' || pr"
ZULU = "%Y-%m-%dT%H:%M:%SZ"  # a time as GitHub writes it, so two compare as text


def share(n: int, whole: int) -> str:
    """A count as a share of the merged pull requests: a few in thousands is not 0%."""
    pct = round(100 * n / whole) if whole else 0  # no merge yet: the tiles are not shown
    return f"{'under 1' if n and not pct else pct}% of merged"


def against(con: sqlite3.Connection, since: str, floor: str) -> dict[str, Any]:
    """Of the pull requests merged, how many the loop merged itself, how many it handed over
    and how many were merged with neither on record."""
    row = con.execute(
        "SELECT COUNT(*) merged, COALESCE(SUM(by_loop), 0) by_loop,"
        " COALESCE(SUM(handed AND NOT by_loop), 0) handed FROM ("
        "SELECT EXISTS (SELECT 1 FROM actions a WHERE a.repo = p.repo AND a.pr = p.number"
        " AND a.action = 'merged') by_loop,"
        " EXISTS (SELECT 1 FROM actions a WHERE a.repo = p.repo AND a.pr = p.number"
        " AND a.action = 'handed-over') handed"
        " FROM prs p WHERE p.state = 'merged' AND p.closed_at >= ?)",
        (floor,),
    ).fetchone()
    merged, by_loop, handed = row["merged"], row["by_loop"], row["handed"]
    other = merged - by_loop - handed
    tiles = [("Merged", merged, f"since {since}")]
    said = " No record of the loop has been read, so its share is not known."
    # with no action on record at all, every merge would read as somebody else's
    if con.execute("SELECT EXISTS (SELECT 1 FROM actions) n").fetchone()["n"]:
        tiles += [
            ("Merged by the loop", by_loop, share(by_loop, merged)),
            ("Handed to you", handed, share(handed, merged)),
            ("Merged another way", other, share(other, merged)),
        ]
        said = (
            " Another way means no merge or hand-over of the loop's is on record: a person, a"
            " bot's own auto-merge, or a record of the loop's not read yet."
        )
    return fk.stats(
        "The loop against you",
        tiles if merged else [],
        note=(
            f"Of the pull requests merged since {since}, when this app first read GitHub.{said}"
            f" {UNSEEN}."
            if merged
            else ""
        ),
        empty="No pull request has been merged since this app first read GitHub.",
    )


def merged_weekly(
    con: sqlite3.Connection,
    began: dt.datetime | None,
    since: str,
    tz: str,
    now: dt.datetime,
    stale: str,
) -> dict[str, Any]:
    """Pull requests merged in each whole week. The first read says when counting began:
    ``weekly`` leaves that week out as a part week, so its stamp is never a point."""
    # only the weeks that can be drawn are read, so the page does not slow as the record grows
    back = now - dt.timedelta(weeks=14)
    # The search can list a pull request merged just before the first read. Counted, it would
    # be the earliest stamp, and the first read's own stamp a merge in a whole week.
    merged = con.execute(
        "SELECT closed_at FROM prs WHERE state = 'merged' AND closed_at >= ?",
        (max(back, began or back).strftime(ZULU),),
    )
    one = fk.weekly(
        "Merged each week",
        ([began] if began else []) + [r["closed_at"] for r in merged],
        noun="pull request",
        tz=tz,
        now=now,
        note=(
            f"Whole weeks, Monday to Sunday, whoever merged. Counting began on {since}, so that"
            f" part week is left out.{stale}"
            if began
            else ""
        ),
        # an empty section's note is not drawn, so its own words say the reads have stopped
        empty="No whole week of reading GitHub yet." + stale,
    )
    # A week with no good read was not watched: a pull request that came and went in it was
    # never seen, so its count is too low and it is no week to compare. With no run in the
    # ledger at all (a database older than it) nothing is known either way.
    reads = con.execute(
        f"SELECT started FROM runs WHERE {DELIVERED} AND started >= ?",  # nosec B608
        (f"{back:%Y-%m-%d %H:%M:%S}",),
    )
    zone = ZoneInfo(tz)  # the week a read is in is the app's week, as the chart's weeks are
    read = {week_of(at, zone).isoformat() for r in reads if (at := pages.moment(r["started"]))}
    for panel in one["panels"] if read else ():
        unread = [p for p in panel["points"] if p["at"] not in read]
        for point in unread:
            point["label"] += " · GitHub not read"
        if unread:
            panel["sentence"] = (
                f"GitHub was not read in {len(unread)} of these weeks, so the weeks are not"
                " compared."
            )
    return one


def did(con: sqlite3.Connection, tz: str) -> dict[str, Any]:
    """How many pull requests the loop did each thing to: a pull request, not each action."""
    pulls: dict[str, set[str]] = {}
    first = ""
    for r in con.execute(f"SELECT action, {PULL} pull, why, time FROM actions"):  # nosec B608
        if REPLY_KEY.match(r["why"]):  # an answer to a survey's issue, which is no pull request
            continue
        pulls.setdefault(r["action"], set()).add(r["pull"])
        first = min(first or r["time"], r["time"])
    rows = sorted(
        ((len(some), action) for action, some in pulls.items()), key=lambda x: (-x[0], x[1])
    )
    every = len(set().union(*pulls.values()))
    return fk.bars(
        "What the loop did",
        [(action_word(action), n, "", ACTION_TONES.get(action, "")) for n, action in rows],
        note=(
            f"Pull requests, not actions, since {day(first, tz)}: one left on three passes"
            f" counts once. {every:,} in all, and one can be in more than one bar."
            if rows
            else ""
        ),
        empty="The loop has recorded no action yet.",
    )


def took(con: sqlite3.Connection, since: str, floor: str) -> dict[str, Any]:
    """How long the merged pull requests were open, in bands of hours and then days."""
    # whole seconds: a difference of two Julian days puts 15 minutes just under 15 minutes
    found = con.execute(
        "SELECT CAST(strftime('%s', closed_at) AS INTEGER)"
        " - CAST(strftime('%s', created) AS INTEGER) s FROM prs"
        " WHERE state = 'merged' AND closed_at >= ?",
        (floor,),
    )
    # a date that cannot be read gives no length, and one that ends before it starts is wrong
    lengths = [r["s"] for r in found if r["s"] is not None and r["s"] >= 0]
    note = ""
    if lengths:
        note = (
            f"Opened to merged, for the {len(lengths):,} merged since {since}: the median is"
            f" {pages.duration(statistics.median(lengths))}. {UNSEEN}, so the quickest are"
            " undercounted."
        )
    return fk.bars(
        "Time to merge",
        [(span, n) for span, (_, n) in zip(SPANS, fk.bands(lengths, EDGES))],
        note=note,
        empty="No merged pull request has a time to merge yet.",
    )


def busiest(con: sqlite3.Connection, since: str, floor: str) -> dict[str, Any]:
    """The repositories with the most pull requests, whatever became of them."""
    # An unavailable address is an internal key, not a repository. One the search still listed
    # after it had ended, before the first read, is not one seen since.
    known = "repo NOT LIKE ? AND (closed_at = '' OR closed_at >= ?)"
    args = (UNAVAILABLE + "%", floor)
    rows = con.execute(
        f"SELECT repo, COUNT(*) n FROM prs WHERE {known}"  # nosec B608
        " GROUP BY repo ORDER BY n DESC, repo LIMIT ?",
        (*args, TOP),
    ).fetchall()
    every = con.execute(
        f"SELECT COUNT(*) n, COUNT(DISTINCT repo) repos FROM prs WHERE {known}", args  # nosec B608
    ).fetchone()
    kinds = f"since {since}, open, merged and closed alike."
    note = f"Every repository with a pull request {kinds}" if rows else ""
    if every["repos"] > TOP:
        note = (
            f"The {TOP} with the most pull requests {kinds} They hold"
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
    con: sqlite3.Connection,
    began: dt.datetime | None,
    since: str,
    tz: str,
    now: dt.datetime,
    stale: str,
) -> dict[str, Any]:
    """Pull requests open at the end of each week, from when each was opened and closed. It
    starts at the first read: one closed before then was never stored, so an earlier count
    would be too low."""
    zone = ZoneInfo(tz)
    monday = week_of(now, zone)
    ends = []  # each week's Sunday, and the instant it ends as GitHub writes a time
    for back in range(WEEKS - 1, -1, -1):
        week = monday - dt.timedelta(weeks=back)
        at = dt.datetime.combine(week, dt.time(), zone)
        if began and at > began:  # a first read on the stroke of Monday saw no Sunday night
            ends.append(
                (week - dt.timedelta(days=1), at.astimezone(dt.timezone.utc).strftime(ZULU))
            )
    stamps = [stamp for _, stamp in ends]
    open_at = [0] * len(ends)
    if ends:
        # One read of what was open in the span, each row placed by search: open on Sunday
        # night is opened before the week ends and not closed before it. A pull request in a
        # repository that became unavailable has no time closed: it is known open until it was
        # last seen, and not after.
        # shortcut: one stretch from opened to closed, so a pull request reopened later counts
        # as open all along; keep each stretch if reopening ever becomes common.
        lasted = con.execute(
            "SELECT * FROM (SELECT created, state, CASE WHEN state != 'open' AND closed_at = ''"
            " THEN strftime('%Y-%m-%dT%H:%M:%SZ', last_seen) ELSE closed_at END ended FROM prs)"
            " WHERE state = 'open' OR ended >= ?",
            (stamps[0],),
        )
        for row in lasted:
            still = row["state"] == "open"
            upto = len(ends) if still else bisect.bisect_right(stamps, row["ended"])
            for i in range(bisect.bisect_right(stamps, row["created"]), upto):
                open_at[i] += 1
    drawn = [(sunday, n) for (sunday, _), n in zip(ends, open_at)]
    empty = "No week has ended since this app first read GitHub." + stale
    said = ""
    if drawn:
        # by its date: after a week of failed reads the last week drawn is not last week
        said = f"{open_at[-1]:,} open at the end of {dmy(drawn[-1][0])}"
        said += f", against {open_at[-2]:,} a week before." if len(drawn) > 1 else "."
    # trend words a median over days and leaves its points apart: a level read once a week
    # is one line, said week against week
    one = fk.panel("", drawn, sentence=said, empty=empty, join=True)
    for point, (sunday, n) in zip(one["points"], drawn):
        point["label"] = f"Week ending {dmy(sunday)} · {n:,} open"
    span = (
        f"It shows the last {WEEKS} weeks."
        if len(ends) == WEEKS
        else f"It starts at {since}: a pull request closed before this app first read GitHub was"
        " never stored, so an earlier count would be too low."
    )
    return fk.trend(
        "Open backlog over time",
        [],
        note=(
            "Open at the end of each week, Sunday night, from when each was opened and closed."
            f" {span} One reopened counts as open all along.{stale}"
            if began
            else ""
        ),
        empty=empty,
    ) | {"panels": [one]}


def dmy(date: dt.date) -> str:
    return f"{date.day} {date:%b %Y}"


def day(stamp: str | None, tz: str) -> str:
    """``2 Dec 2026`` in the app's zone, for a note. The log store writes nine digits of a
    second, which ``parse_time`` reads."""
    at = parse_time(stamp or "")
    return dmy(at.astimezone(ZoneInfo(tz))) if at else "an unknown day"


def week_of(at: dt.datetime, zone: ZoneInfo) -> dt.date:
    """The Monday of a moment's week in the app's zone."""
    date = at.astimezone(zone).date()
    return date - dt.timedelta(days=date.weekday())


def read_span(con: sqlite3.Connection) -> tuple[dt.datetime | None, dt.datetime | None]:
    """When GitHub was first and last read. The first is where every figure starts, and an
    account with nothing open is a read all the same; the last is where the weeks stop."""
    good = f"SELECT started, finished FROM runs WHERE {DELIVERED} ORDER BY id"  # nosec B608
    first, last = con.execute(good + " LIMIT 1").fetchone(), None
    if first:
        last = con.execute(good + " DESC LIMIT 1").fetchone()
    # a database older than its run ledger still knows when it first stored a pull request
    stored = con.execute("SELECT MIN(first_seen) t FROM prs").fetchone()["t"]
    began = min(filter(None, (first and first["started"], stored)), default=None)
    return pages.moment(began), pages.moment(last and (last["finished"] or last["started"]))


def build(
    con: sqlite3.Connection, *, tz: str = "UTC", now: dt.datetime | None = None
) -> list[dict[str, Any]]:
    """Every section, the most telling first, each read on the one connection ``mount`` gives.
    ``now`` is for a test that must not hang on the clock."""
    now = now or dt.datetime.now(dt.timezone.utc)
    zone = ZoneInfo(tz)
    began, read = read_span(con)
    since = dmy(began.astimezone(zone)) if began else ""
    floor = began.strftime(ZULU) if began else ""  # the first read, as GitHub writes a time
    # A week after the last read is not a quiet week: nothing is known of it. The two charts
    # over time stop at that read, and say so once a whole week is missing.
    upto, stale = now, ""
    if read and read < now:
        upto = read
        if week_of(read, zone) < week_of(now, zone):
            stale = (
                f" GitHub was last read on {dmy(read.astimezone(zone))}: later weeks are not drawn."
            )
    return [
        against(con, since, floor),
        merged_weekly(con, began, since, tz, upto, stale),
        did(con, tz),
        took(con, since, floor),
        busiest(con, since, floor),
        backlog(con, began, since, tz, upto, stale),
    ]


def mount(app: Any, templates: Any, db: DB, tz: str, context: Any) -> None:
    """The Reports page and the phone's route. fieldkit calls ``build`` inside one read
    transaction, so every query runs on the connection it is given."""
    fk.mount(app, templates, build=lambda con: build(con, tz=tz), db=db, context=context)
