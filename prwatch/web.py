"""Pages. Sign-in is the cluster's job: the route sits behind the gateway sign-in. Every page
is a read of the app's own database; the one write is "Read now", which starts a sweep."""

from __future__ import annotations

import datetime as dt
import json
import re
import threading
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fieldkit import api, design, metrics, runs, scheduler
from fieldkit.db import DB

from . import sweep
from .config import BOTS, PREFIXES, Settings
from .db import open_db

HERE = Path(__file__).parent
PAGE = 100
# Actions that mean a bump did not simply go through.
TROUBLE = ("fixed", "reran", "handed-over", "closed")
ACTIONS = ("merged", "reran", "rebase", "fixed", "closed", "handed-over", "left", "lesson")
# How a word is shown, and its tone (ok, warn, bad or none), on the pages and the phone alike.
ACTION_WORDS = {"handed-over": "Handed to you", "rebase": "Rebase asked", "reran": "Checks rerun"}
ACTION_TONES = {
    "merged": "ok",
    "fixed": "warn",
    "reran": "warn",
    "handed-over": "bad",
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


def action_word(action: str) -> str:
    return ACTION_WORDS.get(action, action.capitalize())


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


def ago(stamp: str) -> str:
    """'3 h ago' from an ISO or ledger timestamp in UTC; '' when it cannot be read."""
    then = parse_time(stamp)
    if then is None:
        return ""
    minutes = int((dt.datetime.now(dt.timezone.utc) - then).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 90:
        return f"{minutes} min ago"
    return f"{minutes // 60} h ago" if minutes < 2880 else f"{minutes // 1440} days ago"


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


def same_origin(request: Request) -> None:
    """Refuse a write another site's page started."""
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        raise HTTPException(403)
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host", ""):
        raise HTTPException(403)


def create_app(  # pylint: disable=too-many-locals,too-many-statements
    s: Settings, opened: DB | None = None, start_scheduler: bool = False
) -> FastAPI:
    db = opened or open_db(s.common.db_path)
    app = FastAPI(title="prwatch", docs_url=None, redoc_url=None)
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.filters.update(github_url=github_url, ago=ago, whose=whose, action_word=action_word)
    tpl.env.globals.update(
        ACTION_TONES=ACTION_TONES,
        CHECK_WORDS=CHECK_WORDS,
        CHECK_TONES=CHECK_TONES,
        STATE_TONES=STATE_TONES,
    )
    design.mount(app)

    def page(request: Request, name: str, nav: str, **ctx):
        report, _ = latest_report(db)
        last = db.one("SELECT * FROM runs ORDER BY id DESC LIMIT 1")
        base = {
            "nav": nav,
            "version": s.common.version,
            "last": last,
            # What the last read could not show, so a stale page says which part is stale.
            "unread": (
                db.all(
                    "SELECT name, error, partial FROM run_sources WHERE run_id = ?"
                    " AND (error IS NOT NULL OR count IS NULL OR partial) ORDER BY name",
                    last["id"],
                )
                if last
                else []
            ),
            "running": runs.busy(db),
            "loop_last": db.one(
                "SELECT * FROM loop_runs WHERE finished != '' ORDER BY finished DESC LIMIT 1"
            ),
            "needs_count": len(report.get("needs_you") or []),
            "open_count": db.one("SELECT COUNT(*) n FROM prs WHERE state = 'open'")["n"],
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
            f={"owner": owner, "who": who, "checks": checks},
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
            raise HTTPException(404)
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
            more=len(rows) > PAGE,
            n=n,
            ended=ended if n == 1 and not (repo or package or action) else [],
            f={"repo": repo, "package": package, "action": action},
            actions=ACTIONS,
        )

    @app.get("/runs", response_class=HTMLResponse)
    def loop_runs(request: Request):
        rows = db.all(
            "SELECT r.*, (SELECT COUNT(*) FROM actions a WHERE a.pass_id = r.run) AS acted"
            " FROM loop_runs r ORDER BY COALESCE(NULLIF(r.started, ''), r.finished) DESC LIMIT 200"
        )
        mine = db.all("SELECT * FROM runs ORDER BY id DESC LIMIT 20")
        return page(request, "runs.html", "runs", loop_runs=rows, mine=mine)

    @app.get("/newsletters", response_class=HTMLResponse)
    def newsletters(request: Request):
        return page(request, "newsletters.html", "news", days=newsletter_days(db))

    @app.get("/newsletters/{pass_id}", response_class=HTMLResponse)
    def newsletter(request: Request, pass_id: str):
        row = db.one("SELECT time, report FROM passes WHERE id = ?", pass_id)
        if not row:
            raise HTTPException(404)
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

    @app.post("/sweep")
    def sweep_now(request: Request):
        same_origin(request)
        threading.Thread(target=sweep.run, args=(db, s, "manual"), daemon=True).start()
        return RedirectResponse("/", status_code=303)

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


def report_json(report: dict) -> dict:
    """What the Needs you page shows of a report: the headline, the needs and the majors."""
    return {
        "headline": report.get("headline") or "",
        "needs_you": [
            {
                "title": str(n.get("title") or ""),
                "why": str(n.get("why") or ""),
                "url": github_url(n.get("url")) or None,
                "actions": links(n),
                "command": str(n.get("command") or ""),
            }
            for n in report.get("needs_you") or []
        ],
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
    """The read-only JSON the phone app reads, the same queries as the pages."""
    api.mount(
        app,
        name="prwatch",
        version=s.common.version,
        db=db,
        next_run=lambda: scheduler.next_time(s.schedule, s.common.timezone),
        delivered=sweep.DELIVERED,
    )

    @app.get("/api/v1/needs")
    def needs_json() -> dict:
        report, at = latest_report(db)
        return {"published": bool(report), "as_of": api.iso(parse_time(at)), **report_json(report)}

    @app.get("/api/v1/pulls")
    def pulls_json(request: Request) -> dict:
        n = api.page_number(request)
        rows = open_prs(db)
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
