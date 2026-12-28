"""Confirm current ownership before applying a new read to a repository's history."""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timezone

from fieldkit import net
from fieldkit.db import DB

from . import github
from .config import Settings
from .recs import REPLY_KEY, REPO, is_number, put_back
from .repos import LINK, MIXED, UNAVAILABLE, repo_history, resolve

log = logging.getLogger(__name__)


def _inaccessible(exc: net.StatusError) -> bool:
    """An exhausted quota is temporary, even when the HTTP status is Forbidden."""
    if exc.status != 403:
        return exc.status in (404, 410, 451)
    response = exc.response
    if not response:
        return False
    headers = response.headers
    body = response.body.lower()
    return not (
        headers.get("x-ratelimit-remaining") == "0"
        or "retry-after" in headers
        or b"rate limit" in body
        or b"abuse detection" in body
    )


class Ownership:
    """One sweep's verified identities, shared by the pull, log and survey readers."""

    def __init__(self, db: DB, s: Settings):
        self.db = db
        self.tokens = {o.lower(): s.token(o) for o in s.owners}
        # Older sweeps could leave shop -> shop after shop -> store -> shop.
        # The pull history at a returned name still identifies its owner.
        aliases = db.get("renames", {})
        self.aliases = {k: v for k, v in aliases.items() if k.lower() != v.lower()}
        if self.aliases != aliases:
            db.put("renames", self.aliases)
        # Older readers could store the replacement's pulls under a name
        # that still redirected the original owner's reports and actions.
        self.alias_pulls: dict[int, set[str]] = {}
        self.unidentified: dict[str, str] = {}
        self.reads: dict[str, dict | None] = {}
        if self.aliases:
            for row in db.all(
                "SELECT DISTINCT repo, repo_id FROM prs WHERE repo IN (SELECT key FROM json_each(?))",
                json.dumps(self.aliases),
            ):
                alias = row["repo"].lower()
                if row["repo_id"] is None:
                    self.unidentified[alias] = self.aliases[alias].lower()
                else:
                    self.alias_pulls.setdefault(row["repo_id"], set()).add(alias)
        if (self.alias_pulls or self.unidentified) and not db.one(
            "SELECT 1 FROM repositories LIMIT 1"
        ):
            # The schema may already be current when importing legacy history.
            with db.tx() as c:
                repair_legacy_aliases(c)
        known, mixed = repo_history(db)
        self.known = {k: v for k, v in known.items() if k not in self.aliases}
        self.mixed = mixed.difference(self.aliases)
        self.incomplete: set[str] = set()
        if self.alias_pulls or self.unidentified:
            unresolved = {r["repo"].lower() for r in db.all("SELECT repo FROM unresolved_names")}
            self.incomplete = (
                {
                    self.aliases[alias].lower()
                    for aliases_with_pulls in self.alias_pulls.values()
                    for alias in aliases_with_pulls
                }
                .intersection(unresolved)
                .difference(known, mixed)
            )
            self.incomplete.update(unresolved.intersection(self.unidentified.values()))
        self.fresh_pulls: set[tuple[int, int]] = set()
        self.checked: set[str] = set()
        self.locations: dict[int, str] = {}
        self.missing: set[str] = set()
        self.failed: set[str] = set()

    def unread(self, name: str, number: int) -> None:
        """Invalidate stale checks at either spelling without clearing a fresh read."""
        for row in self.db.all(
            "SELECT repo, repo_id FROM prs WHERE repo IN (?, ?) AND number = ? AND state = 'open'",
            name,
            self.aliases.get(name, name),
            number,
        ):
            if (row["repo_id"], number) not in self.fresh_pulls:
                self.db.run(
                    "UPDATE prs SET checks = '', failing = '' WHERE repo = ? AND number = ?",
                    row["repo"],
                    number,
                )

    def _invalidate(self, name: str) -> None:
        """A contradicted binding is unsafe even if locating its owner fails."""
        self.db.run("INSERT OR IGNORE INTO unresolved_names VALUES (?)", name)
        self.db.run(
            "UPDATE prs SET checks = '', failing = '' WHERE repo = ? AND state = 'open'", name
        )

    def pending(
        self, names: set[str], unwatched: set[str] | None = None, *, decisions: bool = False
    ) -> set[str]:
        """A survey can be the sole evidence of a repository, even at its first name."""
        # A survey or pass may be the first sighting of a previously unavailable ID
        # at a new name. Only look up valid repository paths on watched accounts.
        parked = any(key.startswith(UNAVAILABLE) for key in self.known)
        targets = {v.lower() for v in self.aliases.values()}
        pending = set()
        for name in names:
            if not REPO.fullmatch(name) or not all(part.strip(".") for part in name.split("/")):
                continue
            known = (
                name in self.known or name in self.aliases or name in targets or name in self.mixed
            )
            if name.split("/")[0] not in self.tokens:
                # A removed account can still appear in the loop's reports. Keep its
                # last binding, but withhold presses until the account is read again.
                if known and unwatched is not None:
                    unwatched.add(name)
                continue
            # A missing spelling may still be useful in a loop report. It cannot
            # identify the owner of new decisions, even if a past alias is known.
            # A name seen only in a loop pass stays unverified until a pull or
            # survey identifies it. A log read need not query every new name.
            if decisions or known or name in self.failed or parked:
                if not self.check(name) or (decisions and name in self.missing):
                    pending.add(name)
                elif known and name in self.missing and unwatched is not None:
                    # The previous owner may still be reachable elsewhere. Only
                    # its earlier records can follow that ID, never a fresh action.
                    unwatched.add(name)
        return pending

    def _token(self, name: str) -> str:
        token = self.tokens.get(name.lower().split("/")[0])
        if not token:
            raise ValueError("no token for this account")
        return token

    @property
    def uncertain(self) -> set[str]:
        """Names whose next successful read can move multiple stored pulls."""
        return (
            self.mixed
            | self.incomplete
            | {alias for alias, target in self.unidentified.items() if target in self.incomplete}
        )

    def _metadata(self, name: str) -> dict | None:
        """A deferred alias check may need the same evidence as its caller."""
        if name not in self.reads:
            try:
                self.reads[name] = github.repository(name, self._token(name))
            except net.StatusError as exc:
                if not _inaccessible(exc):
                    raise
                self.reads[name] = None
        return self.reads[name]

    def check(self, name: str, read: dict | None = None) -> bool:
        """A failed lookup leaves first reads pending. Replays have their own binding."""
        name = name.lower()
        if name in self.checked:
            # A lagging response can contradict another read in this sweep.
            # Withhold new work and button presses until the next confirmation.
            if (
                read is not None
                and self.known.get(self.aliases.get(name, name).lower()) != read["repo_id"]
            ):
                self.failed.add(name)
                self._invalidate(name)
            return name not in self.failed
        if read is None and name in self.failed:
            return False
        self.failed.add(name)  # also breaks cycles in an incomplete alias history
        try:
            if read is None:
                read = self._metadata(name)
            if read is None:
                self._unavailable(name)
                self.missing.add(name)
            else:
                self.reads[name] = read
                self._confirm(name, read["repo"], read["repo_id"])
        except Exception as e:
            log.warning("%s identity not confirmed: %s", name, type(e).__name__)
            return False
        self.checked.add(name)
        self.failed.discard(name)
        return True

    def _unavailable(self, name: str) -> None:
        """A missing spelling cannot invalidate a live alias destination. Without a
        reliable legacy ID retain the old records separately, never guess a new owner."""
        if name in self.aliases:
            return
        identity = self.known.get(name)
        # An unrelated parked ID can prompt a lookup of a brand-new name. A
        # 404 gives no reason to detach its history unless there is evidence of reuse.
        if (
            identity is None
            and name not in self.mixed
            and not any(v.lower() == name for v in self.aliases.values())
        ):
            return
        if identity is not None:
            destination = (
                self._locate(name, identity)
                if name.split("/")[0] in self.tokens
                else f"{UNAVAILABLE}{identity}"
            )
            if not destination.startswith(UNAVAILABLE):
                self._confirm(name, destination, identity)
                return
        else:
            destination = f"{UNAVAILABLE}{uuid.uuid4().hex}"
        parked: dict[str, int] = {}
        with self.db.tx() as c:
            moves = {name: destination}
            if name in self.incomplete:
                parked = repair_legacy_aliases(c, name)
            if name in self.mixed:
                moves, retired, parked = self._split_mixed(c, name, {})
                destination = moves[name]
                c.executemany(
                    "INSERT INTO reused_names (name, repo) VALUES (?, ?)", retired.items()
                )
            aliases = {k: destination if v.lower() == name else v for k, v in self.aliases.items()}
            aliases[name] = destination
            _relocate(c, moves)
            if identity is not None:
                _remember(c, destination, identity)
            c.execute("INSERT OR REPLACE INTO kv VALUES ('renames', ?)", (json.dumps(aliases),))
            c.execute("DELETE FROM unresolved_names WHERE repo = ?", (name,))
        self.aliases = aliases
        self.incomplete.discard(name)
        self.mixed.discard(name)
        self.known.update(parked)
        if identity is not None:
            self.known[destination] = self.known.pop(name)

    def _confirm(self, name: str, repo: str, repo_id: int) -> None:
        """Follow an observed redirect, or retire an alias whose name has been reused."""
        reported = repo.lower()
        # A transfer outside the watched accounts stays at its readable old spelling.
        # Still compare IDs so a replacement that transferred too cannot inherit work.
        if not self.tokens.get(repo.split("/")[0].lower()):
            former = self.aliases.get(name, name)
            repo = (
                former
                if self.known.get(former.lower()) == repo_id and not former.startswith(UNAVAILABLE)
                else name
            )
        target = repo.lower()
        claims = {name: repo_id, target: repo_id}
        for key in claims:
            former = self.aliases.get(key, key).lower()
            if key in self.mixed or (
                (key in self.aliases or key in self.known) and self.known.get(former) != repo_id
            ):
                self._invalidate(key)
        # Invalidate the previous binding before a conflicting location or
        # an unreadable former alias destination can interrupt confirmation.
        if self.locations.get(repo_id, reported) != reported:
            raise ValueError("conflicting repository locations in one sweep")
        # An upgraded database may have no reliable pull ID at the old destination.
        # A redirect back to the original spelling is itself evidence of a return.
        # A read under a third name can also move the last ID-bearing pull
        # out of a legacy alias. Check its former destination first.
        previous_names = [
            alias
            for alias in self.alias_pulls.get(repo_id, ())
            if self.aliases.get(alias, "").lower() in self.incomplete
        ]
        for spelling in (name, target, *previous_names):
            former = self.aliases.get(spelling, "").lower()
            if (
                former
                and not former.startswith(UNAVAILABLE)
                and former not in (name, target)
                and (former not in self.known or former in self.incomplete)
            ):
                if former.split("/")[0] not in self.tokens:
                    self._unavailable(former)
                elif not self.check(former):
                    raise ValueError("unconfirmed former owner")

        # Follow occupied destinations by ID before moving anything. A swap closes
        # the chain when it reaches an identity we already located in this read.
        locations = {repo_id: repo}
        todo = list(claims)
        while todo:
            key = todo.pop()
            displaced = self.known.get(key)
            if displaced is None or displaced == claims[key]:
                continue
            if key not in (name, target):
                self._invalidate(key)
            if displaced in locations:
                continue
            destination = self._locate(key, displaced)
            locations[displaced] = destination
            if destination.startswith(UNAVAILABLE):
                continue
            key = destination.lower()
            if key in claims:
                raise ValueError("conflicting repository locations")
            claims[key] = displaced
            todo.append(key)

        moves = {
            key: locations[identity]
            for key, identity in self.known.items()
            if identity in locations and key != locations[identity].lower()
        }
        if name != target and name not in self.known and name not in self.aliases:
            moves[name] = repo  # a redirect is the first evidence of this legacy pull's ID
        aliases = {k: moves.get(v.lower(), v) for k, v in self.aliases.items()}
        aliases.update((k, v) for k, v in moves.items() if not k.startswith(UNAVAILABLE))
        retired = {}
        for key, identity in claims.items():
            destination = locations[identity]
            previous = aliases.pop(key, None)
            if previous and previous.lower() != destination.lower():
                retired[key] = previous
            if key != destination.lower():
                aliases[key] = destination

        # A search-only row at the alias might be a lagging redirect. Compare
        # both names before modifying either, without following the alias recursively.
        pending = self.incomplete.intersection(claims)
        observed = {}
        for alias, former in self.unidentified.items():
            if former in pending:
                result = self._metadata(alias) if self.tokens.get(alias.split("/")[0]) else None
                observed[alias] = result["repo_id"] if result else None

        # Vacate every old key before filling any destination. History, cached
        # decisions and replay boundaries become visible in a single commit.
        parked = {}
        with self.db.tx() as c:
            # Retain the original evidence until all pending groups in this move are resolved.
            for spelling in pending:
                recovered = repair_legacy_aliases(c, spelling, claims[spelling], observed)
                for bucket, owner in recovered.items():
                    if owner in locations:
                        moves[bucket] = locations[owner]
                    else:
                        parked[bucket] = owner
            # Legacy names can hold pulls from several owners, with or without
            # a stored alias. Separate conflicting IDs before filling a name
            # or moving its history wholesale. In a swap the outgoing owner
            # moves with its records, not into the unavailable bucket.
            for spelling, identity in claims.items():
                if spelling in self.mixed:
                    separate, history, unavailable = self._split_mixed(c, spelling, locations)
                    moves.update(separate)
                    retired.update(history)
                    parked.update(unavailable)
                    continue
                if spelling in moves:
                    expected = self.known.get(spelling, identity)
                elif spelling == locations[identity].lower():
                    expected = identity
                else:
                    continue  # a redirect whose pulls move individually below
                conflicts = c.execute(
                    "SELECT DISTINCT repo_id FROM prs WHERE repo = ? AND repo_id != ?",
                    (spelling, expected),
                ).fetchall()
                if conflicts:
                    _remember(c, spelling, identity)  # record reuse before moving its evidence
                for (previous_id,) in conflicts:
                    bucket = f"{UNAVAILABLE}{previous_id}"
                    _move_pulls(c, spelling, bucket, previous_id)
                    parked[bucket] = previous_id
                    if previous_id in locations and locations[previous_id] != bucket:
                        moves[bucket] = locations[previous_id]
            if moves:
                _relocate(c, moves)
            c.executemany("INSERT INTO reused_names (name, repo) VALUES (?, ?)", retired.items())
            if aliases != self.aliases:
                c.execute("INSERT OR REPLACE INTO kv VALUES ('renames', ?)", (json.dumps(aliases),))
            for identity, destination in locations.items():
                for old in self.alias_pulls.get(identity, ()):
                    if old != destination.lower():
                        _move_pulls(c, old, destination, identity)
                _remember(c, destination, identity)
                c.execute(
                    "UPDATE prs SET repo_id = ? WHERE repo = ? AND repo_id IS NULL",
                    (identity, destination),
                )
            c.executemany("DELETE FROM unresolved_names WHERE repo = ?", [(key,) for key in claims])
        self.incomplete.difference_update(claims)
        self.mixed.difference_update(claims)
        self.known.update(parked)
        for key in moves:
            self.known.pop(key, None)
        self.known.update((v.lower(), k) for k, v in locations.items())
        self.aliases = aliases
        self.locations[repo_id] = reported

    def _split_mixed(
        self, c: sqlite3.Connection, name: str, locations: dict[int, str]
    ) -> tuple[dict[str, str], dict[str, str], dict[str, int]]:
        """Detach name-only history. Identified pulls can recover independently."""
        detached = MIXED + uuid.uuid4().hex
        moves = {name: detached}
        retired = {name: detached}
        parked = {}
        for alias, target in self.aliases.items():
            if target.lower() == name:
                retired[alias] = detached
        for key, identity in _split_pulls(c, name).items():
            candidates = [n for n, i in self.known.items() if i == identity]
            if identity in locations:
                moves[key] = locations[identity]
            elif len(candidates) == 1:
                moves[key] = candidates[0]
            else:
                moves[key] = f"{UNAVAILABLE}{identity}"
                parked[moves[key]] = identity
        return moves, retired, parked

    def _locate(self, name: str, identity: int) -> str:
        """An inaccessible ID keeps its history but has no actionable GitHub name."""
        try:
            result = github.repository(identity, self._token(name))
        except net.StatusError as exc:
            if not _inaccessible(exc):
                raise
        else:
            if result["repo_id"] != identity:
                raise ValueError("unexpected repository identity")
            destination = result["repo"]
            if self.tokens.get(destination.split("/")[0].lower()):
                return destination
        return f"{UNAVAILABLE}{identity}"


def _consistent_dates(created: str, seen: str, event: str) -> bool:
    """A legacy update could overwrite the ID and creation date but retain first_seen."""

    def stamp(value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    try:
        return stamp(created) <= min(stamp(seen), stamp(event))
    except (OverflowError, TypeError, ValueError):
        return False


def _split_pulls(c: sqlite3.Connection, name: str) -> dict[str, int]:
    """Stage each legacy owner's pulls and their identifiable work separately."""
    pulls = {}
    for (identity,) in c.execute(
        "SELECT DISTINCT repo_id FROM prs WHERE repo = ? AND repo_id IS NOT NULL", (name,)
    ).fetchall():
        key = f"@moving/{uuid.uuid4().hex}"
        pulls[key] = identity
        actions = c.execute(
            "SELECT a.rowid, a.why, p.created, p.first_seen, a.time "
            "FROM actions a JOIN prs p ON p.repo = a.repo AND p.number = a.pr "
            "WHERE p.repo = ? AND p.repo_id = ?",
            (name, identity),
        ).fetchall()
        c.executemany(
            "UPDATE actions SET repo = ? WHERE rowid = ?",
            [
                (key, rowid)
                for rowid, why, created, seen, when in actions
                if not REPLY_KEY.match(why) and _consistent_dates(created, seen, when)
            ],
        )
        presses = c.execute(
            "SELECT d.rowid, p.created, p.first_seen, d.time "
            "FROM delegations d JOIN prs p ON p.repo = d.repo AND p.number = d.pr "
            "WHERE p.repo = ? AND p.repo_id = ? AND d.key = 'pr' AND d.entry_id = '' "
            "AND trim(d.revision) != '' AND d.revision = p.head_sha",
            (name, identity),
        ).fetchall()
        c.executemany(
            "UPDATE delegations SET repo = ? WHERE rowid = ?",
            [
                (key, rowid)
                for rowid, created, seen, when in presses
                if _consistent_dates(created, seen, when)
            ],
        )
        c.execute("UPDATE prs SET repo = ? WHERE repo = ? AND repo_id = ?", (key, name, identity))
    return pulls


def repair_legacy_aliases(
    c: sqlite3.Connection,
    pending: str | None = None,
    confirmed_id: int | None = None,
    observed: dict[str, int | None] | None = None,
) -> dict[str, int]:
    """Repair old aliases before serving presses or committing a newly identified target."""
    if (
        pending is None
        and c.execute(
            "SELECT 1 FROM repositories UNION ALL SELECT 1 FROM reused_names LIMIT 1"
        ).fetchone()
    ):
        return {}  # the new reader already recorded ownership or a replay boundary
    groups: dict[str, set[str]] = {}
    for alias, target in c.execute(
        "SELECT key, value FROM json_each((SELECT value FROM kv WHERE key = 'renames'))"
    ):
        if alias.lower() != target.lower():
            groups.setdefault(target.lower(), {target.lower()}).add(alias.lower())

    detached: dict[str, str] = {}
    parked: dict[str, int] = {}
    for target, names in groups.items():
        if pending is not None and target != pending:
            continue
        keys = json.dumps(sorted(names))
        pulls: dict[int, list[sqlite3.Row]] = {}
        original: set[int] = {confirmed_id} if confirmed_id is not None else set()
        others: set[int] = set()
        unidentified: set[str] = set()
        for row in c.execute(
            "SELECT repo, number, COALESCE(repo_id, CASE WHEN repo = ? THEN ? END) AS repo_id, "
            "created, first_seen FROM prs WHERE repo IN (SELECT value FROM json_each(?))",
            (target, confirmed_id, keys),
        ):
            pulls.setdefault(row["number"], []).append(row)
            spelling = row["repo"].lower()
            if row["repo_id"] is not None:
                owners = original if spelling == target else others
                owners.add(row["repo_id"])
            elif spelling != target:
                unidentified.add(spelling)
        if not others and not unidentified:
            continue
        conflict = len(original | others) > 1
        if pending is None and (not original or (unidentified and not conflict)):
            # Renames predate pull IDs. Withhold every press in this group
            # until we can tell a lagging search from a different owner.
            c.executemany(
                "INSERT OR IGNORE INTO unresolved_names VALUES (?)", [(n,) for n in names]
            )
            continue
        if pending is not None:
            c.executemany("DELETE FROM unresolved_names WHERE repo = ?", [(n,) for n in names])
        if (
            original
            and not conflict
            and all((observed or {}).get(alias) in original for alias in unidentified)
        ):
            for alias in unidentified:
                _move_unidentified(c, alias, target, confirmed_id)
            continue
        # The published report still carries the original spelling. Protect
        # both names on replay and keep the pull rows for ordinary ID recovery.
        group = {name: MIXED + uuid.uuid4().hex for name in names}
        detached.update(group)
        for alias in unidentified:
            _move_unidentified(c, alias, group[alias], None)
        for table in ("actions", "delegations", "settled", "put_backs"):
            c.executemany(
                f"UPDATE {table} SET repo = ?2 WHERE repo = ?1", group.items()  # nosec B608
            )
        for action in c.execute(
            "SELECT a.rowid, a.pr, a.time, a.why, p.report FROM actions a "
            "JOIN passes p ON p.id = a.pass_id WHERE a.repo IN (SELECT value FROM json_each(?))",
            (json.dumps(list(group.values())),),
        ).fetchall():
            identity = _alias_action_owner(action, pulls.get(action["pr"], []), names, target)
            if identity is None:
                continue
            if original == {identity}:
                destination = target
            else:
                destination = f"{UNAVAILABLE}{identity}"
                _remember(c, destination, identity)
                parked[destination] = identity
            c.execute("UPDATE actions SET repo = ? WHERE rowid = ?", (destination, action["rowid"]))
    if detached:
        _move_recommendations(c, detached)
        c.executemany("INSERT INTO reused_names (name, repo) VALUES (?, ?)", detached.items())
    return parked


def _move_unidentified(
    c: sqlite3.Connection, alias: str, destination: str, identity: int | None
) -> None:
    """Only a verified same-owner redirect can identify a search-only pull."""
    key = f"@moving/{uuid.uuid4().hex}"
    c.execute(
        "UPDATE prs SET repo = ?, repo_id = ? WHERE repo = ? AND repo_id IS NULL",
        (key, identity, alias),
    )
    _move_pulls(c, key, destination)


def _alias_action_owner(
    action: sqlite3.Row, pulls: list[sqlite3.Row], names: set[str], target: str
) -> int | None:
    """A matching report cannot distinguish two possible owners of a pull number."""
    if REPLY_KEY.match(action["why"]):
        return None
    candidates: dict[str, int] = {}
    for row in pulls:
        if row["repo_id"] is None or not _consistent_dates(
            row["created"], row["first_seen"], row["first_seen"]
        ):
            return None
        if _consistent_dates(row["created"], row["first_seen"], action["time"]):
            candidates[row["repo"].lower()] = row["repo_id"]
    if len(set(candidates.values())) != 1:
        return None
    try:
        report = json.loads(action["report"])
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(report, dict):
        return None
    evidence: set[str] = set()
    for group in ("needs_you", "majors", "handwritten"):
        items = report.get(group) or []
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("url"), str):
                continue
            link = LINK.fullmatch(item["url"])
            if not link or link[2] != "pull" or int(link[3]) != action["pr"]:
                continue
            source = link[1].lower()
            if source not in names:
                continue
            if item.get("repo") and str(item["repo"]).lower() != source:
                return None
            if item.get("pr") is not None and (
                not is_number(item["pr"]) or item["pr"] != action["pr"]
            ):
                return None
            evidence.add(source)
    if len(evidence) != 1:
        return None
    # A link under the old name may predate a move. A direct link at
    # the destination cannot prove that it meant a later alias owner.
    return candidates.get(evidence.pop(), candidates.get(target))


def _move_recommendations(c: sqlite3.Connection, moves: dict[str, str]) -> None:
    cached = c.execute("SELECT value FROM kv WHERE key = 'recommendations'").fetchone()
    if cached:
        saved = json.loads(cached[0])
        for item in saved.get("items") or []:
            resolve(item, moves)
        saved["items"] = [
            item for item in saved.get("items") or [] if not item["repo"].startswith(UNAVAILABLE)
        ]
        c.execute("UPDATE kv SET value = ? WHERE key = 'recommendations'", (json.dumps(saved),))


def _relocate(c: sqlite3.Connection, moves: dict[str, str]) -> None:
    """Use temporary names only inside this transaction, even for cycles."""
    _move_recommendations(c, moves)
    temporary = {}
    for old, destination in moves.items():
        key = f"@moving/{uuid.uuid4().hex}"
        temporary[key] = destination
        for table in ("actions", "prs", "settled", "delegations", "put_backs", "reused_names"):
            c.execute(f"UPDATE {table} SET repo = ? WHERE repo = ?", (key, old))  # nosec B608
        if old.startswith(UNAVAILABLE):
            c.execute("DELETE FROM repositories WHERE repo = ?", (old,))
    for key, destination in temporary.items():
        _move(c, key, destination)


def _remember(c: sqlite3.Connection, repo: str, repo_id: int) -> None:
    c.execute(
        "INSERT INTO repositories (repo, repo_id, reused) VALUES (?1, ?2, "
        "EXISTS (SELECT 1 FROM prs WHERE repo = ?1 AND repo_id != ?2)) "
        "ON CONFLICT(repo) DO UPDATE SET repo_id = excluded.repo_id, "
        "reused = repositories.reused OR excluded.reused OR repositories.repo_id != excluded.repo_id",
        (repo, repo_id),
    )


def _move(c: sqlite3.Connection, old: str, new: str) -> None:
    """Merge staged rows with any records already stored at their destination."""
    c.execute("UPDATE reused_names SET repo = ? WHERE repo = ?", (new, old))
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
        "INSERT INTO settled (repo, pr, n, time, decision_id, pending_time, verified_loop_time, "
        "pending_pass, verified_pass, verified_revision, watermark_pass) "
        "SELECT ?, pr, n, time, decision_id, pending_time, verified_loop_time, pending_pass, "
        "verified_pass, verified_revision, watermark_pass FROM settled "
        "WHERE repo = ? ON CONFLICT DO UPDATE SET "
        "(time, decision_id, verified_pass, verified_revision) = "
        "(SELECT time, decision_id, verified_pass, verified_revision FROM settled WHERE "
        "repo IN (?1, ?2) AND pr = excluded.pr AND n = excluded.n "
        "ORDER BY decision_id IS NOT NULL DESC, julianday(time) DESC LIMIT 1), "
        "watermark_pass = CASE WHEN julianday(excluded.verified_loop_time) > "
        "COALESCE(julianday(settled.verified_loop_time), 0) "
        "THEN excluded.watermark_pass ELSE settled.watermark_pass END, "
        "verified_loop_time = CASE WHEN julianday(excluded.verified_loop_time) > "
        "COALESCE(julianday(settled.verified_loop_time), 0) "
        "THEN excluded.verified_loop_time ELSE settled.verified_loop_time END, "
        "pending_pass = CASE WHEN julianday(excluded.pending_time) > "
        "COALESCE(julianday(settled.pending_time), 0) "
        "THEN excluded.pending_pass ELSE settled.pending_pass END, "
        "pending_time = CASE WHEN julianday(excluded.pending_time) > "
        "COALESCE(julianday(settled.pending_time), 0) "
        "THEN excluded.pending_time ELSE settled.pending_time END",
        (new, old),
    )
    c.execute("DELETE FROM settled WHERE repo = ?", (old,))
    c.execute(
        "UPDATE settled SET pending_time = NULL, pending_pass = NULL WHERE repo = ? AND "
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
    _move_pulls(c, old, new)


def _move_pulls(c: sqlite3.Connection, old: str, new: str, identity: int | None = None) -> None:
    """A destination row wins. A legacy alias may still hold other repositories' pulls."""
    c.execute(
        "DELETE FROM prs WHERE repo = ?1 AND (?3 IS NULL OR repo_id = ?3) "
        "AND EXISTS (SELECT 1 FROM prs d WHERE d.repo = ?2 AND d.number = prs.number "
        "AND (prs.repo_id IS NULL OR d.repo_id IS NULL OR d.repo_id = prs.repo_id))",
        (old, new, identity),
    )
    if new.startswith(UNAVAILABLE):
        c.execute(
            "UPDATE prs SET repo = ?, url = '', checks = '', failing = '', "
            "state = CASE WHEN state = 'open' THEN 'unavailable' ELSE state END "
            "WHERE repo = ?2 AND (?3 IS NULL OR repo_id = ?3)",
            (new, old, identity),
        )
    else:
        c.execute(
            "UPDATE prs SET repo = ?1, url = 'https://github.com/' || ?1 || '/pull/' || number, "
            "state = CASE WHEN state = 'unavailable' THEN 'open' ELSE state END "
            "WHERE repo = ?2 AND (?3 IS NULL OR repo_id = ?3)",
            (new, old, identity),
        )
