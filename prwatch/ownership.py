"""Confirm current ownership before applying a new read to a repository's history."""

from __future__ import annotations

import json
import logging
import sqlite3

from fieldkit.db import DB

from . import github
from .config import Settings
from .recs import put_back
from .repos import repo_ids, resolve

log = logging.getLogger(__name__)


class Ownership:
    """One sweep's verified identities, shared by the pull, log and survey readers."""

    def __init__(self, db: DB, s: Settings):
        self.db = db
        self.tokens = {o.lower(): s.token(o) for o in s.owners}
        self.aliases = db.get("renames", {})
        self.known = {k: v for k, v in repo_ids(db).items() if k not in self.aliases}
        self.checked: set[str] = set()
        self.failed: set[str] = set()

    def pending(self, names: set[str]) -> set[str]:
        """Check known names on demand. Closed, inactive histories need no polling."""
        return {
            name
            for name in names
            if (name in self.known or name in self.aliases or name in self.failed)
            and not self.check(name)
        }

    def _token(self, name: str) -> str:
        token = self.tokens.get(name.lower().split("/")[0])
        if not token:
            raise ValueError("no token for this account")
        return token

    def check(self, name: str, read: dict | None = None) -> bool:
        """A failed lookup leaves first reads pending. Replays have their own binding."""
        name = name.lower()
        if name in self.checked:
            return (
                read is None
                or self.known.get(self.aliases.get(name, name).lower()) == read["repo_id"]
            )
        if read is None and name in self.failed:
            return False
        self.failed.add(name)  # also breaks cycles in an incomplete alias history
        try:
            if read is None:
                read = github.repository(name, self._token(name))
            self._confirm(name, read["repo"], read["repo_id"])
        except Exception as e:
            log.warning("%s identity not confirmed: %s", name, type(e).__name__)
            return False
        self.checked.add(name)
        self.failed.discard(name)
        return True

    def _confirm(self, name: str, repo: str, repo_id: int) -> None:
        """Follow an observed redirect, or retire an alias whose name has been reused."""
        target = repo.lower()
        self._token(repo)
        # An upgraded database may have no reliable pull ID at the old destination.
        # A redirect back to the original spelling is itself evidence of a return.
        for spelling in (name, target):
            former = self.aliases.get(spelling, "").lower()
            if former and former not in (name, target) and former not in self.known:
                if not self.check(former):
                    raise ValueError("unconfirmed former owner")

        previous = self.aliases.get(name, name).lower()
        if name != target and self.known.get(previous) not in (None, repo_id):
            raise ValueError("redirect changed identity")

        displaced = self.known.get(target)
        former = self.aliases.get(target)
        moves = []
        if displaced is not None and displaced != repo_id:
            # Both a move and reuse may have happened since the last sweep. Do not
            # publish delegations or accept presses until the old work has a safe home.
            self.db.run("INSERT OR IGNORE INTO unresolved_names VALUES (?)", target)
            location = github.repository(displaced, self._token(target))
            former = location["repo"]
            self._token(former)
            destination = self.aliases.get(former.lower(), former).lower()
            if (
                location["repo_id"] != displaced
                or former.lower() == target
                or self.known.get(destination) not in (None, displaced)
            ):
                raise ValueError("unconfirmed former owner")
            moves.append((target, former, displaced))

        # A direct read at a new name can arrive before we read the old spelling.
        prior = {k for k, v in self.known.items() if v == repo_id and k != target}
        if name != target and name not in self.aliases:
            prior.add(name)
        if former and former.lower() in prior:
            former = None  # the original repository moved back
        moves.extend((old, repo, repo_id) for old in prior)

        # Commit the history, replay boundary and new identity together. Only update
        # the sweep's cache after the transaction succeeds.
        aliases = self.aliases.copy()
        with self.db.tx() as c:
            for old, new, identity in moves:
                _move(c, aliases, old, new, identity)
            if former:
                aliases.pop(target, None)
                c.execute("INSERT INTO reused_names (name, repo) VALUES (?, ?)", (target, former))
            if aliases != self.aliases:
                c.execute("INSERT OR REPLACE INTO kv VALUES ('renames', ?)", (json.dumps(aliases),))
            _remember(c, repo, repo_id)
            c.execute("DELETE FROM unresolved_names WHERE repo IN (?, ?)", (name, target))
            c.execute(
                "UPDATE prs SET repo_id = ? WHERE repo = ? AND repo_id IS NULL", (repo_id, repo)
            )
        for old, new, identity in moves:
            self.known.pop(old.lower(), None)
            self.known[new.lower()] = identity
        self.known[target] = repo_id
        self.aliases = aliases


def _remember(c: sqlite3.Connection, repo: str, repo_id: int) -> None:
    c.execute(
        "INSERT INTO repositories (repo, repo_id, reused) VALUES (?1, ?2, "
        "EXISTS (SELECT 1 FROM prs WHERE repo = ?1 AND repo_id != ?2)) "
        "ON CONFLICT(repo) DO UPDATE SET repo_id = excluded.repo_id, "
        "reused = repositories.reused OR excluded.reused OR repositories.repo_id != excluded.repo_id",
        (repo, repo_id),
    )


def _move(c: sqlite3.Connection, names: dict, old: str, new: str, repo_id: int) -> None:
    """Everything recorded under the old spelling follows the repository."""
    for key, value in names.items():
        if value.lower() == old.lower():
            names[key] = new
    names.pop(new.lower(), None)
    names[old.lower()] = new
    _remember(c, new, repo_id)
    c.execute("UPDATE reused_names SET repo = ? WHERE repo = ?", (new, old))
    # The survey may not refresh this time. Its cached decisions follow their repository.
    cached = c.execute("SELECT value FROM kv WHERE key = 'recommendations'").fetchone()
    saved = json.loads(cached[0]) if cached else {}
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
    # Keep the newest identified mark and any newer unverified loop completion.
    # Neither may be left behind for the next owner of the name.
    c.execute(
        "INSERT INTO settled (repo, pr, n, time, decision_id, pending_time, verified_loop_time) "
        "SELECT ?, pr, n, time, decision_id, pending_time, verified_loop_time FROM settled "
        "WHERE repo = ? ON CONFLICT DO UPDATE SET "
        "(time, decision_id) = (SELECT time, decision_id FROM settled WHERE "
        "repo IN (?1, ?2) AND pr = excluded.pr AND n = excluded.n "
        "ORDER BY decision_id IS NOT NULL DESC, julianday(time) DESC LIMIT 1), "
        "verified_loop_time = CASE WHEN julianday(excluded.verified_loop_time) > "
        "COALESCE(julianday(settled.verified_loop_time), 0) "
        "THEN excluded.verified_loop_time ELSE settled.verified_loop_time END, "
        "pending_time = CASE WHEN julianday(excluded.pending_time) > "
        "COALESCE(julianday(settled.pending_time), 0) "
        "THEN excluded.pending_time ELSE settled.pending_time END",
        (new, old),
    )
    c.execute("DELETE FROM settled WHERE repo = ?", (old,))
    c.execute(
        "UPDATE settled SET pending_time = NULL WHERE repo = ? AND "
        "julianday(pending_time) <= julianday(verified_loop_time)",
        (new,),
    )
    # A withdrawal under the other spelling still supersedes an older Done.
    for row in c.execute(
        "SELECT b.pr, b.n, b.time, b.decision_id FROM put_backs b "
        "JOIN settled s USING (repo, pr, n, decision_id) WHERE b.repo = ? "
        "AND julianday(b.time) >= julianday(s.time)",
        (new,),
    ).fetchall():
        put_back(c, new, *row)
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
