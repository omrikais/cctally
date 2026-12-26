"""Per-migration goldens for #1144 S1's Antigravity accounting (cache 059).

``pre.sqlite`` is an armed 058-head store: no Antigravity table, read models
with the legacy two-provider CHECKs, no ``accounting_shape`` key, one Claude
entry and the feed arm key. ``post.sqlite`` is the handler's result.

Detects: an existing install that never receives the Antigravity ledger (its
schema apply is version-gated, so only the migration reaches it); an upgrade
that keeps two-provider CHECKs, so the first Antigravity arming or count row
is refused; an upgrade that keeps the arm key or any derived read-model row,
so a feed or projection written under the old shape is served after it; an
upgrade that rewrites a physical row; an upgraded store whose Antigravity
tables, indexes or read-model objects differ from a fresh three-provider
store's; and a retry that is not a no-op.
"""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from conftest import load_script


IDEMPOTENCY_COVERED = True
MIGRATION = "059_antigravity_accounting"
REPO = Path(__file__).resolve().parent.parent
FIXTURE_DIR = (
    REPO / "tests" / "fixtures" / "migrations" / "per-migration" / MIGRATION)
PRE_DB = FIXTURE_DIR / "pre.sqlite"
POST_DB = FIXTURE_DIR / "post.sqlite"
PHYSICAL = ("session_entries", "session_files", "codex_session_entries",
            "codex_session_files")
LEGACY_CHECK = "CHECK (provider IN ('claude', 'codex'))"
ALL_CHECK = "CHECK (provider IN ('claude', 'codex', 'antigravity'))"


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


def _sql(conn, names):
    names = list(names)
    return {
        name: sql for name, sql in conn.execute(
            "SELECT name, sql FROM sqlite_master "
            f"WHERE name IN ({','.join('?' * len(names))})", names)
    }


def _antigravity(conn, db):
    return _sql(conn, (name for _k, name in db.ANTIGRAVITY_ACCOUNTING_OBJECTS))


def _read_models(conn, db):
    return _sql(conn, (name for _k, name in db.ACCOUNTING_READ_MODEL_OBJECTS))


def _rows(conn, tables):
    return {table: sorted(conn.execute(f'SELECT * FROM "{table}"'), key=repr)
            for table in tables}


def _meta(conn):
    return dict(conn.execute("SELECT key, value FROM cache_meta"))


def _fresh(tmp_path, db):
    """A fresh three-provider store: the schema apply, then the 059 DDL
    target, as a fresh install's post-dispatch delivery leaves it."""
    conn = sqlite3.connect(tmp_path / "fresh.db", isolation_level=None)
    conn.execute("CREATE TABLE schema_migrations "
                 "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)")
    db._apply_cache_schema(conn)
    db._apply_accounting_read_models(
        conn, recreate=True, providers=db.ACCOUNTING_ALL_PROVIDERS)
    return conn


def test_pre_fixture_is_a_058_head_without_antigravity(db, tmp_path):
    conn = sqlite3.connect(_copy(PRE_DB, tmp_path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 58
        assert _antigravity(conn, db) == {}
        assert db.accounting_shape(conn) == db.ACCOUNTING_LEGACY_PROVIDERS
        assert db.ACCOUNTING_SHAPE_KEY not in _meta(conn)
        assert "accounting_feed_armed" in _meta(conn)
        assert set(_read_models(conn, db)) == set(db._054_OBJECT_NAMES)
        checks = "".join(_read_models(conn, db).values())
        assert LEGACY_CHECK in checks and "antigravity" not in checks
        assert conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name = ?",
            (MIGRATION,)).fetchone() is None
        assert conn.execute(
            "SELECT COUNT(*) FROM session_entries").fetchone()[0] == 1
    finally:
        conn.close()


def test_post_fixture_adds_antigravity_and_three_provider_read_models(
        db, tmp_path):
    pre = sqlite3.connect(_copy(PRE_DB, tmp_path))
    post_dir = tmp_path / "post"
    post_dir.mkdir()
    post = sqlite3.connect(_copy(POST_DB, post_dir))
    try:
        assert post.execute("PRAGMA user_version").fetchone()[0] == 59
        assert set(_antigravity(post, db)) == {
            name for _k, name in db.ANTIGRAVITY_ACCOUNTING_OBJECTS}
        for kind, name in db.ANTIGRAVITY_ACCOUNTING_OBJECTS:
            if kind == "table":
                assert post.execute(
                    f"SELECT COUNT(*) FROM {name}").fetchone()[0] == 0, name
        assert set(_read_models(post, db)) == {
            name for _k, name in db.ACCOUNTING_READ_MODEL_OBJECTS}
        checks = "".join(_read_models(post, db).values())
        assert LEGACY_CHECK not in checks
        assert checks.count(ALL_CHECK) == 6
        assert db.accounting_shape(post) == db.ACCOUNTING_ALL_PROVIDERS
        assert db.accounting_admits_antigravity(post)
        meta = _meta(post)
        assert "accounting_feed_armed" not in meta
        assert set(meta) == (set(_meta(pre)) - {"accounting_feed_armed"}) | {
            db.ACCOUNTING_SHAPE_KEY}
        for table in db.ACCOUNTING_READ_MODEL_TABLES:
            assert post.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
        assert _rows(post, PHYSICAL) == _rows(pre, PHYSICAL)
        assert post.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE name=?",
            (MIGRATION,)).fetchone()[0] == 1
    finally:
        pre.close()
        post.close()


def test_handler_matches_a_fresh_store_and_reruns_as_a_no_op(db, tmp_path):
    """An upgraded store and a fresh three-provider store carry identical
    Antigravity and read-model definitions; a rerun, even over a stale arm
    key, changes nothing and keeps every physical row."""
    conn = sqlite3.connect(_copy(PRE_DB, tmp_path), isolation_level=None)
    fresh = _fresh(tmp_path, db)
    try:
        before = _rows(conn, PHYSICAL)
        first = None
        for _ in range(2):
            _handler(db)(conn)
            assert _antigravity(conn, db) == _antigravity(fresh, db)
            assert _read_models(conn, db) == _read_models(fresh, db)
            state = (_rows(conn, (*PHYSICAL, "cache_meta",
                                  *db.ACCOUNTING_READ_MODEL_TABLES)))
            assert first is None or state == first
            first = state
            conn.execute("INSERT INTO cache_meta VALUES"
                         " ('accounting_feed_armed', '1')")
        assert _rows(conn, PHYSICAL) == before
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
        fresh.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
