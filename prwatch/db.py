"""The app's schema. The run ledger comes from fieldkit."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fieldkit import runs
from fieldkit.db import DB, KV, add_column

from .ownership import repair_legacy_aliases

SCHEMA = runs.SCHEMA + KV + """
-- Every pull request ever seen, open or not. state: open, merged, closed, unavailable.
CREATE TABLE IF NOT EXISTS prs (
    repo TEXT NOT NULL COLLATE NOCASE,  -- GitHub names ignore case
    number INTEGER NOT NULL,
    title TEXT NOT NULL,
    author TEXT NOT NULL,
    url TEXT NOT NULL,
    head_ref TEXT NOT NULL DEFAULT '',
    head_sha TEXT NOT NULL DEFAULT '',
    same_repo INTEGER NOT NULL DEFAULT 1,
    draft INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',
    checks TEXT NOT NULL DEFAULT '',
    failing TEXT NOT NULL DEFAULT '',
    mergeable TEXT NOT NULL DEFAULT '',
    closed_at TEXT NOT NULL DEFAULT '',
    merged_by TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    PRIMARY KEY (repo, number)
);
CREATE INDEX IF NOT EXISTS prs_state ON prs (state);
CREATE INDEX IF NOT EXISTS prs_open_order ON prs (created, repo, number) WHERE state = 'open';
-- The repository GitHub last identified at a name, even with no open pull requests.
-- Older pulls at the same name may still belong to a different repository.
CREATE TABLE IF NOT EXISTS repositories (
    repo TEXT PRIMARY KEY COLLATE NOCASE,
    repo_id INTEGER NOT NULL,
    reused INTEGER NOT NULL DEFAULT 0
);
-- A changed or unwatched name whose ownership must be rechecked before use.
CREATE TABLE IF NOT EXISTS unresolved_names (repo TEXT PRIMARY KEY COLLATE NOCASE);
-- One row per pass of the loop: what it published. id is the loop's run id.
CREATE TABLE IF NOT EXISTS passes (
    id TEXT PRIMARY KEY,
    time TEXT NOT NULL,
    report TEXT NOT NULL
);
-- Each time a name is taken by another repository, remember where it led before.
-- Passes already read keep that meaning, even if their records arrive again.
CREATE TABLE IF NOT EXISTS reused_names (
    generation INTEGER PRIMARY KEY,
    name TEXT NOT NULL COLLATE NOCASE,
    repo TEXT NOT NULL COLLATE NOCASE
);
-- What a pass did to one pull request.
CREATE TABLE IF NOT EXISTS actions (
    pass_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    time TEXT NOT NULL,
    repo TEXT NOT NULL COLLATE NOCASE,  -- GitHub names ignore case
    pr INTEGER NOT NULL,
    action TEXT NOT NULL,
    why TEXT NOT NULL,
    package TEXT NOT NULL DEFAULT '',
    from_v TEXT NOT NULL DEFAULT '',
    to_v TEXT NOT NULL DEFAULT '',
    major INTEGER NOT NULL DEFAULT 0,
    verdict TEXT NOT NULL DEFAULT '',
    deploy TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (pass_id, idx)
);
CREATE INDEX IF NOT EXISTS actions_pr ON actions (repo, pr);
CREATE INDEX IF NOT EXISTS actions_package ON actions (package);
-- Items handed to the loop with the Delegate button. key is the need's key, "pr", or for a
-- survey's issue "rec-<section>" ("rec" for the whole issue), pr then being the issue.
-- What the page showed at the press is in revision and entry_id, added in migrate().
CREATE TABLE IF NOT EXISTS delegations (
    repo TEXT NOT NULL COLLATE NOCASE,
    pr INTEGER NOT NULL,
    key TEXT NOT NULL,
    time TEXT NOT NULL,
    PRIMARY KEY (repo, pr, key)
);
-- Sections of an open survey issue marked done: on the Recommendations pages, or by a pass
-- that found one already in place (action "done", reason "rec-<n> ...").
CREATE TABLE IF NOT EXISTS settled (
    repo TEXT NOT NULL COLLATE NOCASE,
    pr INTEGER NOT NULL,
    n INTEGER NOT NULL,
    time TEXT NOT NULL,
    PRIMARY KEY (repo, pr, n)
);
-- Manual withdrawals belong to the displayed revision, even when older logs arrive late.
CREATE TABLE IF NOT EXISTS put_backs (
    repo TEXT NOT NULL COLLATE NOCASE,
    pr INTEGER NOT NULL,
    n INTEGER NOT NULL,
    decision_id TEXT NOT NULL,
    time TEXT NOT NULL,
    PRIMARY KEY (repo, pr, n, decision_id)
);
-- The loop's own run records (start and finish merged), kept past the log store's retention.
CREATE TABLE IF NOT EXISTS loop_runs (
    run TEXT PRIMARY KEY,
    started TEXT NOT NULL DEFAULT '',
    finished TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    covered TEXT NOT NULL DEFAULT '',
    blocked TEXT NOT NULL DEFAULT '',
    needs_human TEXT NOT NULL DEFAULT '',
    duration_s INTEGER NOT NULL DEFAULT 0,
    every_s INTEGER NOT NULL DEFAULT 0,
    max_age_s INTEGER NOT NULL DEFAULT 0,
    session TEXT NOT NULL DEFAULT ''
);
"""


def migrate(c: sqlite3.Connection) -> None:
    """Columns added after the first release go here, one ``add_column`` each.

    It runs in one write transaction: nothing here may begin or end one."""
    # GitHub's id for the repository, which a rename does not change. NULL until read again.
    add_column(c, "prs", "repo_id", "INTEGER")
    upgrade = add_column(c, "passes", "generation", "INTEGER NOT NULL DEFAULT 0")
    # Old names the account could not confirm when this pass was first read.
    add_column(c, "passes", "unwatched", "TEXT NOT NULL DEFAULT '[]'")
    # When the record was signed, which is then also its time. Empty: it was not checked.
    add_column(c, "passes", "signed_at", "TEXT NOT NULL DEFAULT ''")
    add_column(c, "settled", "decision_id", "TEXT")
    # A later pass may refer to a replacement section. Keep the verified mark until we know.
    if add_column(c, "settled", "pending_time", "TEXT"):
        c.execute("UPDATE settled SET pending_time = time WHERE decision_id IS NULL")
    add_column(c, "settled", "verified_loop_time", "TEXT")
    # Associate each derived timestamp with the pass that supplied it.
    add_column(c, "settled", "pending_pass", "TEXT")
    add_column(c, "settled", "verified_pass", "TEXT")
    add_column(c, "settled", "verified_revision", "TEXT")
    add_column(c, "settled", "watermark_pass", "TEXT")
    # What a press was shown: a pull request's head commit or a survey section's decision_id,
    # and the fingerprint of the report's entry. Empty: nothing was, or a press before this.
    add_column(c, "delegations", "revision", "TEXT NOT NULL DEFAULT ''")
    add_column(c, "delegations", "entry_id", "TEXT NOT NULL DEFAULT ''")
    if upgrade:
        # Retire contradicted aliases before serving any old decisions or delegations.
        repair_legacy_aliases(c)


def open_db(path: Path) -> DB:
    db = DB(path, SCHEMA, migrate, atomic_migrate=True)
    with runs.only(db):  # marks a sweep a restart cut off, unless one is alive right now
        pass
    return db
