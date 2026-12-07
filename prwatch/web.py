"""Pages. Sign-in is the cluster's job: the route sits behind the gateway sign-in. Every page
is a read of the app's own database. The writes are "Run now", which starts a sweep, and
"Delegate", which records that an item is the loop's to finish. The loop reads those from
/delegations, the one path the cluster serves without the sign-in: an entry there can only
have come from a signed-in page. The list does not say who pressed the button."""

from __future__ import annotations

import datetime as dt
import json
import re
import threading
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fieldkit import api, design, guard, metrics, pages, runs, scheduler
from fieldkit.db import DB

from . import sweep
from .config import BOTS, PREFIXES, Settings
from .db import open_db

HERE = Path(__file__).parent
PAGE = 100
# Actions that mean a bump did not simply go through.
TROUBLE = ("fixed", "reran", "handed-over", "closed", "rolled-back")
ACTIONS = (
    "merged",
    "reran",
    "rebase",
    "fixed",
    "closed",
    "rolled-back",
    "handed-over",
    "left",
    "lesson",
)
# How a word is shown, and its tone (ok, warn, bad or none), on the pages and the phone alike.
ACTION_WORDS = {
    "handed-over": "Handed to you",
    "rebase": "Rebase asked",
    "reran": "Checks rerun",
    "rolled-back": "Rolled back",
}
ACTION_TONES = {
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
STATE_TONES = {"merged": "ok", "closed": "warn"}
# The Recommendations page's headings and the labels of a decision's paragraphs.
DECISIONS_TITLE = "Needs your decision"
WAITING_TITLE = "Recommended, waiting to merge"
PROCESSED_TITLE = "Processed"
WHAT = "What it does"
BLOCKS = "What blocks it"
# A pass of the loop: anything not listed went wrong.
OUTCOME_TONES = {"changed": "ok", "nothing": "ok", "partial": "warn"}
TABS = [
    ("needs", "Needs you", "/"),
    ("prs", "Pull requests", "/prs"),
    ("history", "History", "/history"),
    ("runs", "Runs", "/runs"),
    ("news", "Newsletters", "/newsletters"),
    ("lessons", "Lessons", "/lessons"),
    ("recs", "Recommendations", "/recommendations"),
]
# What a read counts: every record it took in (pull requests, the loop's runs, lessons).
ITEMS = ("record", "records")


def action_word(action: str) -> str:
    return ACTION_WORDS.get(action, action.capitalize())


# The only shapes a delegation can take.
KEY = re.compile(r"[a-z0-9-]{1,80}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
PULL = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d{1,7})(?:[/#?].*)?"
)
DELEGATION_DAYS = 7  # a delegation not acted on in this time has to be made again
# The Delegate button's words, on the pages and the phone alike.
DELEGATE = "Delegate to the loop"
DELEGATE_AGAIN = "Delegate again"
DELEGATED = "Delegated to the loop."
NOT_HANDED = "That is not something the loop can be handed."
NOT_LISTED = "That is not listed for the loop to take."
BODY = "Send an object with repo, pr and key, and nothing else."
# The Done button's words: a decision settled here leaves the list though its issue stays open.
DONE = "Done"
PUT_BACK = "Put back"
MARKED = "Marked done."
NOT_A_DECISION = "That is not a decision listed now."
DONE_BODY = "Send an object with repo, pr and n, and nothing else."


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
    request when the item is about one. None when the item names neither, or names one pull
    request in its fields and links to another: the report is the loop's, and a button must
    not hand over something the row does not show."""
    key = str(item.get("key") or "")
    repo, pr = str(item.get("repo") or ""), item.get("pr")
    named = bool(REPO.fullmatch(repo)) and isinstance(pr, int) and 0 < pr < 10**7
    link = PULL.fullmatch(str(item.get("url") or ""))
    if named and link and (link[1].lower(), int(link[2])) != (repo.lower(), pr):
        return None
    if not named:
        repo, pr = (link[1], int(link[2])) if link else ("", 0)
    if not KEY.fullmatch(key):
        key = "pr" if repo else ""
    return {"repo": repo, "pr": pr, "key": key} if key else None


def pr_target(row) -> dict | None:
    """What the Delegate button sends for a pull request: an open one only."""
    if not row or row["state"] != "open":
        return None
    return {"repo": row["repo"], "pr": row["number"], "key": "pr"}


def rec_target(i: dict, d: dict | None = None) -> dict:
    """What the Delegate button sends for a survey's decision: section n of the issue, or the
    whole issue ("rec") when it has no numbered sections."""
    return {"repo": i["repo"], "pr": i["number"], "key": f"rec-{d['n']}" if d and d["n"] else "rec"}


def button(t: dict | None, delegated: dict) -> dict | None:
    """The Delegate button for a target, as the pages draw it and the phone shows it: the
    target, the button's label and when it was last pressed. None where there is no button.
    The button stays after a press: a later pass can hand the same item back for a new reason."""
    if not t:
        return None
    when = delegated.get((t["repo"].lower(), t["pr"], t["key"]))
    label = DELEGATE_AGAIN if when else DELEGATE
    return {**t, "label": label, "delegated_text": delegated_text(when), "when": when}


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


def hand_over(db: DB, repo: str, number: int, key: str) -> str:
    """Record that an item is the loop's to finish; pressing again moves its time. Returns the
    time recorded."""
    repo = db.get("renames", {}).get(repo.lower(), repo)  # an old report's name for it
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    with db.tx() as c:
        c.execute(
            "INSERT OR REPLACE INTO delegations VALUES (?, ?, ?, ?)", (repo, number, key, now)
        )
    return now


def whose(pr) -> str:
    mine = pr["author"] in BOTS or (pr["same_repo"] and pr["head_ref"].startswith(PREFIXES))
    return "loop" if mine else "hand-written"


def lesson_blocks(text: str) -> list[tuple[str, str]]:
    """The lessons file as (kind, text) pairs: h1, h2, li or p. Enough for a file the loop
    writes in one plain shape; anything else is shown as a paragraph."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("## "):
            out.append(("h2", line[3:]))
        elif line.startswith("# "):
            out.append(("h1", line[2:]))
        elif line.startswith(("- ", "* ")):
            out.append(("li", line[2:]))
        elif line:
            out.append(("p", line))
    return out


def _plain(text: str) -> str:
    """Markdown from an issue as plain words: link text without its address, no emphasis."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\s+", " ", re.sub(r"[*`]", "", text)).strip()


# A markdown link, then the upstream subject if a dash and backticked words follow it.
SOURCE_LINK = re.compile(r"\[[^\]\n]*\]\(([^)\s]*)\)(?:\s*[—–-]\s*`([^`\n]{1,200})`)?")
UPSTREAM = re.compile(
    r"https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/"
    r"(?:commit/([0-9a-f]{7,40})|pull/([1-9][0-9]{0,6}))"
)


def sources(text: str, own: str = "") -> list[dict]:
    """Where an idea came from: each link in the text to a commit or pull request on GitHub,
    other than in ``own`` (the repository the text lives in). The address is built again from
    the parts read, so nothing else in the text can become a link."""
    out: list[dict] = []
    for m in SOURCE_LINK.finditer(text):
        up = UPSTREAM.fullmatch(m[1])
        if not up or "" in (up[1].strip("."), up[2].strip(".")):  # "." and ".." are no names
            continue
        repo = f"{up[1]}/{up[2]}"
        sha, pr = up[3], up[4]
        url = f"https://github.com/{repo}/" + (f"commit/{sha}" if sha else f"pull/{pr}")
        if repo.lower() == own.lower() or any(s["url"] == url for s in out):
            continue
        out.append(
            {
                "creator": up[1],
                "repo": repo,
                "id": sha[:7] if sha else f"#{pr}",
                "url": url,
                "subject": m[2] or "",
            }
        )
    return out


def _only_sources(para: str) -> bool:
    """A paragraph that says nothing but its source links, their subjects and "and"."""
    rest = SOURCE_LINK.sub(lambda m: "" if UPSTREAM.fullmatch(m[1]) else m[0], para)
    return bool(sources(para)) and not re.sub(r"\band\b|[\s.,;:+—–-]", "", rest)


def decisions(body: str, own: str = "") -> list[dict]:
    """The numbered sections of a survey's issue ("## 1. Title"), one per decision: its number,
    the title and its paragraphs as (label, text), the label being a paragraph's bold opening
    words."""
    parts = re.split(r"^## +(\d{1,3})\. +(.+)$", body, flags=re.M)
    out = []
    for n, title, text in zip(parts[1::3], parts[2::3], parts[3::3]):
        text = re.split(r"^(?:## |---\s*$)", text, maxsplit=1, flags=re.M)[
            0
        ]  # what follows the list
        paras = []
        blocks = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
        # A section opens with where its idea came from.
        found = sources(blocks[0], own) if blocks else []
        if found and _only_sources(blocks[0]):
            blocks = blocks[1:]  # shown as its sources; the words would repeat them
        for para in blocks:
            m = re.match(r"\s*\*\*([^*]+?)\.?\*\*\s*(.*)", para, flags=re.S)
            label, rest = (m.group(1), m.group(2)) if m else ("", para)
            if _plain(rest):
                paras.append((_plain(label), _plain(rest)))
        out.append({"n": int(n), "title": _plain(title), "paras": paras, "sources": found})
    return out


def source_words(src: dict) -> dict:
    """A source as the pages and the phone word it: one line, and its facts."""
    lines = [("By", src["creator"]), ("Repository", src["repo"]), ("Subject", src["subject"])]
    return {
        "text": f"From {src['repo']} {src['id']}",
        "url": src["url"],
        "lines": [{"label": k, "value": v} for k, v in lines if v],
    }


def whole_issue(i: dict) -> dict:
    """An issue with no numbered sections, as its one decision (number 0)."""
    paras = [("", _plain(p)) for p in re.split(r"\n\s*\n", i["body"]) if _plain(p)]
    return {
        "n": 0,
        "title": i["title"],
        "paras": paras,
        "sources": [],
        "done": None,
        "answer": None,
    }


def said(d: dict, label: str) -> str | None:
    """The first paragraph of a decision under a label (WHAT); None if none."""
    return next((t for k, t in d["paras"] if k.lower() == label.lower()), None)


def label_word(label: str) -> str:
    """A paragraph's label as printed in front of it: "What it does."."""
    return f"{label}."


def raised(i: dict, verb: str = "raised") -> str:
    return f"{i['repo']}#{i['number']}, {verb} {pages.ago(i['created'])}"


def delegated_text(when: str | None) -> str | None:
    return f"Delegated {pages.ago(when)}" if when else None


def answer(rows: list, n: int) -> dict | None:
    """The loop's last word on section n of an issue: its newest action there whose reason
    opens "rec-<n>". rows are the issue's actions, newest first."""
    for r in rows:
        m = re.match(rf"rec-{n}\b[\s:,.-]*(\S.*)", r["why"], flags=re.S)
        if m:
            return {"time": r["time"], "text": m.group(1)}
    return None


def answer_text(d: dict) -> str | None:
    a = d.get("answer")
    return f"The loop answered {pages.ago(a['time'])}: {a['text']}" if a else None


def waits(b: dict | None, d: dict) -> bool:
    """Whether a pressed button is still waiting for a pass: not once the loop has answered
    since the press."""
    if not b or not b["when"]:
        return False
    a = d.get("answer")
    said_at, pressed = (parse_time(a["time"]) if a else None), parse_time(b["when"])
    return not (said_at and pressed and said_at >= pressed)


def done_json(i: dict, d: dict) -> dict | None:
    """What the phone sends to mark a decision done; None for an issue with no sections."""
    return {"repo": i["repo"], "pr": i["number"], "n": d["n"], "label": DONE} if d["n"] else None


def outcome(i: dict) -> tuple[str, str]:
    """How a processed recommendation ended, as (word, tone)."""
    if i["kind"] == "decision":
        return DONE, "ok"
    if i["kind"] == "issue":
        return "Decided", "plain"
    return i["state"].capitalize(), STATE_TONES.get(i["state"], "plain")


def recommendations(db: DB, configured: bool = True) -> dict:
    """What the survey left: decisions still open, pull requests waiting, and what is done.
    With no survey configured, nothing: what an earlier survey left is no longer read."""
    got = db.get("recommendations", {}) if configured else {}
    items = sorted(got.get("items") or [], key=lambda i: i["created"], reverse=True)
    waiting = [i for i in items if i["kind"] == "issue" and i["state"] == "open"]
    settled = {
        (r["repo"].lower(), r["pr"], r["n"]): r["time"] for r in db.all("SELECT * FROM settled")
    }
    marked = []
    for i in waiting:
        i["decisions"] = decisions(i["body"], i["repo"])
        said_ = db.all(
            "SELECT time, why FROM actions WHERE repo = ? AND pr = ? ORDER BY time DESC, idx DESC",
            i["repo"],
            i["number"],
        )
        for d in i["decisions"]:
            d["done"] = settled.get((i["repo"].lower(), i["number"], d["n"]))
            d["answer"] = answer(said_, d["n"])
            if d["done"]:
                marked.append(
                    {
                        **i,
                        "kind": "decision",
                        "state": "done",
                        "title": d["title"],
                        "n": d["n"],
                        "closed": d["done"],
                    }
                )
    for i in items:
        if i["kind"] == "pr":
            # None until a sweep has kept the pull request's body.
            i["sources"] = sources(i.get("body") or "", i["repo"])
    # An issue whose sections could not be told apart still counts as one decision.
    count = sum(
        len([d for d in i["decisions"] if not d["done"]]) if i["decisions"] else 1 for i in waiting
    )
    read = got.get("read", "")
    if not configured:
        empty = "No survey configured"
    else:
        empty = "Nothing to decide" if read else "Recommendations not read yet"
    return {
        "read": read,
        "waiting": waiting,
        "count": count,
        "count_text": pages.count(count, "decision"),
        "empty_text": empty,
        "open": [i for i in items if i["kind"] == "pr" and i["state"] == "open"],
        "done": (
            sorted(marked, key=lambda i: i["closed"], reverse=True)
            + [i for i in items if i["state"] != "open"]
        )[:PAGE],
    }


def latest_report(db: DB) -> tuple[dict, str]:
    row = db.one("SELECT report, time FROM passes ORDER BY time DESC LIMIT 1")
    return (json.loads(row["report"]), row["time"]) if row else ({}, "")


def open_prs(db: DB) -> list:
    """Every open pull request, oldest first, with the loop's last action on it."""
    return db.all(
        "SELECT p.*, (SELECT a.action || ': ' || a.why FROM actions a WHERE a.repo = p.repo"
        " AND a.pr = p.number ORDER BY a.time DESC, a.idx DESC LIMIT 1) AS last_action"
        " FROM prs p WHERE p.state = 'open' ORDER BY p.created"
    )


def acted(db: DB, where: list[str], args: list, limit: int, offset: int) -> list:
    """What the loop did, newest first, with the pull request it was done to."""
    return db.all(
        "SELECT a.*, p.title, p.state, p.merged_by, p.url FROM actions a LEFT JOIN prs p"  # nosec B608
        f" ON p.repo = a.repo AND p.number = a.pr WHERE {' AND '.join(where or ['1 = 1'])}"
        " ORDER BY a.time DESC, a.idx DESC LIMIT ? OFFSET ?",
        *args,
        limit,
        offset,
    )


def newsletter_days(db: DB) -> list[dict]:
    """One per day, newest first: the first pass of a day is the one whose report was mailed."""
    days: dict[str, dict] = {}
    for row in db.all("SELECT id, time, report FROM passes ORDER BY time"):
        report = json.loads(row["report"])
        day = str(report.get("date") or row["time"][:10])
        days.setdefault(day, {"id": row["id"], "day": day, "report": report})
    return list(reversed(days.values()))


def biting(db: DB) -> list:
    """Packages the loop had to do more than merge for."""
    marks = ", ".join("?" * len(TROUBLE))
    return db.all(
        "SELECT package, COUNT(*) AS bumps,"  # nosec B608
        f" SUM(action IN ({marks})) AS trouble FROM actions WHERE package != ''"
        " GROUP BY package HAVING trouble > 0 ORDER BY trouble DESC, bumps DESC LIMIT 30",
        *TROUBLE,
    )


def create_app(  # pylint: disable=too-many-locals,too-many-statements
    s: Settings, opened: DB | None = None, start_scheduler: bool = False
) -> FastAPI:
    db = opened or open_db(s.common.db_path)
    app = FastAPI(
        title="prwatch",
        docs_url=None,
        redoc_url=None,
        # No login here, so no CSRF cookie: a write another site made the browser send is refused.
        dependencies=[Depends(guard.same_origin)],
    )
    # /delegations is not an open path: the loop reaches it under the public name.
    hosts = guard.allowed_hosts(s.allowed_hosts, s.common.public_url)
    guard.warn_if_open(hosts, setting="PRWATCH_ALLOWED_HOSTS")
    app.add_middleware(guard.HostGuard, hosts=hosts)
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.filters.update(
        github_url=github_url,
        whose=whose,
        action_word=action_word,
        target=target,
        pr_target=pr_target,
        rec_target=rec_target,
        button=button,
        source_words=source_words,
        said=said,
        label_word=label_word,
        raised=raised,
        delegated_text=delegated_text,
        outcome=outcome,
        answer_text=answer_text,
        waits=waits,
    )
    tpl.env.globals.update(
        ACTION_TONES=ACTION_TONES,
        CHECK_WORDS=CHECK_WORDS,
        CHECK_TONES=CHECK_TONES,
        STATE_TONES=STATE_TONES,
        OUTCOME_TONES=OUTCOME_TONES,
        DECISIONS_TITLE=DECISIONS_TITLE,
        WAITING_TITLE=WAITING_TITLE,
        PROCESSED_TITLE=PROCESSED_TITLE,
        WHAT=WHAT,
        BLOCKS=BLOCKS,
        DONE=DONE,
        PUT_BACK=PUT_BACK,
        WHO=[("hand-written", "Hand-written"), ("loop", "The loop's")],
        CHECKS=[("red", "Failing"), ("pending", "Running"), ("green", "Passing")],
    )
    pages.register(tpl.env, "prwatch", TABS, tz=s.common.timezone)
    design.mount(app)

    def delegations() -> list:
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=DELEGATION_DAYS)
        return db.all(
            "SELECT * FROM delegations WHERE time > ? ORDER BY time",
            since.replace(microsecond=0).isoformat(),
        )

    def delegated() -> dict:
        """When each item was delegated, by (repository, number, key). A stored report can
        still name a repository by a name it had before a rename, so those lead here too."""
        out = {(r["repo"].lower(), r["pr"], r["key"]): r["time"] for r in delegations()}
        for old, new in db.get("renames", {}).items():
            for (repo, pr, key), when in list(out.items()):
                if repo == new.lower():
                    out.setdefault((old, pr, key), when)
        return out

    app.state.delegated = delegated

    def counts() -> dict:
        report, _ = latest_report(db)
        return {
            "needs": len(report.get("needs_you") or []) or None,
            "prs": db.one("SELECT COUNT(*) n FROM prs WHERE state = 'open'")["n"],
            "recs": recommendations(db, bool(s.recommend))["count"] or None,
        }

    def last_pass() -> tuple[str, str]:
        return pass_item(
            db.one("SELECT * FROM loop_runs WHERE finished != '' ORDER BY finished DESC LIMIT 1")
        )

    def page(request: Request, name: str, nav: str, **ctx):
        last = db.one("SELECT * FROM runs ORDER BY id DESC LIMIT 1")
        # What the last read could not show, so a stale page says which part is stale.
        unread = (
            db.all(
                "SELECT name, error, partial FROM run_sources WHERE run_id = ?"
                " AND (error IS NOT NULL OR count IS NULL OR partial) ORDER BY name",
                last["id"],
            )
            if last
            else []
        )
        base = {
            "nav": nav,
            "version": s.common.version,
            "last": last,
            "running": runs.busy(db),
            "status_extra": [last_pass()] + [source_item(u) for u in unread],
            "counts": counts(),
            "delegated": delegated(),
        }
        return tpl.TemplateResponse(request, name, {**base, **ctx})

    @app.get("/", response_class=HTMLResponse)
    def needs(request: Request):
        report, when = latest_report(db)
        return page(request, "needs.html", "needs", report=report, when=when)

    @app.get("/prs", response_class=HTMLResponse)
    def prs(request: Request, owner: str = "", who: str = "", checks: str = ""):
        rows = open_prs(db)
        shown = [
            r
            for r in rows
            if (not owner or r["repo"].lower().startswith(owner.lower() + "/"))
            and (not who or whose(r) == who)
            and (not checks or r["checks"] == checks)
        ]
        return page(
            request,
            "prs.html",
            "prs",
            prs=shown,
            total=len(rows),
            owners=s.owners,
        )

    @app.get("/pr/{owner}/{name}/{number}", response_class=HTMLResponse)
    def pr(request: Request, owner: str, name: str, number: int):
        row = db.one("SELECT * FROM prs WHERE repo = ? AND number = ?", f"{owner}/{name}", number)
        acts = db.all(
            "SELECT * FROM actions WHERE repo = ? AND pr = ? ORDER BY time DESC, idx DESC",
            f"{owner}/{name}",
            number,
        )
        if not row and not acts:
            raise pages.not_found("Pull request not found", "Open Pull requests", "/prs")
        return page(
            request, "pr.html", "history", pr=row, acts=acts, repo=f"{owner}/{name}", number=number
        )

    @app.get("/history", response_class=HTMLResponse)
    def history(request: Request, repo: str = "", package: str = "", action: str = "", n: int = 1):
        where, args = [], []
        for column, value in (("a.repo", repo), ("a.package", package), ("a.action", action)):
            if value:
                where.append(f"{column} = ?")
                args.append(value)
        n = max(1, n)
        rows = acted(db, where, args, PAGE + 1, (n - 1) * PAGE)
        # Pull requests that ended with no action of the loop's on record: merged by a person
        # or by the bot's own auto-merge.
        ended = db.all(
            "SELECT * FROM prs p WHERE p.state != 'open' AND NOT EXISTS (SELECT 1 FROM actions a"
            " WHERE a.repo = p.repo AND a.pr = p.number) ORDER BY p.closed_at DESC LIMIT 50"
        )
        return page(
            request,
            "history.html",
            "history",
            acts=rows[:PAGE],
            pg=pages.pager(n, PAGE, more=len(rows) > PAGE),
            ended=ended if n == 1 and not (repo or package or action) else [],
            f={"repo": repo, "package": package, "action": action},
            actions=[(a, a.capitalize()) for a in ACTIONS],
        )

    def runs_context(_request: Request) -> dict:
        """The Runs page's own panel: the loop's passes, before the app's own reads."""
        rows = db.all(
            "SELECT r.*, (SELECT COUNT(*) FROM actions a WHERE a.pass_id = r.run) AS acted"
            " FROM loop_runs r ORDER BY COALESCE(NULLIF(r.started, ''), r.finished) DESC LIMIT 200"
        )
        return {"nav": "runs", "version": s.common.version, "counts": counts(), "loop_runs": rows}

    pages.runs_page(
        app,
        tpl,
        db=db,
        items=ITEMS,
        schedule=s.schedule,
        tz=s.common.timezone,
        template="runs.html",
        context=runs_context,
        status=lambda _request: [last_pass()],
    )
    pages.run_now(app, start=lambda trigger: sweep.start(db, s, trigger))

    @app.get("/newsletters", response_class=HTMLResponse)
    def newsletters(request: Request):
        return page(request, "newsletters.html", "news", days=newsletter_days(db))

    @app.get("/newsletters/{pass_id}", response_class=HTMLResponse)
    def newsletter(request: Request, pass_id: str):
        row = db.one("SELECT time, report FROM passes WHERE id = ?", pass_id)
        if not row:
            raise pages.not_found("Newsletter not found", "Open Newsletters", "/newsletters")
        return page(
            request, "newsletter.html", "news", report=json.loads(row["report"]), when=row["time"]
        )

    @app.get("/lessons", response_class=HTMLResponse)
    def lessons(request: Request):
        got = db.get("lessons", {})
        return page(
            request,
            "lessons.html",
            "lessons",
            blocks=lesson_blocks(got.get("text", "")),
            read=got.get("read", ""),
            biting=biting(db),
            configured=bool(s.lessons_repo),
        )

    @app.get("/recommendations", response_class=HTMLResponse)
    def recs(request: Request):
        return page(
            request,
            "recommendations.html",
            "recs",
            recs=recommendations(db, bool(s.recommend)),
            delegated=delegated(),
        )

    @app.get("/recommendations/{owner}/{name}/{number}/{n}", response_class=HTMLResponse)
    def rec(request: Request, owner: str, name: str, number: int, n: int):
        """One decision on a page of its own: section n of an open issue, 0 being an issue
        with no numbered sections, shown whole."""
        repo = f"{owner}/{name}"
        for i in recommendations(db, bool(s.recommend))["waiting"]:
            if i["repo"].lower() != repo.lower() or i["number"] != number:
                continue
            found = [d for d in i["decisions"] or [whole_issue(i)] if d["n"] == n]
            if found:
                return page(
                    request,
                    "recommendation.html",
                    "recs",
                    i=i,
                    d=found[0],
                    back=f"/recommendations/{i['repo']}/{number}/{n}",
                    delegated=delegated(),
                )
        raise pages.not_found(
            "Recommendation not found", "Open Recommendations", "/recommendations"
        )

    @app.post("/delegate")
    async def delegate(request: Request):
        form = {k: v[-1] for k, v in parse_qs((await request.body()).decode("utf-8")).items()}
        back = form.get("back", "/")
        hand_over(db, *handed(form.get("repo", ""), form.get("pr", "0"), form.get("key", "")))
        ok = back.startswith("/") and not back.startswith("//") and "\\" not in back
        return RedirectResponse(back if ok else "/", status_code=303)

    def settle(repo: str, number: int, n: int, undo: bool = False) -> None:
        """Mark section n of an open survey issue done (or put it back); 404 unless the pages
        list it now."""
        for i in recommendations(db, bool(s.recommend))["waiting"]:
            if i["repo"].lower() != repo.lower() or i["number"] != number:
                continue
            if n and any(d["n"] == n for d in i["decisions"]):
                now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
                with db.tx() as c:
                    c.execute(
                        "DELETE FROM settled WHERE repo = ? AND pr = ? AND n = ?", (repo, number, n)
                    )
                    if not undo:
                        c.execute(
                            "INSERT INTO settled VALUES (?, ?, ?, ?)", (i["repo"], number, n, now)
                        )
                return
        raise HTTPException(404, NOT_A_DECISION)

    app.state.settle = settle

    @app.post("/recommendations/done")
    async def rec_done(request: Request):
        form = {k: v[-1] for k, v in parse_qs((await request.body()).decode("utf-8")).items()}
        pr, n = form.get("pr", ""), form.get("n", "")
        if not re.fullmatch(r"\d{1,7}", pr) or not re.fullmatch(r"\d{1,3}", n):
            raise HTTPException(400, NOT_A_DECISION)
        settle(form.get("repo", ""), int(pr), int(n), undo=form.get("undo") == "1")
        back = form.get("back", "/recommendations")
        ok = back.startswith("/") and not back.startswith("//") and "\\" not in back
        return RedirectResponse(back if ok else "/recommendations", status_code=303)

    @app.get("/delegations")
    def delegated_items():
        """What the loop reads at the start of a pass. Served without the sign-in, so it holds
        only what a delegation is: a repository, a number, a key and when."""
        return [
            {"time": r["time"], "repo": r["repo"], "pr": r["pr"], "key": r["key"]}
            for r in delegations()
        ]

    metrics.mount(
        app,
        "prwatch",
        s.common.version,
        lambda: runs.last_success(db, sweep.DELIVERED),
        lambda: {
            "open_pull_requests": db.one("SELECT COUNT(*) n FROM prs WHERE state = 'open'")["n"],
            "needs_you": len(latest_report(db)[0].get("needs_you") or []),
        },
    )

    phone(app, db, s)
    pages.errors(app, tpl, version=s.common.version)

    if start_scheduler:
        scheduler.start(s.schedule, s.common.timezone, lambda: sweep.run(db, s), "sweep")
        threading.Thread(target=sweep.run, args=(db, s, "start"), daemon=True).start()
    return app


def links(item: dict) -> list[dict]:
    """A report item's buttons: only those that open GitHub."""
    return [
        {
            "label": b.get("label") or "Open",
            "url": github_url(b.get("url")),
            "primary": bool(b.get("primary")),
        }
        for b in item.get("actions") or []
        if github_url(b.get("url"))
    ]


def report_json(report: dict, delegated: dict | None = None) -> dict:
    """What the Needs you page shows of a report: the headline, the needs and the majors. With
    ``delegated``, each need's Delegate button too (a newsletter has none)."""
    needs = []
    for n in report.get("needs_you") or []:
        need: dict = {
            "title": str(n.get("title") or ""),
            "why": str(n.get("why") or ""),
            "url": github_url(n.get("url")) or None,
            "actions": links(n),
            "command": str(n.get("command") or ""),
        }
        if delegated is not None:
            need["delegate"] = button_json(button(target(n), delegated))
        needs.append(need)
    return {
        "headline": report.get("headline") or "",
        "needs_you": needs,
        "majors": [
            {
                "repo": str(m.get("repo") or ""),
                "pr": m.get("pr") if isinstance(m.get("pr"), int) else None,
                "url": github_url(m.get("url")) or None,
                "package": str(m.get("package") or ""),
                "from": str(m.get("from") or ""),
                "to": str(m.get("to") or ""),
                "outcome": str(m.get("outcome") or ""),
                "what_changed": str(m.get("what_changed") or ""),
                "detail": str(m.get("detail") or ""),
                "live_check": str(m.get("live_check") or ""),
                "actions": links(m),
                "command": str(m.get("command") or ""),
            }
            for m in report.get("majors") or []
        ],
    }


def phone(app: FastAPI, db: DB, s: Settings) -> None:
    """The JSON the phone app reads, the same queries as the pages, and its one write: the
    Delegate button, through the same checks and write as the page's."""
    api.mount(
        app,
        name="prwatch",
        version=s.common.version,
        db=db,
        next_run=lambda: scheduler.next_time(s.schedule, s.common.timezone),
        delivered=sweep.DELIVERED,
        items=ITEMS,
    )

    @app.get("/api/v1/needs")
    def needs_json() -> dict:
        report, at = latest_report(db)
        return {
            "published": bool(report),
            "as_of": api.iso(parse_time(at)),
            **report_json(report, app.state.delegated()),
        }

    @app.get("/api/v1/pulls")
    def pulls_json(request: Request) -> dict:
        n = api.page_number(request)
        rows = open_prs(db)
        when = app.state.delegated()
        return api.paged(
            [
                {
                    "repo": r["repo"],
                    "number": r["number"],
                    "title": r["title"],
                    "author": r["author"],
                    "whose": whose(r),
                    "draft": bool(r["draft"]),
                    "checks": r["checks"],
                    "checks_word": CHECK_WORDS.get(r["checks"], r["checks"]),
                    "checks_tone": CHECK_TONES.get(r["checks"], ""),
                    "failing": r["failing"],
                    "conflict": r["mergeable"] == "dirty",
                    "created_at": api.iso(parse_time(r["created"])),
                    "url": github_url(r["url"]) or None,
                    "last_action": r["last_action"] or "",
                    "delegate": button_json(button(pr_target(r), when)),
                }
                for r in rows[(n - 1) * api.PER_PAGE : n * api.PER_PAGE]
            ],
            n,
            len(rows),
        )

    @app.get("/api/v1/history")
    def history_json(request: Request) -> dict:
        n = api.page_number(request)
        total = db.one("SELECT COUNT(*) n FROM actions")["n"]
        rows = acted(db, [], [], api.PER_PAGE, (n - 1) * api.PER_PAGE)
        return api.paged(
            [
                {
                    "time": api.iso(parse_time(a["time"])),
                    "repo": a["repo"],
                    "pr": a["pr"],
                    "title": a["title"] or "",
                    "url": github_url(a["url"]) or None,
                    "action": a["action"],
                    "action_word": action_word(a["action"]),
                    "action_tone": ACTION_TONES.get(a["action"], ""),
                    "why": a["why"],
                    "deploy": a["deploy"],
                    "package": a["package"],
                    "from": a["from_v"],
                    "to": a["to_v"],
                    "ended": a["state"] if a["state"] and a["state"] != "open" else None,
                    "ended_tone": STATE_TONES.get(a["state"] or "", ""),
                }
                for a in rows
            ],
            n,
            total,
        )

    @app.get("/api/v1/newsletters")
    def newsletters_json(request: Request) -> dict:
        n = api.page_number(request)
        days = newsletter_days(db)
        return api.paged(
            [
                {"id": d["id"], "day": d["day"], "headline": d["report"].get("headline") or ""}
                for d in days[(n - 1) * api.PER_PAGE : n * api.PER_PAGE]
            ],
            n,
            len(days),
        )

    @app.get("/api/v1/newsletters/{pass_id}")
    def newsletter_json(pass_id: str) -> dict:
        row = db.one("SELECT id, time, report FROM passes WHERE id = ?", pass_id)
        if not row:
            raise api.Problem(404, "No newsletter by that id.")
        report = json.loads(row["report"])
        return {
            "id": row["id"],
            "day": str(report.get("date") or row["time"][:10]),
            "time": api.iso(parse_time(row["time"])),
            **report_json(report),
            "handwritten": [
                {
                    "title": str(h.get("title") or ""),
                    "url": github_url(h.get("url")) or None,
                    "age_days": h.get("age_days"),
                    "checks": str(h.get("checks") or ""),
                    "checks_word": CHECK_WORDS.get(
                        str(h.get("checks") or ""), str(h.get("checks") or "")
                    ),
                    "open_threads": h.get("open_threads") or 0,
                }
                for h in report.get("handwritten") or []
            ],
            "footer": str(report.get("footer") or ""),
        }

    @app.get("/api/v1/recommendations")
    def recommendations_json() -> dict:
        recs = recommendations(db, bool(s.recommend))
        when = app.state.delegated()
        decided = []
        for i in recs["waiting"]:
            for d in i["decisions"] or [whole_issue(i)]:
                if d["done"]:
                    continue
                b = cast(dict, button(rec_target(i, d), when))  # a decision always has one
                decided.append(
                    {
                        "id": f"{i['repo']}/{i['number']}/{d['n']}",
                        "title": d["title"],
                        "what": said(d, WHAT),
                        "blocks": said(d, BLOCKS),
                        "paragraphs": [f"{label_word(k)} {t}" if k else t for k, t in d["paras"]],
                        "sources": [source_words(x) for x in d["sources"]],
                        "issue_url": github_url(i["url"]) or None,
                        "raised_text": raised(i),
                        "delegated_text": b["delegated_text"],
                        "delegate": button_json(b),
                        "answer_text": answer_text(d),
                        "done": done_json(i, d),
                    }
                )
        done = []
        for i in recs["done"]:
            word, tone = outcome(i)
            done.append(
                {
                    "id": f"{i['repo']}/{i['number']}"
                    + (f"/{i['n']}" if i["kind"] == "decision" else ""),
                    "title": i["title"],
                    "repo": i["repo"],
                    "number": i["number"],
                    "url": github_url(i["url"]) or None,
                    "outcome": word,
                    "tone": tone,
                    "when": pages.local(i["closed"], s.common.timezone),
                }
            )
        return {
            "decisions_title": DECISIONS_TITLE,
            "waiting_title": WAITING_TITLE,
            "processed_title": PROCESSED_TITLE,
            "what_label": label_word(WHAT),
            "blocks_label": label_word(BLOCKS),
            "decisions_text": recs["count_text"],
            "decisions": decided,
            "waiting": [
                {
                    "id": f"{i['repo']}/{i['number']}",
                    "title": i["title"],
                    "repo": i["repo"],
                    "number": i["number"],
                    "url": github_url(i["url"]) or None,
                    "note": raised(i, "opened"),
                    "sources": [source_words(x) for x in i["sources"]],
                }
                for i in recs["open"]
            ],
            "processed": done,
            "empty_text": recs["empty_text"],
        }

    def delegable() -> set:
        """Every item a page now draws the Delegate button for."""
        report, _ = latest_report(db)
        found = [target(n) for n in report.get("needs_you") or []]
        found += [pr_target(r) for r in open_prs(db)]
        for i in recommendations(db, bool(s.recommend))["waiting"]:
            found += [rec_target(i, d) for d in i["decisions"] or [None] if not (d and d["done"])]
        return {(t["repo"].lower(), t["pr"], t["key"]) for t in found if t}

    @app.post("/api/v1/delegate")
    async def delegate_json(request: Request) -> dict:
        """The page's Delegate button, for an item the pages list now."""
        try:
            body = json.loads(await request.body())
        except ValueError as exc:
            raise api.Problem(400, BODY) from exc
        if (
            not isinstance(body, dict)
            or set(body) != {"repo", "pr", "key"}
            or not isinstance(body["repo"], str)
            or not isinstance(body["key"], str)
            or type(body["pr"]) is not int  # pylint: disable=unidiomatic-typecheck  # not a bool
        ):
            raise api.Problem(400, BODY)
        repo, number, key = handed(body["repo"], str(body["pr"]), body["key"])
        if (repo.lower(), number, key) not in delegable():
            raise api.Problem(404, NOT_LISTED)
        when = hand_over(db, repo, number, key)
        return {"delegated_text": delegated_text(when), "message": DELEGATED}

    @app.post("/api/v1/recommendations/done")
    async def done_from_phone(request: Request) -> dict:
        """The page's Done button, for a decision the pages list now."""
        try:
            body = json.loads(await request.body())
        except ValueError as exc:
            raise api.Problem(400, DONE_BODY) from exc
        if (
            not isinstance(body, dict)
            or set(body) != {"repo", "pr", "n"}
            or not isinstance(body["repo"], str)
            or type(body["pr"]) is not int  # pylint: disable=unidiomatic-typecheck  # not a bool
            or type(body["n"]) is not int  # pylint: disable=unidiomatic-typecheck
        ):
            raise api.Problem(400, DONE_BODY)
        try:
            app.state.settle(body["repo"], body["pr"], body["n"])
        except HTTPException as exc:
            raise api.Problem(404, NOT_A_DECISION) from exc
        return {"message": MARKED}

    @app.get("/api/v1/lessons")
    def lessons_json() -> dict:
        got = db.get("lessons", {})
        return {
            "configured": bool(s.lessons_repo),
            "read_at": api.iso(parse_time(got.get("read", ""))),
            "blocks": [{"kind": k, "text": x} for k, x in lesson_blocks(got.get("text", ""))],
            "packages": [
                {"package": b["package"], "bumps": b["bumps"], "trouble": b["trouble"]}
                for b in biting(db)
            ],
        }
