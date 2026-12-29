"""A migration that fails part way must leave nothing behind that stops the retry."""

import sqlite3

import pytest
from prwatch import db as storage


def test_a_failed_migration_is_done_in_full_by_the_next_start(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as c:  # the first release's table, before decision_id
        c.execute(
            "CREATE TABLE settled (repo TEXT COLLATE NOCASE, pr INTEGER, n INTEGER, "
            "time TEXT, PRIMARY KEY (repo, pr, n))"
        )
        c.execute("INSERT INTO settled VALUES ('acme/shop', 5, 1, '2026-01-03T00:00:00Z')")
    c.close()
    repair = storage.repair_legacy_aliases
    repaired = []

    def fail(_):
        raise RuntimeError("disk full")

    # The last step of migrate(), after pending_time was added and filled.
    monkeypatch.setattr(storage, "repair_legacy_aliases", fail)
    with pytest.raises(RuntimeError, match="disk full"):
        storage.open_db(path)

    monkeypatch.setattr(
        storage, "repair_legacy_aliases", lambda c: repaired.append(True) or repair(c)
    )
    db = storage.open_db(path)
    assert db.one("SELECT pending_time FROM settled")[0] == "2026-01-03T00:00:00Z"
    assert repaired == [True]  # it too runs only when its column is new
    storage.open_db(path)
    assert repaired == [True]
