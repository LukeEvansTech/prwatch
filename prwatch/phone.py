"""The phone's JSON under /api/v1: what the pages show, from the same reads and words
(``views``), and its writes, Delegate and Done, through the same checks as the pages'."""

from __future__ import annotations

import json

from fastapi import FastAPI, HTTPException, Request
from fieldkit import api, pages, scheduler
from fieldkit.db import DB
from fieldkit.find import matches

from . import sweep
from .config import Settings
from .lessons import biting, lesson_blocks, lesson_content, lessons_matching
from .lines import action_lines, pull_lines, whose
from .recs import (
    BLOCKS,
    DECISIONS_TITLE,
    DONE_BODY,
    MARKED,
    PROCESSED_TITLE,
    STATE_TONES,
    WAITING_TITLE,
    WHAT,
    delegated_text,
    done_json,
    is_number,
    label_word,
    outcome,
    raised,
    rec_target,
    recommendations,
    said,
    source_words,
    whole_issue,
)
from .repos import repo_label
from .views import (
    ACTED,
    ACTION_TONES,
    BODY,
    CHECK_TONES,
    CHECK_WORDS,
    CHECKS,
    DELEGATED,
    ITEMS,
    NO_NEWSLETTER,
    WHO,
    acted,
    acted_matching,
    action_word,
    button,
    button_json,
    github_url,
    hand_over,
    handed,
    latest_report,
    need_target,
    newsletter_days,
    parse_time,
    pr_target,
    pull_page,
    read_report,
    replies_for,
)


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


def report_json(
    report: dict, db: DB, configured: bool = False, delegated: dict | None = None
) -> dict:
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
            need["delegate"] = button_json(button(need_target(db, n, configured), delegated))
        needs.append(need)
    return {
        "headline": report.get("headline") or "",
        "needs_you": needs,
        "majors": [
            {
                "repo": repo_label(m.get("repo")),
                "pr": m.get("pr") if is_number(m.get("pr")) else None,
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


def _repo_id(body: dict, message: str) -> int | None:
    if "repo_id" not in body:
        return None
    value = body["repo_id"]
    if not isinstance(value, int) or isinstance(value, bool) or not 0 < value < 2**63:
        raise api.Problem(400, message)
    return value


def mount(app: FastAPI, db: DB, s: Settings) -> None:
    api.mount(
        app,
        name="prwatch",
        version=s.common.version,
        db=db,
        next_run=lambda: scheduler.next_time(s.schedule, s.common.timezone),
        delivered=sweep.DELIVERED,
        items=ITEMS,
        common=s.common,  # a crash the phone app reports is told
        sources=sweep.SOURCES,
    )

    @app.get("/api/v1/needs")
    def needs_json() -> dict:
        report, at = latest_report(db, bool(s.recommend))
        return {
            "published": bool(report),
            "as_of": api.iso(parse_time(at)),
            **report_json(report, db, bool(s.recommend), app.state.delegated()),
        }

    @app.get("/api/v1/pulls")
    def pulls_json(
        request: Request, q: str = "", owner: str = "", who: str = "", checks: str = ""
    ) -> dict:
        n = api.page_number(request)
        rows, total = pull_page(db, n, q, owner, who, checks)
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
                    "lines": pull_lines(r),
                    "delegate": button_json(button(pr_target(r), when)),
                }
                for r in rows
            ],
            n,
            total,
        ) | {
            "filters": {
                "owners": s.owners,
                "who": [{"value": k, "label": label} for k, label in WHO],
                "checks": [{"value": k, "label": label} for k, label in CHECKS],
            },
        }

    @app.get("/api/v1/history")
    def history_json(request: Request, q: str = "", repo: str = "", pr: int | None = None) -> dict:
        n = api.page_number(request)
        where, args = acted_matching(q)
        if bool(repo) != (pr is not None):
            raise api.Problem(400, "Give both a repository and a pull request number.")
        if pr is not None:
            if not 0 < pr < 2**63:
                raise api.Problem(400, "Give a valid pull request number.")
            # A retained PR row may use a repository's name before the sweep moved its actions.
            repo = db.get("renames", {}).get(repo.lower(), repo)
            where.extend(["a.repo = ?", "a.pr = ?"])
            args.extend([repo, pr])
        total = db.one(f"SELECT COUNT(*) n {ACTED}{' AND '.join(where)}", *args)["n"]  # nosec B608
        rows = acted(db, where, args, api.PER_PAGE, (n - 1) * api.PER_PAGE)
        return api.paged(
            [
                {
                    "time": api.iso(parse_time(a["time"])),
                    "repo": repo_label(a["repo"]),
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
                    "lines": action_lines(a),
                }
                for a in rows
            ],
            n,
            total,
        )

    @app.get("/api/v1/newsletters")
    def newsletters_json(request: Request, q: str = "") -> dict:
        n = api.page_number(request)
        days = [
            d
            for d in newsletter_days(db)
            if matches(q, pages.day(d["day"], as_written=True), d["report"].get("headline"))
        ]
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
        row = db.one(
            "SELECT id, time, report, generation, unwatched FROM passes WHERE id = ?", pass_id
        )
        if not row:
            raise api.Problem(404, NO_NEWSLETTER)
        report = read_report(db, row)
        return {
            "id": row["id"],
            "day": str(report.get("date") or row["time"][:10]),
            "time": api.iso(parse_time(row["time"])),
            **report_json(report, db),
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
        replies = replies_for(db)
        decided = []
        for i in recs["waiting"]:
            for d in i["decisions"] or [whole_issue(i)]:
                if d["done"]:
                    continue
                b = button(rec_target(i, d), when, replies)
                decided.append(
                    {
                        "id": f"{i['repo']}/{i['number']}/{d['route']}",
                        "title": d["title"],
                        "what": said(d, WHAT),
                        "blocks": said(d, BLOCKS),
                        "paragraphs": [f"{label_word(k)} {t}" if k else t for k, t in d["paras"]],
                        "sources": [source_words(x) for x in d["sources"]],
                        "issue_url": github_url(i["url"]) or None,
                        "raised_text": raised(i),
                        "delegated_text": b["delegated_text"] if b else None,
                        "delegate": button_json(b),
                        "done": done_json(i, d),
                        **({"review": d["review"]} if "review" in d else {}),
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

    @app.post("/api/v1/delegate")
    async def delegate_json(request: Request) -> dict:
        """The page's Delegate button, for an item the pages list now. An app that knows them
        also sends the revision and the entry_id it showed; each is checked only when sent."""
        try:
            body = json.loads(await request.body())
        except ValueError as exc:
            raise api.Problem(400, BODY) from exc
        if (
            not isinstance(body, dict)
            or set(body) - {"revision", "entry_id", "repo_id"} != {"repo", "pr", "key"}
            or not all(isinstance(v, str) for k, v in body.items() if k not in ("pr", "repo_id"))
            or type(body["pr"]) is not int  # pylint: disable=unidiomatic-typecheck  # not a bool
        ):
            raise api.Problem(400, BODY)
        revision, entry = body.get("revision"), body.get("entry_id")
        repo, number, key = handed(body["repo"], str(body["pr"]), body["key"], revision, entry)
        when = hand_over(
            db,
            s,
            repo,
            number,
            key,
            phone=True,
            revision=revision,
            entry=entry,
            repo_id=_repo_id(body, BODY),
        )
        return {"delegated_text": delegated_text(when), "message": DELEGATED}

    @app.post("/api/v1/recommendations/done")
    async def done_from_phone(request: Request) -> dict:
        """The page's Done button, for a decision the pages list now."""
        try:
            body = json.loads(await request.body())
        except ValueError as exc:
            raise api.Problem(400, DONE_BODY) from exc
        if not isinstance(body, dict) or set(body) - {"repo_id"} != {
            "repo",
            "pr",
            "n",
            "decision_id",
        }:
            raise api.Problem(400, DONE_BODY)
        if (
            not isinstance(body["decision_id"], str)
            or not isinstance(body["repo"], str)
            or type(body["pr"]) is not int  # pylint: disable=unidiomatic-typecheck  # not a bool
            or type(body["n"]) is not int  # pylint: disable=unidiomatic-typecheck
        ):
            raise api.Problem(400, DONE_BODY)
        try:
            app.state.settle(
                body["repo"],
                body["pr"],
                body["n"],
                body["decision_id"],
                repo_id=_repo_id(body, DONE_BODY),
            )
        except HTTPException as exc:
            raise api.Problem(exc.status_code, exc.detail) from exc
        return {"message": MARKED}

    @app.get("/api/v1/lessons")
    def lessons_json(q: str = "") -> dict:
        got = db.get("lessons", {})
        text = lessons_matching(q, got.get("text", ""))
        return {
            "configured": bool(s.lessons_repo),
            "read_at": api.iso(parse_time(got.get("read", ""))),
            "blocks": [{"kind": k, "text": x} for k, x in lesson_blocks(text)],
            "content": lesson_content(text),
            "packages": [
                {"package": b["package"], "bumps": b["bumps"], "trouble": b["trouble"]}
                for b in biting(db, q)
            ],
        }
