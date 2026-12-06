"""Per-migration goldens for #862 Task B item 3's quota read indexes (cache 056).

``pre.sqlite`` is a 055-head store without the two expression indexes, holding
Codex quota rows (active, closed, one with an unreadable reset) and a Claude
row; ``post.sqlite`` is the handler's result.
Detects: an upgrade that rewrites quota rows while opening (stored-data
damage), an index whose definition differs from the one a fresh store gets
(the loader would then seek a differently keyed index or fall back
silently), and a re-upgrade that fails on indexes already present.
"""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from conftest import load_script


IDEMPOTENCY_COVERED = True
MIGRATION = "056_codex_quota_recent_read_indexes"
REPO = Path(__file__).resolve().parent.parent
FIXTURE_DIR = (
    REPO / "tests" / "fixtures" / "migrations" / "per-migration" / MIGRATION)
PRE_DB = FIXTURE_DIR / "pre.sqlite"
POST_DB = FIXTURE_DIR / "post.sqlite"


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


def _indexes(db, conn):
    names = list(db.CODEX_QUOTA_RECENT_READ_INDEXES)
    return {name: sql for name, sql in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='index' "
        f"AND name IN ({','.join('?' * len(names))})", names)}


def _rows(conn):
    tables = [name for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND sql NOT LIKE 'CREATE VIRTUAL TABLE%' ORDER BY name")]
    return {table: sorted(conn.execute(f'SELECT * FROM "{table}"'), key=repr)
            for table in tables}


def _fresh_indexes(db, tmp_path):
    conn = sqlite3.connect(tmp_path / "fresh.db")
    try:
        db._apply_cache_schema(conn)
        conn.commit()
        return _indexes(db, conn)
    finally:
        conn.close()


def test_pre_fixture_is_a_055_head_without_the_indexes(db, tmp_path):
    conn = sqlite3.connect(_copy(PRE_DB, tmp_path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 55
        assert _indexes(db, conn) == {}
        assert conn.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots WHERE source='codex'"
        ).fetchone()[0] >= 3
        assert conn.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots WHERE source='codex'"
            " AND unixepoch(resets_at_utc) IS NULL").fetchone()[0] == 1
    finally:
        conn.close()


def test_post_fixture_adds_exactly_the_fresh_indexes(db, tmp_path):
    pre = sqlite3.connect(_copy(PRE_DB, tmp_path))
    post_path = tmp_path / "post"
    post_path.mkdir()
    post = sqlite3.connect(_copy(POST_DB, post_path))
    try:
        assert post.execute("PRAGMA user_version").fetchone()[0] == 56
        assert _indexes(db, post) == _fresh_indexes(db, tmp_path)
        assert len(_indexes(db, post)) == 2
        pre_rows, post_rows = _rows(pre), _rows(post)
        added = set(post_rows["schema_migrations"]) - set(
            pre_rows["schema_migrations"])
        assert [row[0] for row in added] == [MIGRATION]
        pre_rows.pop("schema_migrations")
        post_rows.pop("schema_migrations")
        assert post_rows == pre_rows
    finally:
        pre.close()
        post.close()


def test_handler_builds_the_fresh_indexes_and_reruns_as_a_no_op(db, tmp_path):
    path = _copy(PRE_DB, tmp_path)
    conn = sqlite3.connect(path)
    try:
        before = _rows(conn)
        _handler(db)(conn)
        first = _indexes(db, conn)
        assert first == _fresh_indexes(db, tmp_path)
        assert _rows(conn) == before
        _handler(db)(conn)
        assert _indexes(db, conn) == first
        assert _rows(conn) == before
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_the_indexes_key_what_the_loader_reads(db, tmp_path):
    """The loader names the same two indexes, so a store carrying them takes
    the seek path and a store missing either keeps the single statement."""
    import _cctally_quota as quota

    assert tuple(quota._CODEX_QUOTA_RECENT_INDEXES) == tuple(
        db.CODEX_QUOTA_RECENT_READ_INDEXES)
    assert set(db.CODEX_QUOTA_RECENT_READ_INDEXES) <= set(
        quota._CODEX_QUOTA_READ_OBJECTS)
