"""Per-migration goldens for #862's accounting change feed (cache 054).

``pre.sqlite`` is a 053-head store without any 054 object, holding Claude and
Codex entries and a stale ``accounting_feed_armed`` key (a re-upgrade after a
downgrade); ``post.sqlite`` is the handler's result.
Detects: an upgrade that leaves a stale arm key behind (the feed would then
fire before the owner phase sets readiness and epochs); an upgrade that scans
or seeds history while opening, or changes a base row; a delivered object
that differs from what a fresh store's schema apply creates; and a retry that
is not a no-op.
"""
from __future__ import annotations

import re
import shutil
import sqlite3
from pathlib import Path

import pytest

from conftest import load_script


IDEMPOTENCY_COVERED = True
MIGRATION = "054_accounting_read_models"
FIXTURE_DIR = (
    Path(__file__).resolve().parent / "fixtures" / "migrations"
    / "per-migration" / MIGRATION
)
PRE_DB = FIXTURE_DIR / "pre.sqlite"
POST_DB = FIXTURE_DIR / "post.sqlite"
BASE_TABLES = (
    "session_entries", "session_files", "codex_session_entries",
    "codex_session_files", "codex_conversation_threads", "codex_source_roots",
    "quota_window_snapshots",
)


@pytest.fixture
def db():
    load_script()
    import _cctally_db
    return _cctally_db


def _handler(db):
    return next(item.handler for item in db._CACHE_MIGRATIONS
                if item.name == MIGRATION)


def _copy(path: Path, tmp_path: Path) -> Path:
    target = tmp_path / path.name
    shutil.copyfile(path, target)
    return target


def _objects(conn, db):
    # The frozen 054 inventory, never the live registry: a later provider's
    # read-model objects (#1144 S1, migration 059) are not 054's.
    names = list(db._054_OBJECT_NAMES)
    return {
        name: sql for name, sql in conn.execute(
            "SELECT name, sql FROM sqlite_master "
            f"WHERE name IN ({','.join('?' * len(names))})", names)
    }


def _rows(conn, tables):
    return {table: sorted(conn.execute(f'SELECT * FROM "{table}"'), key=repr)
            for table in tables}


def _meta_keys(conn):
    return {key for (key,) in conn.execute("SELECT key FROM cache_meta")}


def test_pre_fixture_is_a_053_head_store(db):
    conn = sqlite3.connect(PRE_DB)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 53
        assert _objects(conn, db) == {}
        assert "accounting_feed_armed" in _meta_keys(conn)
        assert conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name = ?",
            (MIGRATION,)).fetchone() is None
        for table in ("session_entries", "codex_session_entries"):
            assert conn.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
    finally:
        conn.close()


def test_post_fixture_matches_a_fresh_store_and_seeds_nothing(db, tmp_path):
    fresh = sqlite3.connect(tmp_path / "fresh.db")
    try:
        fresh.execute("CREATE TABLE schema_migrations "
                      "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)")
        db._apply_cache_schema(fresh)
        fresh.commit()
        expected = _objects(fresh, db)
    finally:
        fresh.close()
    assert set(expected) == set(db._054_OBJECT_NAMES)
    assert set(db._054_OBJECT_NAMES) == set(
        db.accounting_read_model_object_names(db.ACCOUNTING_LEGACY_PROVIDERS))
    pre = sqlite3.connect(PRE_DB)
    post = sqlite3.connect(POST_DB)
    try:
        assert post.execute("PRAGMA user_version").fetchone()[0] == 54
        assert _objects(post, db) == expected
        assert "accounting_feed_armed" not in _meta_keys(post)
        assert _meta_keys(post) == _meta_keys(pre) - {"accounting_feed_armed"}
        for table in db.ACCOUNTING_READ_MODEL_TABLES:
            assert post.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
        assert _rows(post, BASE_TABLES) == _rows(pre, BASE_TABLES)
    finally:
        pre.close()
        post.close()


def test_handler_reads_no_base_table_and_is_idempotent(db, tmp_path):
    path = _copy(PRE_DB, tmp_path)
    conn = sqlite3.connect(path, isolation_level=None)
    statements: list[str] = []
    try:
        conn.set_trace_callback(statements.append)
        _handler(db)(conn)
        conn.set_trace_callback(None)
        reads = re.compile(
            r"\b(?:FROM|INTO|UPDATE|JOIN)\s+(" + "|".join(BASE_TABLES) + r")\b")
        dml = [s for s in statements
               if not re.match(r"\s*(CREATE|DROP|BEGIN|COMMIT|SAVEPOINT|"
                               r"RELEASE)\b", s, re.I)]
        assert [s for s in dml if reads.search(s)] == []
        first = (_objects(conn, db), _rows(conn, (*BASE_TABLES, "cache_meta",
                                                 *db.ACCOUNTING_READ_MODEL_TABLES)))
        conn.execute("INSERT INTO cache_meta VALUES"
                     " ('accounting_feed_armed', '1')")
        _handler(db)(conn)
        _handler(db)(conn)
        again = (_objects(conn, db), _rows(conn, (*BASE_TABLES, "cache_meta",
                                                 *db.ACCOUNTING_READ_MODEL_TABLES)))
        assert again == first
    finally:
        conn.close()


def test_unarmed_upgrade_writes_nothing_to_the_feed(db, tmp_path):
    """After the handler (marker stamped, arm key gone) writes feed nothing:
    arming is the owner phase's, in a later transaction."""
    path = _copy(POST_DB, tmp_path)
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, input_tokens, output_tokens)"
            " VALUES ('/x.jsonl', 9, '2026-11-17T11:00:00Z', 'm', 1, 1)")
        conn.execute("DELETE FROM codex_session_entries")
        assert conn.execute(
            "SELECT COUNT(*) FROM accounting_change_feed").fetchone()[0] == 0
    finally:
        conn.close()
