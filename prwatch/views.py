"""What the pages and the phone app both show: the queries, the words, the tones and the
Delegate button. Every read is of the app's own database."""

from __future__ import annotations

import datetime as dt
import json
import re

from fastapi import HTTPException
from fieldkit import api, pages
from fieldkit.db import DB

from .config import Settings
from .lines import pull_lines
from .recs import (
    REPO,
    action_replies,
    blocked_report_targets,
    delegated_text,
    is_number,
    loop_replies,
    rec_target,
    recommendations,
)

# What a read counts: every record it took in (pull requests, the loop's runs, lessons).
ITEMS = ("record", "records")
ACTIONS = (
    "merged",
    "reran",
    "rebase",
    "fixed",
    "closed",
    "rolled-back",
    "handed-over",
    "left",
    "done",
    "lesson",
)
# How a word is shown, and its tone (ok, warn, bad or none), on the pages and the phone alike.
ACTION_WORDS = {
    "done": "Found done",
    "handed-over": "Handed to you",
    "rebase": "Rebase asked",
    "reran": "Checks rerun",
    "rolled-back": "Rolled back",
}
ACTION_TONES = {
    "done": "ok",
    "merged": "ok",
    "fixed": "warn",
    "reran": "warn",
    "handed-over": "bad",
    "rolled-back": "bad",
    "closed": "warn",
}
CHECK_WORDS = {
    "green": "Checks pass",
    "red": "Checks fail",
    "pending": "Checks running",
    "none": "No checks",
}
CHECK_TONES = {"green": "ok", "red": "bad", "pending": "warn"}
# A pass of the loop: anything not listed went wrong.
OUTCOME_TONES = {"changed": "ok", "nothing": "ok", "partial": "warn"}


def action_word(action: str) -> str:
    return ACTION_WORDS.get(action, action.capitalize())


# The only shapes a delegation can take.
KEY = re.compile(r"[a-z0-9-]{1,80}")
# A link to a pull request or an issue, or to a page under it such as its checks.
LINK = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(pull|issues)/(\d{1,7})"
    r"(?:/[A-Za-z0-9/_-]*)?(?:[#?].*)?"
)
# The mail goes out before the pass is published, and the page waits for the sweep after that.
NO_NEWSLETTER = "Newsletter not found. If its mail has just arrived, try again in 15 minutes."
# The Delegate button's words, on the pages and the phone alike.
DELEGATE = "Delegate to the loop"
DELEGATE_AGAIN = "Delegate again"
DELEGATED = "Delegated to the loop."
NOT_HANDED = "That is not something the loop can be handed."
NOT_LISTED = "That is not listed for the loop to take."
BODY = "Send an object with repo, pr and key, and nothing else."


def github_url(value: object) -> str:
    """Links in a report come from the loop, which read them from pull requests: only a
    GitHub link is ever rendered as one."""
    text = str(value or "")
    return text if text.startswith("https://github.com/") else ""


def parse_time(stamp: str) -> dt.datetime | None:
    """An ISO or ledger timestamp in UTC; None when it cannot be read."""
    try:
        # Fractions of a second go first: the log store writes nine digits of them.
        then = dt.datetime.fromisoformat(re.sub(r"\.\d+", "", stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return then if then.tzinfo else then.replace(tzinfo=dt.timezone.utc)


def pass_item(row) -> tuple[str, str]:
    """The loop's last pass as a (tone, text) item of the status line."""
    last = row and {"status": row["outcome"], "finished": row["finished"]}
    tone = OUTCOME_TONES.get(row["outcome"], "bad") if row else None
    return pages.run_item(last, done="Last pass", never="No pass on record", tone=tone)


def source_item(row) -> tuple[str, str]:
    """An account the last read could not show in full."""
    if row["partial"]:
        return "warn", f"{row['name']}: read in part"
    return "bad", f"{row['name']}: not read ({row['error'] or 'no result'})"


def target(item: dict) -> dict | None:
    """What the Delegate button sends for one item of a report: the need's key, and the pull
    request when the item is about one. None when the item names neither, or when its fields
    name one and its link does not lead there: the report is the loop's, and a button must not
    hand over something the row does not show. Only a recommendation's key, which holds the
    issue's number itself, needs no link; one that is there still has to lead to that issue."""
    if item.get("_blocked"):
        return None
    key = str(item.get("key") or "")
    repo, pr = str(item.get("repo") or ""), item.get("pr")
    named = bool(REPO.fullmatch(repo)) and is_number(pr)
    url = github_url(item.get("url"))
    link = LINK.fullmatch(url)
    pull = link if link and link[2] == "pull" else None
    report = re.fullmatch(r"rec-(\d{1,7})(?:-(\d{1,3}))?", key)
    needs_link = True
    if report and REPO.fullmatch(repo) and not pull and int(report[1]) > 0:
        if not named or pr == int(report[1]):
            # Unlike generic needs, the report key names the issue even without a pr field.
            pr, named, needs_link = int(report[1]), True, False
            key = f"rec-{int(report[2])}" if report[2] else "rec"
    if named and (url or needs_link):
        if not link or (link[1].lower(), int(link[3])) != (repo.lower(), pr):
            return None
    if not named:
        repo, pr = (pull[1], int(pull[3])) if pull else ("", 0)
    if not KEY.fullmatch(key):
        key = "pr" if repo else ""
    return {"repo": repo, "pr": pr, "key": key} if key else None


def pr_target(row) -> dict | None:
    """What the Delegate button sends for a pull request: an open one only."""
    if not row or row["state"] != "open":
        return None
    return {"repo": row["repo"], "pr": row["number"], "key": "pr"}


def button(t: dict | None, delegated: dict, replies: dict | None = None) -> dict | None:
    """The Delegate button for a target, as the pages draw it and the phone shows it: the
    target, the button's label and when it was last pressed. None where there is no button.
    The button stays after a press: a later pass can hand the same item back for a new reason.
    A reply is what the loop said back about the item in a pass after the press."""
    if not t:
        return None
    k = (t["repo"].lower(), t["pr"], t["key"])
    when = delegated.get(k)
    label = DELEGATE_AGAIN if when else DELEGATE
    b = {**t, "label": label, "delegated_text": delegated_text(when), "when": when}
    reply = (replies or {}).get(k)
    if when and reply and (later := parse_time(reply[1])) and later > (parse_time(when) or later):
        b["reply"] = reply[0]
        b["reply_text"] = f"The loop replied: {reply[0]}"
    return b


def replies_for(db: DB) -> dict:
    """Every reply the loop gave about a recommendation; the last pass's needs win."""
    return {**action_replies(db), **loop_replies(*latest_report(db))}


def button_json(b: dict | None) -> dict | None:
    return b and {k: v for k, v in b.items() if k != "when"}


def handed(repo: str, number: str, key: str) -> tuple[str, int, str]:
    """A delegation's parts, refused (400) unless they have a shape a delegation can take: a
    need's key alone, or a key with a repository and a pull request or issue number."""
    if (
        not KEY.fullmatch(key)
        or (repo and not REPO.fullmatch(repo))
        or not re.fullmatch(r"\d{1,7}", number)
        or bool(repo) != (int(number) > 0)
    ):
        raise HTTPException(400, NOT_HANDED)
    return repo, int(number), key


def delegable(db: DB, s: Settings, renames: dict) -> set:
    """A report cannot reinstate a delegation the current survey has withdrawn."""

    def address(repo: str, number: int, key: str) -> tuple[str, int, str]:
        return renames.get(repo.lower(), repo).lower(), number, key

    report, _ = latest_report(db, bool(s.recommend))
    found = [target(n) for n in report.get("needs_you") or []]
    found += [pr_target(r) for r in open_prs(db)]
    for i in recommendations(db, bool(s.recommend))["waiting"]:
        found += [rec_target(i, d) for d in i["decisions"] or [None] if not (d and d["done"])]
    return {address(t["repo"], t["pr"], t["key"]) for t in found if t}


def hand_over(db: DB, s: Settings, repo: str, number: int, key: str, *, phone: bool) -> str:
    """Check the lists and record a delegation without a sweep changing them in between."""
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        renames = db.get("renames", {})
        repo = renames.get(repo.lower(), repo)
        if phone or re.fullmatch(r"pr|rec(?:-\d{1,7})?(?:-\d{1,3})?", key):
            if (repo.lower(), number, key) not in delegable(db, s, renames):
                if phone:
                    raise api.Problem(404, NOT_LISTED)
                raise HTTPException(404, NOT_LISTED)
        c.execute(
            "INSERT OR REPLACE INTO delegations VALUES (?, ?, ?, ?)", (repo, number, key, now)
        )
    return now


def latest_report(db: DB, configured: bool = False) -> tuple[dict, str]:
    row = db.one("SELECT report, time FROM passes ORDER BY time DESC LIMIT 1")
    if not row:
        return {}, ""
    report = json.loads(row["report"])
    needs = [n for n in report.get("needs_you") or [] if str(n.get("key")).startswith("rec")]
    if needs and configured:
        renames = db.get("renames", {})
        blocked = blocked_report_targets(db, renames)
        for need in needs:
            if t := target(need):
                repo = renames.get(t["repo"].lower(), t["repo"])
                need["_blocked"] = (repo.lower(), t["pr"], t["key"]) in blocked
    return report, row["time"]


def open_prs(db: DB) -> list:
    """Every open pull request, oldest first, with the loop's last action on it."""
    return db.all(
        "SELECT p.*, (SELECT a.action || ': ' || a.why FROM actions a WHERE a.repo = p.repo"
        " AND a.pr = p.number ORDER BY a.time DESC, a.idx DESC LIMIT 1) AS last_action"
        " FROM prs p WHERE p.state = 'open' ORDER BY p.created"
    )


ACTED = "FROM actions a LEFT JOIN prs p ON p.repo = a.repo AND p.number = a.pr WHERE "


def pull_words(r) -> str:
    """What a search of the open pull requests looks through, on the page and the phone."""
    return f"{r['title']} {pull_lines(r)} {CHECK_WORDS.get(r['checks'], r['checks'])}"


def acted(db: DB, where: list[str], args: list, limit: int, offset: int) -> list:
    """What the loop did, newest first, with the pull request it was done to."""
    return db.all(
        "SELECT a.*, p.title, p.state, p.merged_by, p.url "  # nosec B608
        f"{ACTED}{' AND '.join(where)} ORDER BY a.time DESC, a.idx DESC LIMIT ? OFFSET ?",
        *args,
        limit,
        offset,
    )


def acted_matching(q: str) -> tuple[list[str], list]:
    """The search of what the loop did, as SQL: the words its row shows."""
    if not q.strip():
        return ["1"], []
    return [
        "found(?, a.repo || '#' || a.pr, p.title, a.action,"
        " (SELECT value FROM json_each(?) WHERE key = a.action), a.why,"
        " 'Deploy: ' || NULLIF(a.deploy, ''), a.package, a.from_v, a.to_v, NULLIF(p.state, 'open'))"
    ], [q, json.dumps(ACTION_WORDS)]


def newsletter_days(db: DB) -> list[dict]:
    """One per day, newest first: the first pass of a day is the one whose report was mailed."""
    days: dict[str, dict] = {}
    for row in db.all("SELECT id, time, report FROM passes ORDER BY time"):
        report = json.loads(row["report"])
        day = str(report.get("date") or row["time"][:10])
        days.setdefault(day, {"id": row["id"], "day": day, "report": report})
    return list(reversed(days.values()))
