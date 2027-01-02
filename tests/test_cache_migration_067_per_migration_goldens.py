"""Cache 067 drops four indexes that another index already serves."""
from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from conftest import load_script, redirect_paths

IDEMPOTENCY_COVERED = True
MIGRATION = "067_drop_redundant_entry_indexes"
FIXTURE_DIR = Path(__file__).parent / "fixtures/migrations/per-migration" / MIGRATION
REDUNDANT = {
    "idx_entries_source": "session_entries(source_path)",
    "idx_codex_entries_source": "codex_session_entries(source_path)",
    "idx_codex_entries_source_root": "codex_session_entries(source_root_key)",
    "idx_codex_entries_timestamp": "codex_session_entries(timestamp_utc)",
}


def _redundant(conn) -> set:
    return {name for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index'")
        if name in REDUNDANT}


def _rows(conn) -> list:
    return sorted(line for line in conn.iterdump()
                  if not line.startswith("CREATE INDEX"))


def _handler(db):
    return next(m.handler for m in db._CACHE_MIGRATIONS if m.name == MIGRATION)


@pytest.fixture
def old(tmp_path):
    """The store before the migration: ``(_cctally_db, connection)``."""
    load_script()
    import _cctally_db as db
    shutil.copyfile(FIXTURE_DIR / "pre.sqlite", tmp_path / "pre")
    with closing(sqlite3.connect(tmp_path / "pre")) as conn:
        yield db, conn


def test_upgrade_drops_the_indexes_and_keeps_every_row(old, tmp_path):
    """User failure: an upgrade that loses a cost, that keeps the disk space
    and the writes of the old indexes, or that fails each time after it was
    stopped before its marker was written."""
    db, conn = old
    assert conn.execute("PRAGMA user_version").fetchone() == (66,)
    assert _redundant(conn) == set(REDUNDANT)
    before = _rows(conn)
    assert sum('INTO "session_entries"' in line
               or 'INTO "codex_session_entries"' in line for line in before) == 4
    for _ in range(2):
        _handler(db)(conn)
        assert _redundant(conn) == set()
        assert _rows(conn) == before
    shutil.copyfile(FIXTURE_DIR / "post.sqlite", tmp_path / "post")
    with closing(sqlite3.connect(tmp_path / "post")) as post:
        assert post.execute("PRAGMA user_version").fetchone() == (67,)
        assert _redundant(post) == set()


def test_claude_index_stays_while_nothing_replaces_it(old):
    """User failure: a store with duplicate rows, which has no unique index
    on the place of a row, reads its whole history for each file it
    checks."""
    db, conn = old
    conn.execute("DROP INDEX idx_entries_physical")
    _handler(db)(conn)
    assert _redundant(conn) == {"idx_entries_source"}


def test_an_upgrade_that_was_stopped_halfway_ends_at_the_next_start(
        tmp_path, monkeypatch):
    """User failure: a computer that is switched off during the upgrade is
    left with a part of the old indexes for good, or a new store is made with
    them."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    import _cctally_db as db
    path = _cctally_core.CACHE_DB_PATH
    with closing(ns["open_cache_db"]()) as conn:
        assert _redundant(conn) == set()
    with closing(sqlite3.connect(path)) as conn:
        for name, place in REDUNDANT.items():
            conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {place}")
        conn.execute("DELETE FROM schema_migrations WHERE name = ?",
                     (MIGRATION,))
        conn.execute("PRAGMA user_version = 66")
        conn.commit()
        drops = []

        def stop_after_two(action, *args):
            if action == sqlite3.SQLITE_DROP_INDEX:
                drops.append(args[0])
            return sqlite3.SQLITE_DENY if len(drops) > 2 else sqlite3.SQLITE_OK

        conn.set_authorizer(stop_after_two)
        with pytest.raises(sqlite3.DatabaseError):
            _handler(db)(conn)
    with closing(sqlite3.connect(path)) as conn:
        assert len(_redundant(conn)) == 2
    with closing(ns["open_cache_db"]()) as conn:
        assert _redundant(conn) == set()
        assert conn.execute("PRAGMA user_version").fetchone() == (
            len(db._CACHE_MIGRATIONS),)
