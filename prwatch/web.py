"""Pages. Sign-in is the cluster's job: the route sits behind the gateway sign-in. Every page
is a read of the app's own database. The writes are "Run now", which starts a sweep, and
"Delegate", which records that an item is the loop's to finish. The loop reads those from
/delegations, the one path the cluster serves without the sign-in: an entry there can only
have come from a signed-in page. The list does not say who pressed the button."""

from __future__ import annotations

import datetime as dt
import re
import threading
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fieldkit import design, guard, mail, metrics, pages, runs, scheduler
from fieldkit.db import DB, matches_fingerprint

from . import opener, phone, reports, sweep
from .config import Settings
from .db import open_db
from .lessons import biting, lesson_blocks, lessons_matching
from .lines import whose
from .recs import (
    BLOCKS,
    CHANGED,
    DECISIONS_TITLE,
    DONE,
    NOT_A_DECISION,
    PAGE,
    PROCESSED_TITLE,
    PUT_BACK,
    STATE_TONES,
    WAITING_TITLE,
    WHAT,
    current_sections,
    delegated_text,
    label_word,
    mark_done,
    outcome,
    put_back,
    raised,
    rec_target,
    recommendations,
    said,
    source_words,
    whole_issue,
    withdraw_ambiguous,
)
from .repos import DELEGATION_DAYS, UNAVAILABLE, matches_owner, repo_label
from .views import (
    ACTION_TONES,
    ACTIONS,
    CHECK_TONES,
    CHECK_WORDS,
    CHECKS,
    ITEMS,
    NO_NEWSLETTER,
    NOT_HANDED,
    OUTCOME_TONES,
    WHO,
    acted,
    acted_matching,
    action_word,
    button,
    current_delegations,
    github_url,
    hand_over,
    handed,
    latest_report,
    need_target,
    newsletter_days,
    open_prs,
    pass_item,
    pr_target,
    pull_words,
    read_report,
    replies_for,
    source_item,
)

HERE = Path(__file__).parent
TABS = [
    ("needs", "Needs you", "/"),
    ("prs", "Pull requests", "/prs"),
    ("history", "History", "/history"),
    ("news", "Newsletters", "/newsletters"),
    ("lessons", "Lessons", "/lessons"),
    ("recs", "Recommendations", "/recommendations"),
    ("reports", "Reports", "/reports"),
    ("runs", "Runs", "/runs"),
]


def create_app(  # pylint: disable=too-many-locals,too-many-statements
    s: Settings, opened: DB | None = None, start_scheduler: bool = False
) -> FastAPI:
    db = opened or open_db(s.common.db_path)
    if s.recommend:
        with db.tx() as c:
            withdraw_ambiguous(c)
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
        repo_label=repo_label,
        whose=whose,
        pull_words=pull_words,
        action_word=action_word,
        need_target=lambda item: need_target(db, item, bool(s.recommend)),
        pr_target=pr_target,
        rec_target=rec_target,
        button=button,
        source_words=source_words,
        said=said,
        label_word=label_word,
        raised=raised,
        delegated_text=delegated_text,
        outcome=outcome,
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
        WHO=WHO,
        CHECKS=CHECKS,
    )
    pages.register(tpl.env, "prwatch", TABS, tz=s.common.timezone)
    # a global, so every page shows Sign out: the shared Runs and error pages too
    tpl.env.globals["sign_out_url"] = s.common.sign_out_url
    design.mount(app)
    # the newsletter mail's Open in PRwatch button; the phone app opens it from 0.5.0
    mail.open_page(app, tpl, db=db, since="0.5.0")

    def delegations() -> list:
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=DELEGATION_DAYS)
        # The loop can read an imported press before the first sweep, or
        # after a timeout. Withhold it while two owners still share a name.
        return db.all(
            "WITH recent AS (SELECT * FROM delegations WHERE time > ? "
            "AND repo NOT IN (SELECT repo FROM unresolved_names) AND repo NOT LIKE ?) "
            "SELECT * FROM recent WHERE repo NOT IN ("
            "SELECT repo FROM prs WHERE repo IN (SELECT repo FROM recent) "
            "GROUP BY repo HAVING MIN(repo_id) != MAX(repo_id)) ORDER BY time",
            since.replace(microsecond=0).isoformat(),
            UNAVAILABLE + "%",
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
        report, _ = latest_report(db, bool(s.recommend))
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
        report, when = latest_report(db, bool(s.recommend))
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
    def history(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        request: Request,
        repo: str = "",
        package: str = "",
        did: str = "",  # not "action": a field of that name hides the form's own address
        q: str = "",
        n: int = 1,
    ):
        if old := request.query_params.get("action"):  # what a link saved before "did" says
            return RedirectResponse(
                pages.href("/history", request.query_params, action=None, did=old), status_code=303
            )
        where, args = acted_matching(q)
        for column, value in (("a.repo", repo), ("a.package", package), ("a.action", did)):
            if value:
                where.append(f"{column} = ?")
                args.append(value)
        n = max(1, n)
        rows = acted(db, where, args, PAGE + 1, (n - 1) * PAGE)
        # Pull requests that ended with no action of the loop's on record: merged by a person
        # or by the bot's own auto-merge.
        ended = db.all(
            "SELECT * FROM prs p WHERE p.state != 'open' AND NOT EXISTS (SELECT 1 FROM actions a"
            " WHERE a.repo = p.repo AND a.pr = p.number)"
            " AND found(?, p.repo || '#' || p.number, p.title, p.state, p.merged_by)"
            " ORDER BY p.closed_at DESC LIMIT 50",
            q,
        )
        return page(
            request,
            "history.html",
            "history",
            acts=rows[:PAGE],
            pg=pages.pager(n, PAGE, more=len(rows) > PAGE),
            ended=ended if n == 1 and not (repo or package or did) else [],
            f={"repo": repo, "package": package, "did": did, "q": q.strip()},
            actions=[(a, a.capitalize()) for a in ACTIONS],
        )

    reports.mount(
        app,
        tpl,
        db,
        s.common.timezone,
        context=lambda _request: {
            "nav": "reports",
            "version": s.common.version,
            "counts": counts(),
        },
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
        sources=sweep.SOURCES,
    )
    pages.run_now(app, start=lambda trigger: sweep.start(db, s, trigger))

    @app.get("/newsletters", response_class=HTMLResponse)
    def newsletters(request: Request):
        return page(request, "newsletters.html", "news", days=newsletter_days(db))

    @app.get("/newsletters/{pass_id}", response_class=HTMLResponse)
    def newsletter(request: Request, pass_id: str):
        row = db.one("SELECT time, report, generation, unwatched FROM passes WHERE id = ?", pass_id)
        if not row:
            raise pages.not_found(NO_NEWSLETTER, "Open Newsletters", "/newsletters")
        return page(
            request, "newsletter.html", "news", report=read_report(db, row), when=row["time"]
        )

    @app.get("/lessons", response_class=HTMLResponse)
    def lessons(request: Request, q: str = ""):
        got = db.get("lessons", {})
        return page(
            request,
            "lessons.html",
            "lessons",
            blocks=lesson_blocks(lessons_matching(q, got.get("text", ""))),
            read=got.get("read", ""),
            biting=biting(db, q),
            q=q.strip(),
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
            replies=replies_for(db),
        )

    @app.get("/recommendations/{owner}/{name}/{number}/{n}", response_class=HTMLResponse)
    def rec(request: Request, owner: str, name: str, number: int, n: str):
        """One decision on a page of its own: section n of an open issue, 0 being an issue
        with no numbered sections, shown whole."""
        repo = f"{owner}/{name}"
        for i in recommendations(db, bool(s.recommend))["waiting"]:
            if i["repo"].lower() != repo.lower() or i["number"] != number:
                continue
            found = [d for d in i["decisions"] or [whole_issue(i)] if d["route"] == n]
            if found:
                return page(
                    request,
                    "recommendation.html",
                    "recs",
                    i=i,
                    d=found[0],
                    back=f"/recommendations/{i['repo']}/{number}/{n}",
                    delegated=delegated(),
                    replies=replies_for(db),
                )
        raise pages.not_found(
            "Recommendation not found", "Open Recommendations", "/recommendations"
        )

    def form_repo_id(form: dict, message: str) -> int | None:
        value = form.get("repo_id")
        if value is None:
            return None
        if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) > 2**63 - 1:
            raise HTTPException(400, message)
        return int(value)

    @app.post("/delegate")
    async def delegate(request: Request):
        form = {k: v[-1] for k, v in parse_qs((await request.body()).decode("utf-8")).items()}
        back = form.get("back", "/")
        # An empty field is not in the form: the page had nothing to show there.
        revision, entry = form.get("revision", ""), form.get("entry_id", "")
        repo, number, key = handed(
            form.get("repo", ""), form.get("pr", "0"), form.get("key", ""), revision, entry
        )
        hand_over(
            db,
            s,
            repo,
            number,
            key,
            phone=False,
            revision=revision,
            entry=entry,
            repo_id=form_repo_id(form, NOT_HANDED),
        )
        ok = back.startswith("/") and not back.startswith("//") and "\\" not in back
        return RedirectResponse(back if ok else "/", status_code=303)

    def settle(
        repo: str,
        number: int,
        n: int,
        decision_id: str,
        *,
        undo: bool = False,
        repo_id: int | None = None,
    ) -> None:
        """Validate the displayed section and write against the same survey snapshot."""
        with db.tx() as c:
            c.execute("BEGIN IMMEDIATE")
            if not matches_owner(db, repo, repo_id):
                raise HTTPException(409, CHANGED)
            found = current_sections(c, repo, number, n) if s.recommend else []
            if not found:
                raise HTTPException(404, NOT_A_DECISION)
            if len(found) != 1 or not matches_fingerprint(c, decision_id, found[0]["decision_id"]):
                raise HTTPException(409, CHANGED)
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            if undo:
                put_back(c, repo, number, n, now, decision_id)
            else:
                mark_done(c, repo, number, n, now, decision_id)

    app.state.settle = settle

    @app.post("/recommendations/done")
    async def rec_done(request: Request):
        form = {k: v[-1] for k, v in parse_qs((await request.body()).decode("utf-8")).items()}
        pr, n = form.get("pr", ""), form.get("n", "")
        if not re.fullmatch(r"\d{1,7}", pr) or not re.fullmatch(r"\d{1,3}", n):
            raise HTTPException(400, NOT_A_DECISION)
        settle(
            form.get("repo", ""),
            int(pr),
            int(n),
            form.get("decision_id", ""),
            undo=form.get("undo") == "1",
            repo_id=form_repo_id(form, NOT_A_DECISION),
        )
        back = form.get("back", "/recommendations")
        ok = back.startswith("/") and not back.startswith("//") and "\\" not in back
        return RedirectResponse(back if ok else "/recommendations", status_code=303)

    @app.get("/delegations")
    def delegated_items():
        """What the loop reads at the start of a pass. Served without the sign-in, so it holds
        only what a delegation is: a repository, a number, a key, when, and what was shown at
        the press, including the plan fingerprint when the report supplied one.
        """
        return current_delegations(db, delegations(), bool(s.recommend))

    metrics.mount(
        app,
        "prwatch",
        s.common.version,
        lambda: runs.last_success(db, sweep.DELIVERED),
        lambda: {
            "open_pull_requests": db.one("SELECT COUNT(*) n FROM prs WHERE state = 'open'")["n"],
            "needs_you": len(latest_report(db)[0].get("needs_you") or []),
            # only while there is a key, so it never reads as "none signed" where none can be
            **(
                {
                    "pass_records": metrics.Family(
                        [({"result": k}, n) for k, n in db.get("pass_records", {}).items()],
                        help="Pass records in the last read of the log store, by signature.",
                    )
                }
                if s.pass_keys
                else {}
            ),
            # only while the opener is on, so an alert on its age never fires for one that is off
            **(
                {"open_last_success_timestamp_seconds": opener.last_success(db)}
                if opener.enabled(s)
                else {}
            ),
        },
        db=db,
        schedule=s.schedule,
        tz=s.common.timezone,
        sources=sweep.SOURCES,
    )

    phone.mount(app, db, s)
    pages.errors(app, tpl, version=s.common.version)

    if start_scheduler:
        scheduler.start(s.schedule, s.common.timezone, lambda: sweep.run(db, s), "sweep")
        if scheduler.missed(s.schedule, s.common.timezone, runs.last_started(db)):
            # a fresh volume, or a restart that cost the last scheduled sweep
            threading.Thread(target=sweep.run, args=(db, s, "start"), daemon=True).start()
    return app
