"""What the pages and the phone app both show: the queries, the words, the tones and the
Delegate button. Every read is of the app's own database."""

from __future__ import annotations

import datetime as dt
import json
import re

from fastapi import HTTPException
from fieldkit import api, pages
from fieldkit.db import DB, fingerprint
from fieldkit.find import matches

from .config import BOTS, PREFIXES, Settings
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
from .repos import pass_names, repo_ids, resolve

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
WHO = [("hand-written", "Hand-written"), ("loop", "The loop's")]
CHECKS = [("red", "Failing"), ("pending", "Running"), ("green", "Passing")]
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
# What a press says it was shown: a commit, a decision_id or an entry_id.
SHOWN = re.compile(r"[0-9a-f]{1,64}")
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
STALE = "This has changed since it was shown. Reload it before delegating it."
BODY = "Send an object with repo, pr and key, and nothing else but revision, entry_id and repo_id."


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
    if report and REPO.fullmatch(repo) and not pull:
        issue = int(report[1])
        if not issue or (pr is not None and (not named or pr != issue)):
            return None
        # Unlike generic needs, the report key names the issue even without a pr field.
        pr, named, needs_link = issue, True, False
        key = f"rec-{int(report[2])}" if report[2] else "rec"
    if named and (url or needs_link):
        if not link or (link[1].lower(), int(link[3])) != (repo.lower(), pr):
            return None
    if not named:
        repo, pr = (pull[1], int(pull[3])) if pull else ("", 0)
    if not KEY.fullmatch(key):
        key = "pr" if repo else ""
    return {"repo": repo, "pr": pr, "key": key} if key else None


def entry_id(item: dict) -> str:
    """Keep each action with its own link and role, independent of button order."""
    words = [" ".join(str(item.get(k) or "").split()) for k in ("title", "why")]
    actions = sorted(
        (" ".join(str(b.get("label") or "Open").split()), url, bool(b.get("primary")))
        for b in item.get("actions") or []
        if (url := github_url(b.get("url")))
    )
    shown = [*words, github_url(item.get("url")), actions, str(item.get("command") or "")]
    if "plan_id" in item:
        shown.append(item["plan_id"])
    return fingerprint(json.dumps(shown))


def need_target(db: DB, item: dict, configured: bool) -> dict | None:
    """``target`` with what the page shows of the entry: the stored revision of what it is about
    (a head commit, a survey fingerprint, or "") and its entry_id."""
    t = target(item)
    if not t or (revision := _revision(db, t, configured)) is None:
        return None
    if item.get("_repo_id"):
        t["repo_id"] = item["_repo_id"]
    return {**t, "revision": revision, "entry_id": item.get("_entry_id") or entry_id(item)}


def _revision(db: DB, t: dict, configured: bool) -> str | None:
    """None for a known issue without this pending decision, empty for an unknown revision."""
    if not t["repo"]:
        return ""
    renames = db.get("renames", {})

    def address(of: dict) -> tuple[str, int, str]:
        return renames.get(of["repo"].lower(), of["repo"]).lower(), of["pr"], of["key"]

    repo, number, _ = address(t)
    if row := db.one("SELECT head_sha FROM prs WHERE repo = ? AND number = ?", repo, number):
        return row["head_sha"]
    if not re.fullmatch(r"rec(?:-\d{1,3})?", t["key"]):
        return ""
    survey = recommendations(db, configured)
    for i in survey["waiting"] + survey["done"]:
        if i["kind"] != "issue" or i["number"] != number:
            continue
        if renames.get(i["repo"].lower(), i["repo"]).lower() != repo:
            continue
        if i["state"] != "open":
            return None
        for d in i["decisions"] or [None]:
            if d and d["done"]:
                continue
            if (section := rec_target(i, d)) and address(section) == address(t):
                return section["revision"]
        return None
    return ""


def pr_target(row) -> dict | None:
    """What the Delegate button sends for a pull request, with its head commit as the revision:
    an open one only."""
    if not row or row["state"] != "open":
        return None
    t = {"repo": row["repo"], "pr": row["number"], "key": "pr", "revision": row["head_sha"]}
    if row["repo_id"]:
        t["repo_id"] = row["repo_id"]
    return t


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


def handed(repo: str, number: str, key: str, *shown: str | None) -> tuple[str, int, str]:
    """A delegation's parts, refused (400) unless they have a shape a delegation can take: a
    need's key alone, or a key with a repository and a pull request or issue number. ``shown``
    is what the press says it was shown, each empty or a commit or fingerprint."""
    if (
        not KEY.fullmatch(key)
        or (repo and not REPO.fullmatch(repo))
        or not re.fullmatch(r"\d{1,7}", number)
        or bool(repo) != (int(number) > 0)
    ):
        raise HTTPException(400, NOT_HANDED)
    if any(v and not SHOWN.fullmatch(v) for v in shown):
        raise HTTPException(400, NOT_HANDED)
    return repo, int(number), key


def delegable(db: DB, s: Settings, renames: dict) -> dict[tuple[str, int, str], list]:
    """Every item listed now, with the (revision, entry_id) each of its buttons sends.
    None for the revision means there is no comparison. A report about a survey
    with no matching record requires an empty revision."""

    def address(repo: str, number: int, key: str) -> tuple[str, int, str]:
        return renames.get(repo.lower(), repo).lower(), number, key

    report, _ = latest_report(db, bool(s.recommend))
    found: list[dict | None] = []
    for n in report.get("needs_you") or []:
        if t := need_target(db, n, bool(s.recommend)):
            # An issue key shortens to rec or rec-n. A pull link retains its report key.
            t["survey"] = t["key"].startswith("rec") and t["key"] != n.get("key")
            found.append(t)
    found += [pr_target(r) for r in open_prs(db)]
    for i in recommendations(db, bool(s.recommend))["waiting"]:
        found += [rec_target(i, d) for d in i["decisions"] or [None] if not (d and d["done"])]
    listed: dict[tuple[str, int, str], list] = {}
    for t in found:
        if t:
            stored = t["revision"] if t.get("survey") else t["revision"] or None
            sends = (stored, t.get("entry_id", ""))
            listed.setdefault(address(t["repo"], t["pr"], t["key"]), []).append(sends)
    return listed


def hand_over(
    db: DB,
    s: Settings,
    repo: str,
    number: int,
    key: str,
    *,
    phone: bool,
    revision: str | None = None,
    entry: str | None = None,
    repo_id: int | None = None,
) -> str:
    """Check the lists and record a delegation without a sweep changing them in between.
    ``revision`` and ``entry`` are what the press was shown, None when it does not say: they
    have to be what one of the item's buttons sends now. A pull request without a recorded
    head keeps the submitted revision. A survey revision needs a current match."""
    refused = api.Problem if phone else HTTPException
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        renames = db.get("renames", {})
        name = repo
        repo = renames.get(name.lower(), name)
        if repo_id is not None and repo_ids(db).get(repo.lower()) != repo_id:
            raise refused(409, STALE)
        # An old button can outlive the original pull. Even an identical revision
        # on the only open pull cannot tell which owner the person saw.
        if (
            repo_id is None
            and c.execute("SELECT 1 FROM reused_names WHERE name = ? LIMIT 1", (name,)).fetchone()
        ):
            raise refused(409, STALE)
        sends = delegable(db, s, renames).get((repo.lower(), number, key))
        if not sends:
            if entry:
                raise refused(409, STALE)
            raise refused(404, NOT_LISTED)
        if not any(
            (revision is None or stored is None or revision == stored)
            and (entry is None or entry == shown)
            for stored, shown in sends
        ):
            raise refused(409, STALE)
        c.execute(
            "INSERT OR REPLACE INTO delegations (repo, pr, key, time, revision, entry_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (repo, number, key, now, revision or "", entry or ""),
        )
    return now


def read_report(db: DB, row) -> dict:
    """Resolve the names as this pass meant them, leaving the published report intact."""
    report = json.loads(row["report"])
    names = pass_names(db, row["generation"])
    needs = report.get("needs_you") or []
    ids = repo_ids(db) if needs else {}
    for need in needs:
        # Check the original link against the original fields before changing either.
        t = target(need)
        need["_blocked"] = t is None
        need["_entry_id"] = entry_id(need)
        repo = t["repo"] if t else ""
        need["_repo_id"] = ids.get(names.get(repo.lower(), repo).lower())
    if names:
        for group in ("needs_you", "majors", "handwritten"):
            for item in report.get(group) or []:
                resolve(item, names)
                if group != "handwritten":
                    for link in item.get("actions") or []:
                        resolve(link, names)
    return report


def latest_report(db: DB, configured: bool = False) -> tuple[dict, str]:
    row = db.one("SELECT report, time, generation FROM passes ORDER BY time DESC LIMIT 1")
    if not row:
        return {}, ""
    report = read_report(db, row)
    needs = [n for n in report.get("needs_you") or [] if str(n.get("key")).startswith("rec")]
    if needs and configured:
        renames = db.get("renames", {})
        blocked = blocked_report_targets(db, renames)
        for need in needs:
            if t := target(need):
                repo = renames.get(t["repo"].lower(), t["repo"])
                need["_blocked"] = (repo.lower(), t["pr"], t["key"]) in blocked
    return report, row["time"]


def current_delegations(db: DB, rows: list, configured: bool) -> list[dict]:
    """Match a report press to its own entry. The reader checks the original revision
    against the live item, including any work it has since pushed itself."""
    entries = {}
    renames = db.get("renames", {})
    if any(r["entry_id"] for r in rows):
        report, _ = latest_report(db, configured)
        for item in report.get("needs_you") or []:
            if t := need_target(db, item, configured):
                repo = renames.get(t["repo"].lower(), t["repo"])
                entries[repo.lower(), t["pr"], t["key"], t["entry_id"]] = item
    fields = ("time", "repo", "pr", "key", "revision", "entry_id")
    out = []
    for r in rows:
        row = {k: r[k] for k in fields}
        if r["entry_id"]:
            item = entries.get((r["repo"].lower(), r["pr"], r["key"], r["entry_id"]))
            if item is None:
                continue
            if "plan_id" in item:
                plan = item["plan_id"]
                if not isinstance(plan, str) or not re.fullmatch(r"[0-9a-f]{64}", plan):
                    continue
                row["plan_id"] = plan
        # Survey fingerprints are fixed for the decision. PR heads are checked by the reader.
        if re.fullmatch(r"rec(?:-\d{1,3})?", row["key"]) and len(row["revision"]) == 64:
            if _revision(db, row, configured) != row["revision"]:
                continue
        out.append(row)
    return out


# With a LIMIT in the inner query, only the displayed page needs a last-action lookup.
_OPEN = """
SELECT p.*, (SELECT a.action || ': ' || a.why FROM actions a WHERE a.repo = p.repo
    AND a.pr = p.number ORDER BY a.time DESC, a.idx DESC LIMIT 1) AS last_action
FROM (SELECT * FROM prs WHERE {where} ORDER BY created, repo, number {page}) p
ORDER BY p.created, p.repo, p.number
"""


def open_prs(db: DB) -> list:
    """Every open pull request, oldest first, with the loop's last action on it."""
    return db.all(_OPEN.format(where="state = 'open'", page=""))


def pull_page(db: DB, page: int, q: str, owner: str, who: str, checks: str) -> tuple[list, int]:
    """Filter before paging. A text search includes the last action, so it needs the full rows."""
    conditions, args = ["state = 'open'"], []
    if owner:
        conditions.append("substr(repo, 1, instr(repo, '/') - 1) = ? COLLATE NOCASE")
        args.append(owner)
    if checks:
        conditions.append("checks = ?")
        args.append(checks)
    if who:
        # Same case-sensitive bot and branch tests as lines.whose, including forks.
        conditions.append(
            "CASE WHEN author IN (SELECT value FROM json_each(?)) OR (same_repo AND "
            "EXISTS (SELECT 1 FROM json_each(?) WHERE instr(head_ref, value) = 1)) "
            "THEN 'loop' ELSE 'hand-written' END = ?"
        )
        args.extend([json.dumps(BOTS), json.dumps(PREFIXES), who])
    where = " AND ".join(conditions)
    offset = (page - 1) * api.PER_PAGE
    if q.strip():
        all_rows = db.all(_OPEN.format(where=where, page=""), *args)
        rows = [r for r in all_rows if matches(q, pull_words(r))]
        return rows[offset : offset + api.PER_PAGE], len(rows)
    total = db.one(f"SELECT COUNT(*) n FROM prs WHERE {where}", *args)["n"]  # nosec B608
    shown = db.all(_OPEN.format(where=where, page="LIMIT ? OFFSET ?"), *args, api.PER_PAGE, offset)
    return shown, total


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
