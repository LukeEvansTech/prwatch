"""Pages. Sign-in is the cluster's job: the route sits behind the gateway sign-in. Every page
is a read of the app's own database. The writes are "Read now", which starts a sweep, and
"Delegate", which records that an item is the loop's to finish. The loop reads those from
/delegations, the one path the cluster serves without the sign-in: an entry there can only
have come from a signed-in page. The list does not say who pressed the button."""

from __future__ import annotations

import datetime as dt
import json
import re
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fieldkit import design, metrics, runs, scheduler
from fieldkit.db import DB

from . import sweep
from .config import BOTS, PREFIXES, Settings
from .db import open_db

HERE = Path(__file__).parent
PAGE = 100
# Actions that mean a bump did not simply go through.
TROUBLE = ("fixed", "reran", "handed-over", "closed", "rolled-back")
# The only shapes a delegation can take.
KEY = re.compile(r"[a-z0-9-]{1,80}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
PULL = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d{1,7})(?:[/#?].*)?"
)
DELEGATION_DAYS = 7  # a delegation not acted on in this time has to be made again


def github_url(value: object) -> str:
    """Links in a report come from the loop, which read them from pull requests: only a
    GitHub link is ever rendered as one."""
    text = str(value or "")
    return text if text.startswith("https://github.com/") else ""


def ago(stamp: str) -> str:
    """'3 h ago' from an ISO or ledger timestamp in UTC; '' when it cannot be read."""
    try:
        # Fractions of a second go first: the log store writes nine digits of them.
        then = dt.datetime.fromisoformat(re.sub(r"\.\d+", "", stamp).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if then.tzinfo is None:
        then = then.replace(tzinfo=dt.timezone.utc)
    minutes = int((dt.datetime.now(dt.timezone.utc) - then).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 90:
        return f"{minutes} min ago"
    return f"{minutes // 60} h ago" if minutes < 2880 else f"{minutes // 1440} days ago"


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
    tpl.env.filters.update(github_url=github_url, ago=ago, whose=whose, target=target)
    design.mount(app)

    def latest_report() -> tuple[dict, str]:
        row = db.one("SELECT report, time FROM passes ORDER BY time DESC LIMIT 1")
        return (json.loads(row["report"]), row["time"]) if row else ({}, "")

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

    def page(request: Request, name: str, nav: str, **ctx):
        report, _ = latest_report()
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
            "delegated": delegated(),
        }
        return tpl.TemplateResponse(request, name, {**base, **ctx})

    @app.get("/", response_class=HTMLResponse)
    def needs(request: Request):
        report, when = latest_report()
        return page(request, "needs.html", "needs", report=report, when=when)

    @app.get("/prs", response_class=HTMLResponse)
    def prs(request: Request, owner: str = "", who: str = "", checks: str = ""):
        rows = db.all(
            "SELECT p.*, (SELECT a.action || ': ' || a.why FROM actions a WHERE a.repo = p.repo"
            " AND a.pr = p.number ORDER BY a.time DESC, a.idx DESC LIMIT 1) AS last_action"
            " FROM prs p WHERE p.state = 'open' ORDER BY p.created"
        )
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
        where, args = ["1 = 1"], []
        for column, value in (("a.repo", repo), ("a.package", package), ("a.action", action)):
            if value:
                where.append(f"{column} = ?")
                args.append(value)
        n = max(1, n)
        rows = db.all(
            "SELECT a.*, p.title, p.state, p.merged_by FROM actions a LEFT JOIN prs p"  # nosec B608
            f" ON p.repo = a.repo AND p.number = a.pr WHERE {' AND '.join(where)}"
            " ORDER BY a.time DESC, a.idx DESC LIMIT ? OFFSET ?",
            *args,
            PAGE + 1,
            (n - 1) * PAGE,
        )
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
            actions=(
                "merged",
                "reran",
                "rebase",
                "fixed",
                "closed",
                "rolled-back",
                "handed-over",
                "left",
                "lesson",
            ),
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
        # One per day: the first pass of a day is the one whose report was mailed.
        days: dict[str, dict] = {}
        for row in db.all("SELECT id, time, report FROM passes ORDER BY time"):
            report = json.loads(row["report"])
            day = str(report.get("date") or row["time"][:10])
            days.setdefault(day, {"id": row["id"], "day": day, "report": report})
        return page(request, "newsletters.html", "news", days=list(reversed(days.values())))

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
        marks = ", ".join("?" * len(TROUBLE))
        biting = db.all(
            "SELECT package, COUNT(*) AS bumps,"  # nosec B608
            f" SUM(action IN ({marks})) AS trouble FROM actions WHERE package != ''"
            " GROUP BY package HAVING trouble > 0 ORDER BY trouble DESC, bumps DESC LIMIT 30",
            *TROUBLE,
        )
        return page(
            request,
            "lessons.html",
            "lessons",
            blocks=lesson_blocks(got.get("text", "")),
            read=got.get("read", ""),
            biting=biting,
            configured=bool(s.lessons_repo),
        )

    @app.post("/sweep")
    def sweep_now(request: Request):
        same_origin(request)
        threading.Thread(target=sweep.run, args=(db, s, "manual"), daemon=True).start()
        return RedirectResponse("/", status_code=303)

    @app.post("/delegate")
    async def delegate(request: Request):
        same_origin(request)
        form = {k: v[-1] for k, v in parse_qs((await request.body()).decode("utf-8")).items()}
        repo, key, back = form.get("repo", ""), form.get("key", ""), form.get("back", "/")
        number = form.get("pr", "0")
        if (
            not KEY.fullmatch(key)
            or (repo and not REPO.fullmatch(repo))
            or not re.fullmatch(r"\d{1,7}", number)
            or bool(repo) != (int(number) > 0)
        ):
            raise HTTPException(400, "That is not something the loop can be handed.")
        repo = db.get("renames", {}).get(repo.lower(), repo)  # an old report's name for it
        with db.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO delegations VALUES (?, ?, ?, ?)",
                (
                    repo,
                    int(number),
                    key,
                    dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
                ),
            )
        ok = back.startswith("/") and not back.startswith("//") and "\\" not in back
        return RedirectResponse(back if ok else "/", status_code=303)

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
            "needs_you": len(latest_report()[0].get("needs_you") or []),
        },
    )

    if start_scheduler:
        scheduler.start(s.schedule, s.common.timezone, lambda: sweep.run(db, s), "sweep")
        threading.Thread(target=sweep.run, args=(db, s, "start"), daemon=True).start()
    return app
