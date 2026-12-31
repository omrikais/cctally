"""Cache 065 names a stored compaction call from its own conversation (#1261).

``pre.sqlite`` is a 064 store with four conversations of one lineage: ``c1``
is a step call that its conversation names, ``c2`` one with a second name for
its number, ``c3`` one whose number no call carries, and ``u4`` a generation
without a name.
"""
from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from conftest import load_script

IDEMPOTENCY_COVERED = True
MIGRATION = "065_antigravity_step_call_models"
FIXTURE_DIR = Path(__file__).parent / "fixtures/migrations/per-migration" / MIGRATION
NEON = "gemini-4-neon"
UPGRADED = {"c1": NEON, "c2": None, "c3": None, "u4": None,
            **{f"g{n}": NEON for n in range(1, 5)}}


def _attempts(conn):
    return {row[0]: row[1:] for row in conn.execute(
        "SELECT response_id, model, * FROM antigravity_attempts")}


@pytest.fixture
def upgrade(tmp_path):
    load_script()
    import _cctally_db as db
    shutil.copyfile(FIXTURE_DIR / "pre.sqlite", tmp_path / "pre")
    handler = next(m.handler for m in db._CACHE_MIGRATIONS if m.name == MIGRATION)
    with closing(sqlite3.connect(tmp_path / "pre")) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (64,)
        yield db, conn, handler


@pytest.mark.parametrize("skipped_059", [False, True])
def test_upgrade_names_one_stored_call_and_changes_nothing_else(
        upgrade, tmp_path, skipped_059):
    """User failure: a compaction call stored by an older version stays out
    of Cost for good, also where 059 was skipped after it had run once; or
    the upgrade gives a call a model that its conversation does not name, or
    changes another row; or a second run after a crash changes it again."""
    _db, conn, handler = upgrade
    shutil.copyfile(FIXTURE_DIR / "post.sqlite", tmp_path / "post")
    if skipped_059:
        conn.execute("DELETE FROM schema_migrations WHERE name LIKE '059%'")
        conn.commit()
    before = set(conn.iterdump())
    for _ in range(2):
        handler(conn)
        after = set(conn.iterdump())
        (old,), (new,) = before - after, after - before
        assert new.startswith('INSERT INTO "antigravity_attempts"')
        assert new.replace(f"'{NEON}'", "NULL", 1) == old
        assert {rid: row[0] for rid, row in _attempts(conn).items()} == UPGRADED
    with closing(sqlite3.connect(tmp_path / "post")) as post:
        assert post.execute("PRAGMA user_version").fetchone() == (65,)
        assert _attempts(post) == _attempts(conn)


def test_upgrade_feeds_the_read_models_once(upgrade):
    """User failure: the dashboard keeps the old cost after the upgrade,
    because no feed row names the changed call, or it prices every call of
    the history again, because each one was written."""
    db, conn, handler = upgrade
    conn.execute("INSERT INTO cache_meta (key, value) VALUES (?, '1')",
                 (db.ACCOUNTING_FEED_ARMED_KEY,))
    conn.execute("INSERT INTO accounting_provider_state (provider, state, changed_at)"
                 " VALUES ('antigravity', 'ready', '2026-12-31T00:00:00Z')")
    conn.execute("INSERT INTO accounting_feed_state (provider, format, feed_epoch)"
                 " VALUES ('antigravity', ?, 'e')", (db.ACCOUNTING_FEED_FORMAT,))
    conn.commit()
    for _ in range(2):
        handler(conn)
        assert conn.execute(
            "SELECT provider, source_table, op, row_id FROM accounting_change_feed"
        ).fetchall() == [("antigravity", "antigravity_attempts", "update",
                          conn.execute("SELECT id FROM antigravity_attempts"
                                       " WHERE response_id = 'c1'").fetchone()[0])]


def test_upgrade_leaves_a_store_without_antigravity_alone(upgrade):
    """User failure: an install that skipped 059 has no Antigravity tables,
    so the upgrade fails and shows its error banner on every command."""
    db, conn, handler = upgrade
    for kind, name in reversed(db.ANTIGRAVITY_ACCOUNTING_OBJECTS):
        if kind == "table":
            conn.execute(f"DROP TABLE {name}")
    conn.commit()
    before = list(conn.iterdump())
    handler(conn)
    assert list(conn.iterdump()) == before
