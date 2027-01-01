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
import sqlite3
import time
from collections import Counter
from typing import Any, Callable

from fieldkit import health, notify, runs
from fieldkit.db import DB

from . import github, logs, opener, recs, signed
from .config import Settings
from .ownership import Ownership
from .recs import is_number, remember
from .repos import DELEGATION_DAYS, MIXED, UNAVAILABLE, named_repos, pass_names, resolve

log = logging.getLogger(__name__)
# Whether each thing a sweep reads still works: the alert, the Runs pages, the phone, the metrics.
SOURCES = health.Watch(items=("record", "records"))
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
    db: DB, s: Settings, owner: str, ownership: Ownership | None = None
) -> tuple[int, bool]:
    """Store one account's open pull requests; (how many, whether anything was skipped)."""
    token = s.token(owner)
    if not token:
        raise ValueError("no token for this account")
    found = github.open_prs(owner, token)
    stamp, partial = runs.now(), False
    ownership = ownership or Ownership(db, s)
    watched = {o.lower() for o in s.owners}
    listed = {p["repo"].lower() for p in found}
    for p in found:
        try:
            # Search may lag behind a redirect we have already followed.
            name = p["repo"].lower()
            read = github.pull(p["repo"], p["number"], token)
            if not ownership.check(name, read):
                ownership.unread(name, p["number"])
                partial = True
                continue
            p.update({**read, "repo": p["repo"]})
            resolve(p, ownership.aliases)
            p["checks"], p["failing"] = github.checks(
                p["repo"], p["head_sha"], s.token(p["repo"].split("/")[0])
            )
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("%s#%s not read in full: %s", p["repo"], p["number"], _why(e))
            if "repo_id" not in p and (
                name in ownership.aliases or name in ownership.known or name in ownership.mixed
            ):
                # The repository endpoint may still identify the owner for other reads.
                # A search hit alone cannot tell a redirect from a different repository.
                # Do not copy its title over a known pull or keep yesterday's green checks.
                ownership.unread(name, p["number"])
                partial = True
                continue
            # Checks belong to one commit. Without a fresh read they are unknown, not whatever
            # an earlier commit showed.
            p["checks"], p["failing"], partial = "", "", True
        _store(db, p, stamp)
        if "repo_id" in p:
            ownership.fresh_pulls.add((p["repo_id"], p["number"]))
    # Verify missing open pulls before asking for their outcomes. Their old
    # number may already identify a different pull at the previous name.
    active = {
        r["repo"].lower()
        for r in db.all(
            "SELECT repo FROM prs WHERE state = 'open' UNION SELECT repo FROM unresolved_names "
            "UNION SELECT repo FROM delegations WHERE julianday(time) > julianday('now') - ?",
            DELEGATION_DAYS,
        )
    }
    missing = {n for n in active - listed if n.startswith(owner.lower() + "/")}
    if ownership.pending(missing):
        partial = True
    open_now = {(p["repo"].lower(), p["number"]) for p in found}
    uncertain = ownership.uncertain
    for row in db.all(
        "SELECT repo, number, repo_id FROM prs WHERE state = 'open' AND repo LIKE ? ESCAPE '\\'",
        owner.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%",
    ):
        name = row["repo"].lower()
        if (name, row["number"]) in open_now:
            continue
        if name in uncertain and name not in ownership.uncertain:
            continue  # a previous outcome already separated these rows
        try:  # gone from the open list: ask GitHub how it ended
            end = github.pull(row["repo"], row["number"], token)
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("%s#%s outcome not read: %s", row["repo"], row["number"], _why(e))
            partial = True
            continue
        repo = row["repo"]
        binding = ownership.aliases.get(repo.lower(), repo).lower()
        identity = row["repo_id"] or ownership.known.get(binding)
        if name in uncertain or (identity is not None and identity != end["repo_id"]):
            # The read can identify the repository even after metadata failed.
            # A mixed history may move every row, invalidating this snapshot.
            ownership.unread(repo.lower(), row["number"])
            ownership.check(repo, end)
            partial = True
            continue
        # Moved to an account that is not watched: it keeps its old name here, which GitHub
        # still answers for, or no later read would ever find it again.
        if end["repo"].lower() != repo.lower() and end["repo"].split("/")[0].lower() in watched:
            repo = end["repo"]
            if not ownership.check(row["repo"].lower(), end):
                ownership.unread(row["repo"].lower(), row["number"])
                partial = True
                continue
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
    return len(found), partial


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


def _savable(value: Any) -> Any:
    """A record with half of a UTF-16 pair in its text written as "?". JSON can carry one as an
    escape; SQLite cannot store it and no page can send it."""
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode()
    if isinstance(value, dict):
        return {_savable(k): _savable(v) for k, v in value.items()}
    return [_savable(v) for v in value] if isinstance(value, list) else value


def store_pass(
    db: DB,
    rec: dict,
    ownership: Ownership | None = None,
    deferred: set[str] | None = None,
    signed_at: str = "",
) -> bool:
    """Skip a malformed pass or one whose repository cannot yet be identified. A pass is dated
    by ``signed_at``, the time in a signature that was checked, else by the log store's time."""
    try:
        at = signed_at or rec["_time"]
        body = _savable(json.loads(rec["pass"]))
        if not all(
            is_number(a["pr"]) and not str(a["repo"]).lower().startswith(UNAVAILABLE)
            for a in body["actions"]
        ):
            return False
        pass_id = str(_savable(rec.get("id") or rec["rec"]))
        saved = db.one("SELECT generation, unwatched, signed_at FROM passes WHERE id = ?", pass_id)
        # A pass sent twice is two records with one id, read in any order: the one signed last
        # stays, and a signed one is not replaced by one that was not checked.
        if saved and saved["signed_at"] > signed_at:
            return True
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
        removed: set[str] = set()
        if ownership and not saved:
            # A first read needs confirmation even if only a nested button names a repo.
            links = [link for i in lists[0] + lists[1] for link in i.get("actions") or []]
            pending = ownership.pending(
                {
                    name
                    for group in [body["actions"], *lists, links]
                    for item in group
                    for name in named_repos(item)
                },
                removed,
            )
            if pending:
                if deferred is not None:
                    deferred.update(pending)
                return False
        generation = (
            saved["generation"]
            if saved
            else db.one("SELECT COALESCE(MAX(generation), 0) AS generation FROM reused_names")[
                "generation"
            ]
        )
        unwatched = saved["unwatched"] if saved else json.dumps(sorted(removed))
        renames = pass_names(db, generation, unwatched)
        # A mixed legacy name has no single destination. Each previously
        # identified action follows its own pull across later renames.
        bindings = {}
        if saved and any(name.startswith(MIXED) for name in renames.values()):
            bindings = {
                (r["idx"], r["pr"]): r["repo"]
                for r in db.all("SELECT idx, pr, repo FROM actions WHERE pass_id = ?", pass_id)
            }

        def address(index: int, action: dict) -> str:
            repo = str(action["repo"])
            target = renames.get(repo.lower(), repo)
            if target.startswith(MIXED):
                return bindings.get((index, action["pr"]), target)
            return target

        actions = [
            (
                pass_id,
                n,
                at,
                address(n, a),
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
        report = json.dumps(report)
    except (AttributeError, KeyError, OverflowError, RecursionError, TypeError, ValueError):
        return False
    # The loop found a survey's decision already in place: action "done", reason "rec-<n> ...".
    # A replay can correct a derived time but must never recreate a withdrawn mark.
    with db.tx() as c:  # one pass is stored whole or not at all
        c.execute("BEGIN IMMEDIATE")
        previous = c.execute(
            "SELECT time, signed_at FROM passes WHERE id = ?", (pass_id,)
        ).fetchone()
        if previous and previous["signed_at"] > signed_at:
            return True
        if not previous:
            c.executemany(
                "INSERT OR IGNORE INTO unresolved_names VALUES (?)",
                [(n,) for n in removed if ownership and n not in ownership.missing],
            )
            blocked = {UNAVAILABLE + n for n in removed}
            found = [
                (a, re.match(r"rec-(\d{1,3})\b", a[6]))
                for a in actions
                if a[5] == "done" and a[3] not in blocked
            ]
            # Log pages can arrive newest first. Compare only loop passes.
            # A later manual mark can belong to another version of the section.
            c.executemany(
                "INSERT INTO settled (repo, pr, n, time, pending_time, pending_pass) "
                "VALUES (?, ?, ?, ?, ?4, ?) "
                "ON CONFLICT(repo, pr, n) DO UPDATE SET "
                "pending_time = excluded.time, pending_pass = excluded.pending_pass "
                "WHERE julianday(excluded.time) > COALESCE(julianday(settled.pending_time), "
                "julianday(settled.verified_loop_time), 0)",
                [(a[3], a[4], int(m[1]), a[2], pass_id) for a, m in found if m],
            )
        corrected = previous and signed_at and previous["time"] != at
        c.execute(
            "INSERT OR REPLACE INTO passes (id, time, report, generation, unwatched, signed_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (pass_id, at, report, generation, unwatched, signed_at),
        )
        c.execute("DELETE FROM actions WHERE pass_id = ?", (pass_id,))
        c.executemany("INSERT INTO actions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", actions)
        if corrected:
            _correct_completions(c, pass_id)
    return True


def _correct_completions(c: sqlite3.Connection, pass_id: str) -> None:
    """Correct only the rows derived from this pass. Manual marks have no source.

    The verified revision belongs to a section. A later edit elsewhere in the
    issue must not move the threshold for a decision already matched to it.
    """
    rows = c.execute(
        "SELECT * FROM settled WHERE pending_pass = ?1 OR verified_pass = ?1 "
        "OR watermark_pass = ?1",
        (pass_id,),
    ).fetchall()
    for row in rows:
        key = (row["repo"], row["pr"], row["n"])
        # An independent completion between the original and corrected times
        # may now win. The actions already have their resolved repository names.
        actions = c.execute(
            "SELECT pass_id, time, why FROM actions WHERE repo = ? AND pr = ? "
            "AND action = 'done' ORDER BY julianday(time) DESC, pass_id",
            key[:2],
        )
        matches = []
        for action in actions:
            match = re.match(r"rec-(\d{1,3})\b", action["why"])
            if match and int(match[1]) == key[2]:
                matches.append((action["pass_id"], action["time"]))
        corrected = dict(matches).get(pass_id)
        if row["watermark_pass"] == pass_id:
            c.execute(
                "UPDATE settled SET verified_loop_time = ? WHERE repo = ? AND pr = ? AND n = ?",
                (corrected, *key),
            )
        if row["verified_pass"] == pass_id:
            # Prefer the same evidence while it still supports the decision.
            # Leave any later pass available for a replacement section.
            winner = next(
                (
                    (source, stamp)
                    for source, stamp in sorted(matches, key=lambda pair: pair[0] != pass_id)
                    if c.execute(
                        "SELECT julianday(?1) > julianday(?2) AND NOT EXISTS "
                        "(SELECT 1 FROM put_backs WHERE repo = ?3 AND pr = ?4 AND n = ?5 "
                        "AND decision_id = ?6 AND julianday(time) >= julianday(?1))",
                        (stamp, row["verified_revision"], *key, row["decision_id"]),
                    ).fetchone()[0]
                ),
                None,
            )
            if winner:
                c.execute(
                    "UPDATE settled SET time = ?2, verified_pass = ?1, "
                    "watermark_pass = CASE WHEN julianday(?2) >= "
                    "COALESCE(julianday(verified_loop_time), 0) THEN ?1 ELSE watermark_pass END, "
                    "verified_loop_time = CASE WHEN julianday(?2) >= "
                    "COALESCE(julianday(verified_loop_time), 0) THEN ?2 ELSE verified_loop_time END "
                    "WHERE repo = ?3 AND pr = ?4 AND n = ?5",
                    (*winner, *key),
                )
            else:
                c.execute(
                    "UPDATE settled SET decision_id = NULL, verified_pass = NULL, "
                    "verified_revision = NULL WHERE repo = ? AND pr = ? AND n = ?",
                    key,
                )
        c.execute(
            "UPDATE settled SET pending_time = NULL, pending_pass = NULL "
            "WHERE repo = ? AND pr = ? AND n = ? AND pending_pass = ?",
            (*key, pass_id),
        )
        if matches:
            c.execute(
                "UPDATE settled SET pending_time = ?2, pending_pass = ?1, "
                "time = CASE WHEN decision_id IS NULL THEN ?2 ELSE time END "
                "WHERE repo = ?3 AND pr = ?4 AND n = ?5 AND "
                "(julianday(?2) > COALESCE(julianday(verified_loop_time), 0) "
                "OR (decision_id IS NULL AND pending_time IS NULL))",
                (*matches[0], *key),
            )
        c.execute(
            "DELETE FROM settled WHERE repo = ? AND pr = ? AND n = ? "
            "AND decision_id IS NULL AND pending_time IS NULL",
            key,
        )


def _int(value: object) -> int:
    """The number, or 0 for what is not one or is longer than the database holds."""
    try:
        n = int(str(value))
    except ValueError:
        return 0
    return n if -(2**63) <= n < 2**63 else 0


def store_loop_runs(db: DB, records: list[dict]) -> int:
    """Start and finish records, merged into one row per run."""
    merged: dict[str, dict] = {}
    for r in map(_savable, records):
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


def read_logs(db: DB, s: Settings, ownership: Ownership | None = None) -> tuple[int, bool]:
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
    stored = []
    found, refused = Counter(signed=0, unsigned=0, refused=0), Counter[str]()
    for r in published:
        try:
            signed_at = signed.check(r, s.pass_keys, s.refuse_unsigned, time.time())
        except signed.Refused as e:
            refused[str(e)] += 1
            stored.append(False)
            continue
        found["signed" if signed_at else "unsigned"] += 1
        stored.append(store_pass(db, r, ownership, deferred, signed_at))
    found["refused"] = sum(refused.values())
    db.put("pass_records", dict(found))
    if refused:
        log.warning("pass records refused: %s", dict(refused))
    count = sum(stored) + store_loop_runs(db, records)
    # Only watched names whose identity could be confirmed on retry are deferred.
    if not deferred:
        db.put("logs_read_at", began)
    return count, not all(stored)


def read_lessons(db: DB, s: Settings) -> tuple[int, bool]:
    owner = s.lessons_repo.split("/", 1)[0]
    text = github.text_file(s.lessons_repo, s.lessons_path, s.token(owner))
    db.put("lessons", {"text": text, "read": runs.now()})
    return 1, False


def read_recommendations(
    db: DB, s: Settings, ownership: Ownership | None = None
) -> tuple[int, bool]:
    """Every account or none: one that failed would read as "nothing left to decide"."""
    items: list[dict] = []
    for owner in s.owners:
        if not s.token(owner):
            raise ValueError(f"no token for {owner}")
        items += github.marked(owner, s.recommend, s.token(owner))
    # Issue search omits the repository ID. Verify each open decision's owner
    # once. Historical items use the aliases we already have without polling.
    ownership = ownership or Ownership(db, s)
    issues: set[str] = set()
    pulls: set[str] = set()
    verified = []
    for item in items:
        if item["state"] == "open":
            names = named_repos(item)
            if item["kind"] == "issue":
                # Reading an issue can follow a transfer outside the survey's
                # accounts. A stale alias must not turn it into a local decision.
                if any(name.split("/")[0] not in ownership.tokens for name in names):
                    continue
                issues.update(names)
            else:
                pulls.update(names)
        verified.append(dict(item))
    if ownership.pending(issues, decisions=True) or ownership.pending(pulls - issues):
        raise ValueError("repository identity not confirmed")
    renames = db.get("renames", {})
    partial = len(verified) != len(items)
    items = []
    for i in verified:
        resolve(i, renames)
        if i["repo"].startswith(UNAVAILABLE):
            continue
        items.append(i)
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
    return len(items), partial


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
    try:
        run_id = runs.start(db, trigger)
        ownership = Ownership(db, s)
        jobs: list[tuple[str, Callable[[], tuple[int, bool]]]] = [
            (f"github:{o}", lambda o=o: read_owner(db, s, o, ownership)) for o in s.owners  # type: ignore[misc]
        ]
        jobs.append(("loop records", lambda: read_logs(db, s, ownership)))
        if s.lessons_repo:
            jobs.append(("lessons", lambda: read_lessons(db, s)))
        if s.recommend:
            jobs.append(("recommendations", lambda: read_recommendations(db, s, ownership)))
        for name, job in jobs:
            began = time.monotonic()
            try:
                count, partial = job()
            except Exception as e:  # pylint: disable=broad-exception-caught
                # A failed read is not an empty one: record it and leave its data alone.
                log.warning("%s not read: %s", name, _why(e))
                health.fault(db, run_id, name, e)
                runs.source(db, run_id, name, error=_why(e), seconds=time.monotonic() - began)
                continue
            runs.source(db, run_id, name, count, None, time.monotonic() - began, partial)
            read = True
        # Given common, finish tells of a failed run. One that the next run puts right is silent.
        tell = read or _failed_before(db, run_id)
        runs.finish(db, run_id, common=s.common if tell else None, sources=SOURCES)
    except Exception as e:
        notify.crashed(db, s.common, e)
        if run_id:
            runs.finish(db, run_id, status="failed", error=_why(e))
        raise
    return run_id
