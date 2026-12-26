"""Per-migration goldens for cache 061 (#1193 spec 4.6, test 12).

An upgrade must append the torn-read deferral marker as a NULL column without
moving any Claude cursor or usage row, and re-running the handler must be a
no-op, so an interrupted upgrade cannot rewrite the committed cursor a later
deferral fences against.
"""
from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from conftest import load_script

IDEMPOTENCY_COVERED = True
MIGRATION = "061_claude_deferred_incarnation"
FIXTURE_DIR = Path(__file__).parent / "fixtures/migrations/per-migration" / MIGRATION
PRE_DB = FIXTURE_DIR / "pre.sqlite"
POST_DB = FIXTURE_DIR / "post.sqlite"


def _columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _all_rows(conn):
    tables = [name for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' AND name != 'schema_migrations' "
        "AND sql NOT LIKE 'CREATE VIRTUAL TABLE%'")]
    out = {}
    for table in tables:
        cols = [c for c in _columns(conn, table) if c != "deferred_incarnation"]
        if not cols:
            continue
        out[table] = sorted(conn.execute(
            f"SELECT {', '.join(cols)} FROM {table}").fetchall(), key=repr)
    return out


def test_upgrade_appends_a_null_marker_and_reruns_as_a_no_op(tmp_path):
    """Detects (install/upgrade): an upgrade that backfills a marker, moves a
    Claude cursor or usage row, places the column differently from a fresh
    store, or fails on a second run after a crash before the stamp."""
    load_script()
    import _cctally_db as db

    shutil.copyfile(PRE_DB, tmp_path / "cache.db")
    shutil.copyfile(POST_DB, tmp_path / "post.db")
    handler = next(m.handler for m in db._CACHE_MIGRATIONS if m.name == MIGRATION)
    fresh = sqlite3.connect(tmp_path / "fresh.db")
    with (closing(sqlite3.connect(tmp_path / "cache.db")) as conn,
          closing(sqlite3.connect(tmp_path / "post.db")) as post,
          closing(fresh)):
        db._apply_cache_schema(fresh)
        assert conn.execute("PRAGMA user_version").fetchone() == (60,)
        assert post.execute("PRAGMA user_version").fetchone() == (61,)
        assert "deferred_incarnation" not in _columns(conn, "session_files")
        before = _all_rows(conn)
        assert before["session_files"] and before["session_entries"]
        assert _columns(post, "session_files")[-1] == "deferred_incarnation"
        assert post.execute(
            "SELECT COUNT(*) FROM session_files "
            "WHERE deferred_incarnation IS NOT NULL").fetchone() == (0,)
        assert _all_rows(post) == before
        for _ in range(2):
            handler(conn)
            assert (list(conn.execute("PRAGMA table_info(session_files)"))
                    == list(post.execute("PRAGMA table_info(session_files)")))
            assert (_columns(conn, "session_files")
                    == _columns(fresh, "session_files"))
            assert conn.execute(
                "SELECT COUNT(*) FROM session_files "
                "WHERE deferred_incarnation IS NOT NULL").fetchone() == (0,)
            assert _all_rows(conn) == before
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
