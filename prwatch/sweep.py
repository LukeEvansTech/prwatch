"""One sweep: read GitHub, the loop's records and its lessons, and store what they showed.

The app decides nothing, and the reads here change nothing outside its own database (the one
write to GitHub, a pull request for a pushed branch, is ``opener.py``, after the sweep). A source that could
not be read is recorded as failed and nothing it owns is touched: a pull request is marked
merged or closed only when GitHub itself said so.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Callable

from fieldkit import notify, runs
from fieldkit.db import DB

from . import github, logs, opener, recs
from .config import Settings
from .recs import is_number, remember
from .repos import named_repos, pass_names, repo_ids, resolve

log = logging.getLogger(__name__)
# A sweep counts when it finished and read at least one account's pull requests. An account
# with no open pull request is a good read with a count of 0, so the count is not the test.
DELIVERED = (
    "status IN ('success', 'partial') AND EXISTS (SELECT 1 FROM run_sources s"
    " WHERE s.run_id = runs.id AND s.name LIKE 'github:%' AND s.error IS NULL"
    " AND s.count IS NOT NULL)"
)
RETENTION_DAYS, OVERLAP_DAYS = 28, 2


def _why(e: Exception) -> str:
    """A reason safe to store: fieldkit's request errors carry no URL path or credential."""
    return f"{type(e).__name__}: {e}"[:300]


def read_owner(
    db: DB, s: Settings, owner: str, uncertain: set[str] | None = None
) -> tuple[int, bool]:
    """Store one account's open pull requests; (how many, whether anything was skipped)."""
    token = s.token(owner)
    if not token:
        raise ValueError("no token for this account")
    found = github.open_prs(owner, token)
    stamp, partial = runs.now(), False
    followed: set[str] = set()
    aliases = db.get("renames", {})
    listed = {p["repo"].lower() for p in found}
    for p in found:
        try:
            # Search may lag behind a redirect we have already followed.
            name = p["repo"].lower()
            read = github.pull(p["repo"], p["number"], token)
            direct = read["repo"].lower() == name
            if (direct or name in aliases) and name not in followed:
                if not _confirm(db, name, read):
                    partial = True
                    continue
                followed.add(name)
                if uncertain:
                    uncertain.discard(name)
                if direct:
                    _follow(db, read["repo_id"], p["repo"], token)
            p.update({**read, "repo": p["repo"]})
            if not direct and name in aliases:
                resolve(p, aliases)
            p["checks"], p["failing"] = github.checks(p["repo"], p["head_sha"], token)
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("%s#%s not read in full: %s", p["repo"], p["number"], _why(e))
            if p["repo"].lower() in aliases and "repo_id" not in p:
                # A search hit alone cannot tell a redirect from a different repository.
                partial = True
                continue
            # Checks belong to one commit. Without a fresh read they are unknown, not whatever
            # an earlier commit showed.
            p["checks"], p["failing"], partial = "", "", True
        _store(db, p, stamp)
    open_now = {(p["repo"].lower(), p["number"]) for p in found}
    for row in db.all(
        "SELECT repo, number, repo_id FROM prs WHERE state = 'open' AND repo LIKE ? ESCAPE '\\'",
        owner.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%",
    ):
        if (row["repo"].lower(), row["number"]) in open_now:
            continue
        try:  # gone from the open list: ask GitHub how it ended
            end = github.pull(row["repo"], row["number"], token)
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("%s#%s outcome not read: %s", row["repo"], row["number"], _why(e))
            partial = True
            continue
        repo = row["repo"]
        if row["repo_id"] is not None and row["repo_id"] != end["repo_id"]:
            # An outcome from another repository says nothing about this pull.
            partial = True
            continue
        watched = {o.lower() for o in s.owners}
        # Moved to an account that is not watched: it keeps its old name here, which GitHub
        # still answers for, or no later read would ever find it again.
        if end["repo"].lower() != repo.lower() and end["repo"].split("/")[0].lower() in watched:
            repo = end["repo"]
            if not _confirm(db, repo, end):
                partial = True
                continue
            if uncertain:
                uncertain.discard(repo.lower())
            _renamed(db, row["repo"], repo)
            if (repo.lower(), row["number"]) in open_now:  # read in full above, under its new name
                continue
        if end["state"] == "open":  # the search lags behind; its checks were not read
            db.run(
                "UPDATE prs SET head_sha = ?, checks = '', failing = '' WHERE repo = ? AND number = ?",
                end["head_sha"],
                repo,
                row["number"],
            )
            partial = True
            continue
        db.run(
            "UPDATE prs SET state = ?, closed_at = ?, merged_by = ?, title = ?, last_seen = ?,"
            " repo_id = ?"
            " WHERE repo = ? AND number = ?",
            end["state"],
            end["closed_at"],
            end["merged_by"],
            end["title"],
            stamp,
            end["repo_id"],
            repo,
            row["number"],
        )
    # No open pull at a former name is not evidence that it is still a redirect.
    # Only check aliases that this account owns and that have no pull to read.
    for name in aliases.keys() - listed:
        if not name.startswith(owner.lower() + "/") or name not in db.get("renames", {}):
            continue
        try:
            if not _confirm(db, name, github.repository(name, token)):
                partial = True
                continue
            if uncertain:
                uncertain.discard(name)
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("%s identity not read: %s", name, _why(e))
            partial = True
    return len(found), partial


def _confirm(db: DB, name: str, read: dict) -> bool:
    """Verify a redirect or retire it before importing anything under a reused name."""
    repo, repo_id = read["repo"], read["repo_id"]
    names = db.get("renames", {})
    previous = names.get(name.lower())
    retire = False
    if previous:
        old_id = repo_ids(db).get(previous.lower())
        if name.lower() != repo.lower():
            # Only a redirect to the expected repository confirms the old binding.
            if repo.lower() != previous.lower() or old_id not in (None, repo_id):
                return False
        elif old_id is None:
            return False
        elif old_id == repo_id:
            _renamed(db, previous, repo)  # the original repository moved back
        else:
            retire = True
    with db.tx() as c:
        if retire:
            del names[name.lower()]
            c.execute("INSERT INTO reused_names (name, repo) VALUES (?, ?)", (name, previous))
            c.execute("UPDATE kv SET value = ? WHERE key = 'renames'", (json.dumps(names),))
        c.execute(
            "INSERT INTO repositories (repo, repo_id, reused) VALUES (?1, ?2, "
            "EXISTS (SELECT 1 FROM prs WHERE repo = ?1 AND repo_id != ?2)) "
            "ON CONFLICT(repo) DO UPDATE SET repo_id = excluded.repo_id, "
            "reused = repositories.reused OR excluded.reused OR repositories.repo_id != excluded.repo_id",
            (repo, repo_id),
        )
    return True


def _follow(db: DB, repo_id: int, name: str, token: str) -> None:
    """Bring what is stored for a repository under any earlier name to the name it has now: a
    pull request closed before a rename and reopened after it is one pull request."""
    db.run("UPDATE prs SET repo_id = ? WHERE repo = ? AND repo_id IS NULL", repo_id, name)
    for row in db.all(
        "SELECT repo, MIN(number) number FROM prs WHERE repo_id = ? AND repo != ? GROUP BY repo",
        repo_id,
        name,
    ):
        try:  # another repository may have taken the old name since: only GitHub knows
            leads_here = github.pull(row["repo"], row["number"], token)["repo_id"] == repo_id
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("%s not followed to %s: %s", row["repo"], name, _why(e))
            continue
        if leads_here:
            _renamed(db, row["repo"], name)


def _renamed(db: DB, old: str, new: str) -> None:
    """A repository was renamed or moved: everything stored under the old name follows it."""
    # Remembered, because the log store still holds passes that name the old repository and
    # every read stores them again. Earlier names that led to the old one now lead to the new.
    names = {k: new if v.lower() == old.lower() else v for k, v in db.get("renames", {}).items()}
    names.pop(new.lower(), None)  # a repository can return to its original name
    names[old.lower()] = new
    with db.tx() as c:
        c.execute("INSERT OR REPLACE INTO kv VALUES ('renames', ?)", (json.dumps(names),))
        c.execute("UPDATE reused_names SET repo = ? WHERE repo = ?", (new, old))
        # The survey may not refresh this time. Its cached decisions follow their repository.
        saved = db.get("recommendations", {})
        for item in saved.get("items") or []:
            resolve(item, names)
        if saved:
            c.execute("UPDATE kv SET value = ? WHERE key = 'recommendations'", (json.dumps(saved),))
        c.execute("UPDATE actions SET repo = ? WHERE repo = ?", (new, old))
        c.execute(
            "INSERT INTO put_backs SELECT ?, pr, n, decision_id, time FROM put_backs WHERE repo = ? "
            "ON CONFLICT DO UPDATE SET time = excluded.time "
            "WHERE julianday(excluded.time) > julianday(put_backs.time)",
            (new, old),
        )
        c.execute("DELETE FROM put_backs WHERE repo = ?", (old,))
        c.execute("UPDATE OR IGNORE settled SET repo = ? WHERE repo = ?", (new, old))
        # Where both names hold the same delegation, the newer press is the one kept.
        c.execute(
            "DELETE FROM delegations WHERE repo = ? AND EXISTS (SELECT 1 FROM delegations d"
            " WHERE d.repo = ? AND d.pr = delegations.pr AND d.key = delegations.key"
            " AND d.time >= delegations.time)",
            (old, new),
        )
        c.execute("UPDATE OR REPLACE delegations SET repo = ? WHERE repo = ?", (new, old))
        c.execute(
            "DELETE FROM prs WHERE repo = ? AND number IN (SELECT number FROM prs WHERE repo = ?)",
            (old, new),
        )
        c.execute(
            "UPDATE prs SET repo = ?, url = 'https://github.com/' || ? || '/pull/' || number "
            "WHERE repo = ?",
            (new, new, old),
        )


def _store(db: DB, p: dict, stamp: str) -> None:
    cols = ("title", "author", "url", "draft", "created", "updated")
    more = ("repo_id", "head_ref", "head_sha", "same_repo", "checks", "failing", "mergeable")
    have = [c for c in more if c in p]  # a pull request read only in part keeps what it had
    # The search can still list a pull request that has just ended; its own read knows better.
    # When that read failed, what is stored (open, or a known outcome) stays as it is.
    end = [c for c in ("state", "closed_at", "merged_by") if "head_sha" in p]
    kept = (*cols, *have, *end)
    names = ["repo", "number", *kept, "first_seen", "last_seen"]
    update = ", ".join(f"{c} = excluded.{c}" for c in (*kept, "last_seen"))
    db.run(
        f"INSERT INTO prs ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})"  # nosec B608
        f" ON CONFLICT(repo, number) DO UPDATE SET {update}",
        p["repo"],
        p["number"],
        *[int(p[c]) if isinstance(p[c], bool) else p[c] for c in kept],
        stamp,
        stamp,
    )


def store_pass(
    db: DB, rec: dict, uncertain: set[str] | None = None, deferred: set[str] | None = None
) -> bool:
    """Skip a malformed pass or one whose repository cannot yet be identified."""
    try:
        body = json.loads(rec["pass"])
        if not all(is_number(a["pr"]) for a in body["actions"]):
            return False
        pass_id = str(rec.get("id") or rec["rec"])
        saved = db.one("SELECT generation FROM passes WHERE id = ?", pass_id)
        generation = (
            saved["generation"]
            if saved
            else db.one("SELECT COALESCE(MAX(generation), 0) AS generation FROM reused_names")[
                "generation"
            ]
        )
        renames = pass_names(db, generation)
        actions = [
            (
                pass_id,
                n,
                rec["_time"],
                renames.get(str(a["repo"]).lower(), str(a["repo"])),
                a["pr"],
                str(a["action"]),
                str(a["why"]),
                str(a.get("package") or ""),
                str(a.get("from") or ""),
                str(a.get("to") or ""),
                int(bool(a.get("major"))),
                str(a.get("verdict") or ""),
                str(a.get("deploy") or ""),
            )
            for n, a in enumerate(body["actions"])
        ]
        report = body["report"]
        lists = [report.get(k) or [] for k in ("needs_you", "majors", "handwritten")]
        if not all(isinstance(x, list) and all(isinstance(i, dict) for i in x) for x in lists):
            return False
        for item in lists[0] + lists[1]:  # the buttons under a need or a major
            if item.get("pr") is not None and not is_number(item["pr"]):
                return False
            buttons = item.get("actions") or []
            if not isinstance(buttons, list) or not all(isinstance(b, dict) for b in buttons):
                return False
        if uncertain and not saved:
            # A replay already has its binding. Only a first read needs confirmation.
            pending = uncertain.intersection(
                name
                for group in [body["actions"], *lists]
                for item in group
                for name in named_repos(item)
            )
            if pending:
                if deferred is not None:
                    deferred.update(pending)
                return False
        report = json.dumps(report)
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return False
    # The loop found a survey's decision already in place: action "done", reason "rec-<n> ...".
    # Only a pass seen for the first time settles it, so a decision put back stays back.
    with db.tx() as c:  # one pass is stored whole or not at all
        c.execute("BEGIN IMMEDIATE")
        if not c.execute("SELECT 1 FROM passes WHERE id = ?", (pass_id,)).fetchone():
            found = [(a, re.match(r"rec-(\d{1,3})\b", a[6])) for a in actions if a[5] == "done"]
            # Log pages can arrive newest first. Compare only loop passes.
            # A later manual mark can belong to another version of the section.
            c.executemany(
                "INSERT INTO settled (repo, pr, n, time, pending_time) VALUES (?, ?, ?, ?, ?4) "
                "ON CONFLICT(repo, pr, n) DO UPDATE SET "
                "pending_time = excluded.time "
                "WHERE julianday(excluded.time) > COALESCE(julianday(settled.pending_time), "
                "julianday(settled.verified_loop_time), 0)",
                [(a[3], a[4], int(m[1]), a[2]) for a, m in found if m],
            )
        c.execute(
            "INSERT OR REPLACE INTO passes (id, time, report, generation) VALUES (?, ?, ?, ?)",
            (pass_id, rec["_time"], report, generation),
        )
        c.execute("DELETE FROM actions WHERE pass_id = ?", (pass_id,))
        c.executemany("INSERT INTO actions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", actions)
    return True


def _int(value: object) -> int:
    try:
        return int(str(value))
    except ValueError:
        return 0


def store_loop_runs(db: DB, records: list[dict]) -> int:
    """Start and finish records, merged into one row per run."""
    merged: dict[str, dict] = {}
    for r in records:
        run, event = r.get("run"), r.get("event")
        if not run or event not in ("start", "finish"):
            continue
        row = merged.setdefault(str(run), {})
        row["session"] = r.get("session") or row.get("session", "")
        row["max_age_s"] = _int(r.get("max_age_s")) or row.get("max_age_s", 0)
        if event == "start":
            row["started"], row["every_s"] = r["_time"], _int(r.get("every_s"))
        else:
            row["finished"] = r["_time"]
            row["summary"] = r.get("_msg", "")
            for k in ("outcome", "covered", "blocked", "needs_human"):
                row[k] = r.get(k, "")
            row["duration_s"] = _int(r.get("duration_s"))
    for run, row in merged.items():
        names = list(row)
        db.run(
            f"INSERT INTO loop_runs (run, {', '.join(names)})"  # nosec B608
            f" VALUES (?, {', '.join('?' * len(names))}) ON CONFLICT(run) DO UPDATE SET "
            + ", ".join(f"{n} = excluded.{n}" for n in names),
            run,
            *row.values(),
        )
    return len(merged)


def read_logs(db: DB, s: Settings, uncertain: set[str] | None = None) -> tuple[int, bool]:
    if not s.logs_url:
        raise ValueError("no log store configured")
    # Back to the last good read, with overlap; the first read, or one after a long gap, takes
    # everything the store still holds.
    since = (time.time() - float(db.get("logs_read_at", 0))) / 86400
    window = f"{min(RETENTION_DAYS, int(since) + OVERLAP_DAYS)}d"
    began = time.time()
    published = logs.passes(s.logs_url, s.loop, window)
    records = logs.loop_runs(s.logs_url, s.loop, window)
    deferred: set[str] = set()
    stored = [store_pass(db, r, uncertain, deferred) for r in published]
    count = sum(stored) + store_loop_runs(db, records)
    # Retry unconfirmed names on watched accounts. An account removed from settings
    # cannot be checked and must not pin the log window indefinitely.
    watched = {o.lower() for o in s.owners}
    if not any(name.split("/")[0] in watched for name in deferred):
        db.put("logs_read_at", began)
    return count, not all(stored)


def read_lessons(db: DB, s: Settings) -> tuple[int, bool]:
    owner = s.lessons_repo.split("/", 1)[0]
    text = github.text_file(s.lessons_repo, s.lessons_path, s.token(owner))
    db.put("lessons", {"text": text, "read": runs.now()})
    return 1, False


def read_recommendations(
    db: DB, s: Settings, uncertain: set[str] | None = None
) -> tuple[int, bool]:
    """Every account or none: one that failed would read as "nothing left to decide"."""
    items: list[dict] = []
    for owner in s.owners:
        if not s.token(owner):
            raise ValueError(f"no token for {owner}")
        items += github.marked(owner, s.recommend, s.token(owner))
    renames = db.get("renames", {})
    if uncertain and any(named_repos(i) & uncertain for i in items):
        raise ValueError("repository identity not confirmed")
    items = [dict(i) for i in items]
    for i in items:
        resolve(i, renames)
        if i["kind"] == "pr":
            i["sources"] = recs.sources(i.get("body") or "", i["repo"])
        elif i["kind"] == "issue" and i["state"] == "open":
            i["decisions"] = recs.decisions(i["body"], i["repo"])
    with db.tx() as c:
        c.execute(
            "INSERT OR REPLACE INTO kv (key, value) VALUES ('recommendations', ?)",
            (json.dumps({"items": items, "read": runs.now()}),),
        )
        remember(c, items)
    return len(items), False


def run(db: DB, s: Settings, trigger: str = "schedule") -> int:
    """Run one sweep; returns its run id, or 0 when another sweep is still going."""
    with runs.only(db) as mine:  # sweeps never overlap, across processes too
        if not mine:
            return 0
        run_id = _run(db, s, trigger)
        opener.run(db, s)  # after the run is closed: nothing it does is part of the outcome
        return run_id


def start(db: DB, s: Settings, trigger: str = "manual") -> bool | str:
    """A sweep in the background, for Run now: True once it holds the lock, False when another
    sweep does. The lock decides, so two presses start one sweep."""
    return runs.begin(db, lambda t: run(db, s, t) > 0, trigger)


def _failed_before(db: DB, run_id: int) -> bool:
    """Whether the run before this one read nothing either. One a restart cut off says nothing
    either way, and one with an error of its own crashed, which has been told."""
    row = db.one(
        "SELECT status, error FROM runs WHERE id < ? AND status != 'interrupted'"
        " ORDER BY id DESC LIMIT 1",
        run_id,
    )
    return row is not None and row["status"] == "failed" and row["error"] is None


def _run(db: DB, s: Settings, trigger: str) -> int:
    run_id, read = 0, False
    uncertain = set(db.get("renames", {}))
    jobs: list[tuple[str, Callable[[], tuple[int, bool]]]] = [
        (f"github:{o}", lambda o=o: read_owner(db, s, o, uncertain)) for o in s.owners  # type: ignore[misc]
    ]
    jobs.append(("loop records", lambda: read_logs(db, s, uncertain)))
    if s.lessons_repo:
        jobs.append(("lessons", lambda: read_lessons(db, s)))
    if s.recommend:
        jobs.append(("recommendations", lambda: read_recommendations(db, s, uncertain)))
    try:
        run_id = runs.start(db, trigger)
        for name, job in jobs:
            began = time.monotonic()
            try:
                count, partial = job()
            except Exception as e:  # pylint: disable=broad-exception-caught
                # A failed read is not an empty one: record it and leave its data alone.
                log.warning("%s not read: %s", name, _why(e))
                runs.source(db, run_id, name, error=_why(e), seconds=time.monotonic() - began)
                continue
            runs.source(db, run_id, name, count, None, time.monotonic() - began, partial)
            read = True
        # Given common, finish tells of a failed run. One that the next run puts right is silent.
        tell = read or _failed_before(db, run_id)
        runs.finish(db, run_id, common=s.common if tell else None)
    except Exception as e:
        notify.crashed(db, s.common, e)
        if run_id:
            runs.finish(db, run_id, status="failed", error=_why(e))
        raise
    return run_id
