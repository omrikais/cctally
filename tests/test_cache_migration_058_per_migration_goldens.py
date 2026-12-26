"""Per-migration goldens for #789/#863 Task B's source evidence (cache 058).

``pre.sqlite`` is a 057-head store whose ``session_files`` and
``codex_session_files`` hold synthetic cursors but no incarnation-evidence
columns and no ``discovery_orphan_candidates`` table; ``post.sqlite`` is the
handler's result.

Detects: an existing install that never receives the evidence columns (its
schema apply is version-gated, so only the migration reaches it), an upgrade
that invents evidence for a cursor written before the columns existed (a
backfilled stat would assert a read the migration never made, and a later
replacement would be mistaken for the same file), an upgrade that rewrites
cursor rows, and an upgraded store whose column order or orphan table differs
from a fresh store's (spec F22).
"""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from conftest import load_script


IDEMPOTENCY_COVERED = True
MIGRATION = "058_discovery_source_evidence"
REPO = Path(__file__).resolve().parent.parent
FIXTURE_DIR = (
    REPO / "tests" / "fixtures" / "migrations" / "per-migration" / MIGRATION)
PRE_DB = FIXTURE_DIR / "pre.sqlite"
POST_DB = FIXTURE_DIR / "post.sqlite"
EVIDENCE = {
    "session_files": ("source_dev", "source_ino", "source_ctime_ns",
                      "prefix_sha256", "prefix_offset"),
    "codex_session_files": ("source_ctime_ns", "head_sha256", "tail_sha256"),
}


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


def _columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _orphan_sql(conn):
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' "
        "AND name='discovery_orphan_candidates'").fetchone()
    return None if row is None else row[0]


def _cursor_rows(conn, table):
    keep = [c for c in _columns(conn, table)
            if c not in EVIDENCE[table]]
    return sorted(conn.execute(
        f"SELECT {', '.join(keep)} FROM {table}"), key=repr)


def _fresh(tmp_path):
    conn = sqlite3.connect(tmp_path / "fresh.db")
    load_script()
    import _cctally_db
    _cctally_db._apply_cache_schema(conn)
    # Compare 058 against its own cursor layout, before 060 appends fields.
    conn.execute("ALTER TABLE codex_session_files DROP COLUMN service_tier_state")
    conn.execute("ALTER TABLE codex_session_files DROP COLUMN last_service_tier")
    # ... and before 061 appends the Claude deferral marker.
    conn.execute("ALTER TABLE session_files DROP COLUMN deferred_incarnation")
    conn.commit()
    return conn


def test_pre_fixture_is_a_057_head_without_the_evidence(tmp_path):
    conn = sqlite3.connect(_copy(PRE_DB, tmp_path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 57
        for table, columns in EVIDENCE.items():
            assert not set(columns) & set(_columns(conn, table))
            assert conn.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0] >= 1
        assert _orphan_sql(conn) is None
    finally:
        conn.close()


def test_post_fixture_adds_null_evidence_and_keeps_every_cursor(tmp_path):
    pre = sqlite3.connect(_copy(PRE_DB, tmp_path))
    post_dir = tmp_path / "post"
    post_dir.mkdir()
    post = sqlite3.connect(_copy(POST_DB, post_dir))
    try:
        assert post.execute("PRAGMA user_version").fetchone()[0] == 58
        for table, columns in EVIDENCE.items():
            assert set(columns) <= set(_columns(post, table))
            assert post.execute(
                f"SELECT COUNT(*) FROM {table} WHERE "
                + " OR ".join(f"{c} IS NOT NULL" for c in columns)
            ).fetchone()[0] == 0
            assert _cursor_rows(post, table) == _cursor_rows(pre, table)
        assert _orphan_sql(post) is not None
        assert post.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE name=?",
            (MIGRATION,)).fetchone()[0] == 1
    finally:
        pre.close()
        post.close()


def test_handler_matches_a_fresh_store_and_reruns_as_a_no_op(db, tmp_path):
    """F22: an upgraded store and a fresh store carry identical column
    definitions, in the same order, and the same orphan table."""
    conn = sqlite3.connect(_copy(PRE_DB, tmp_path))
    fresh = _fresh(tmp_path)
    try:
        for _ in range(2):
            _handler(db)(conn)
            for table in EVIDENCE:
                assert (list(conn.execute(f"PRAGMA table_info({table})"))
                        == list(fresh.execute(f"PRAGMA table_info({table})")))
            assert _orphan_sql(conn) == _orphan_sql(fresh)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
        fresh.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
