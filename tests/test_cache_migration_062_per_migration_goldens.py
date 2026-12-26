"""Per-migration goldens for cache 062 (#973 spec 5.3, C9).

An upgrade must create the empty occurrence store and arm the recovery
obligation in one transaction, writing no quota row, and re-running the
handler must keep the obligation it already armed, so an interrupted upgrade
cannot leave a store whose existing quota rows placement would treat as
unexplained.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from conftest import load_script

IDEMPOTENCY_COVERED = True
MIGRATION = "062_codex_quota_occurrences"
FIXTURE_DIR = Path(__file__).parent / "fixtures/migrations/per-migration" / MIGRATION
PRE_DB = FIXTURE_DIR / "pre.sqlite"
POST_DB = FIXTURE_DIR / "post.sqlite"
#: #973 A2-5: the compact occurrence store and the re-read debt.
NEW_TABLES = ("codex_quota_domains", "codex_quota_identities",
              "codex_quota_limit_keys", "codex_quota_segments",
              "codex_quota_file_identities", "codex_quota_occurrences",
              "codex_quota_placements", "codex_quota_dirty_domains",
              "codex_quota_reread_debt")


def _quota_rows(conn):
    return conn.execute(
        "SELECT * FROM quota_window_snapshots ORDER BY id").fetchall()


def _table_sql(conn, name):
    return conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE tbl_name = ? "
        "ORDER BY type, name", (name,)).fetchall()


def test_upgrade_arms_the_obligation_and_reruns_as_a_no_op(tmp_path):
    """Detects (install/upgrade): an upgrade that leaves pre-#973 quota rows
    without an armed recovery obligation (placement would then materialize
    over rows no occurrence explains), writes or deletes a quota row, shapes
    the store differently from a fresh one, or fails or re-arms on a second
    run after a crash before the stamp."""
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
        assert conn.execute("PRAGMA user_version").fetchone() == (61,)
        assert post.execute("PRAGMA user_version").fetchone() == (62,)
        for table in NEW_TABLES:
            assert _table_sql(conn, table) == []
        before = _quota_rows(conn)
        assert len(before) == 2
        assert _quota_rows(post) == before
        armed = json.loads(post.execute(
            "SELECT value FROM cache_meta WHERE key = ?",
            (db.CODEX_QUOTA_OBLIGATION_KEY,)).fetchone()[0])
        assert armed["reason"] == "upgrade"
        first = None
        for _ in range(2):
            handler(conn)
            for table in NEW_TABLES:
                assert _table_sql(conn, table) == _table_sql(post, table)
                assert _table_sql(conn, table) == _table_sql(fresh, table)
                assert conn.execute(
                    f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
            value = conn.execute(
                "SELECT value FROM cache_meta WHERE key = ?",
                (db.CODEX_QUOTA_OBLIGATION_KEY,)).fetchone()
            assert value is not None and json.loads(value[0])["reason"] == "upgrade"
            if first is None:
                first = value
            assert value == first, "a re-run must keep the armed obligation"
            assert _quota_rows(conn) == before
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
