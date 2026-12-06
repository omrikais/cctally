"""Per-migration goldens for #789/#863 Task B's transcript source evidence
(conversations 014).

``pre.sqlite`` is a 013-head conversations store whose Claude and Codex
source cursors hold synthetic rows without the new evidence columns;
``post.sqlite`` is the handler's result.

Detects: a current conversations store that never receives the columns (its
schema apply returns early on the marker), an upgrade that invents evidence
for a cursor written before the columns existed, and an upgraded store whose
column definitions differ from a fresh store's (spec F22).
"""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from conftest import load_script


IDEMPOTENCY_COVERED = True
MIGRATION = "014_discovery_source_evidence"
FIXTURE_DIR = (
    Path(__file__).resolve().parent / "fixtures" / "migrations"
    / "per-migration" / ("conversations_" + MIGRATION))
PRE_DB = FIXTURE_DIR / "pre.sqlite"
POST_DB = FIXTURE_DIR / "post.sqlite"
EVIDENCE = {
    "conversation_source_files": ("source_ctime_ns",),
    "codex_conversation_source_files": (
        "source_ctime_ns", "head_sha256", "tail_sha256"),
}


@pytest.fixture
def db():
    load_script()
    import _cctally_db
    return _cctally_db


def _handler(db):
    return next(item.handler for item in db._CONVERSATIONS_MIGRATIONS
                if item.name == MIGRATION)


def _copy(path, tmp_path):
    target = tmp_path / path.name
    shutil.copyfile(path, target)
    return target


def _columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _cursor_rows(conn, table):
    keep = [c for c in _columns(conn, table) if c not in EVIDENCE[table]]
    return sorted(conn.execute(
        f"SELECT {', '.join(keep)} FROM {table}"), key=repr)


def test_pre_fixture_is_a_013_head_without_the_evidence(tmp_path):
    conn = sqlite3.connect(_copy(PRE_DB, tmp_path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 13
        for table, columns in EVIDENCE.items():
            assert not set(columns) & set(_columns(conn, table))
            assert conn.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0] >= 1
    finally:
        conn.close()


def test_post_fixture_adds_null_evidence_and_keeps_every_cursor(tmp_path):
    pre = sqlite3.connect(_copy(PRE_DB, tmp_path))
    post_dir = tmp_path / "post"
    post_dir.mkdir()
    post = sqlite3.connect(_copy(POST_DB, post_dir))
    try:
        assert post.execute("PRAGMA user_version").fetchone()[0] == 14
        for table, columns in EVIDENCE.items():
            assert set(columns) <= set(_columns(post, table))
            assert post.execute(
                f"SELECT COUNT(*) FROM {table} WHERE "
                + " OR ".join(f"{c} IS NOT NULL" for c in columns)
            ).fetchone()[0] == 0
            assert _cursor_rows(post, table) == _cursor_rows(pre, table)
        assert post.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE name=?",
            (MIGRATION,)).fetchone()[0] == 1
    finally:
        pre.close()
        post.close()


def test_handler_matches_a_fresh_store_and_reruns_as_a_no_op(db, tmp_path):
    """F22 for the transcript cursors: an upgraded store and a fresh store
    carry identical column definitions in the same order."""
    conn = sqlite3.connect(_copy(PRE_DB, tmp_path))
    fresh = sqlite3.connect(tmp_path / "fresh.db")
    try:
        db._apply_conversations_schema(fresh)
        fresh.commit()
        for _ in range(2):
            _handler(db)(conn)
            for table in EVIDENCE:
                assert (list(conn.execute(f"PRAGMA table_info({table})"))
                        == list(fresh.execute(f"PRAGMA table_info({table})")))
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
        fresh.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
