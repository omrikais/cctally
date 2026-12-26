"""Upgrade and retry must preserve usage and retire pre-tier projections."""
from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from conftest import load_script

IDEMPOTENCY_COVERED = True
MIGRATION = "060_codex_service_tier"
FIXTURE_DIR = Path(__file__).parent / "fixtures/migrations/per-migration" / MIGRATION
PRE_DB = FIXTURE_DIR / "pre.sqlite"
POST_DB = FIXTURE_DIR / "post.sqlite"


def _triggers(conn):
    return dict(conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
        "AND instr(sql, 'service_tier') > 0"))


def test_upgrade_and_reupgrade_preserve_usage_and_invalidate_stale_cursor(tmp_path):
    load_script()
    import _cctally_db as db

    shutil.copyfile(PRE_DB, tmp_path / "cache.db")
    shutil.copyfile(POST_DB, tmp_path / "post.db")
    handler = next(m.handler for m in db._CACHE_MIGRATIONS if m.name == MIGRATION)
    with (closing(sqlite3.connect(tmp_path / "cache.db")) as conn,
          closing(sqlite3.connect(tmp_path / "post.db")) as post):
        assert conn.execute("PRAGMA user_version").fetchone() == (59,)
        assert post.execute("PRAGMA user_version").fetchone() == (60,)
        before = conn.execute("SELECT * FROM codex_session_entries").fetchall()
        assert before and db.accounting_feed_armed(conn)
        expected = [(*row, None) for row in before]
        assert post.execute("SELECT * FROM codex_session_entries").fetchall() == expected
        assert "codex_service_tier_pending" in dict(post.execute("SELECT * FROM cache_meta"))
        for _ in range(2):
            handler(conn)
            assert db.accounting_shape(conn) == db.ACCOUNTING_ALL_PROVIDERS
            assert not db.accounting_feed_armed(conn)
            assert "codex_service_tier_pending" in dict(conn.execute("SELECT * FROM cache_meta"))
            assert db.ACCOUNTING_CODEX_COMPLETION_KEY not in dict(
                conn.execute("SELECT key, value FROM cache_meta"))
            assert conn.execute("SELECT * FROM codex_session_entries").fetchall() == expected
            assert conn.execute(
                "SELECT last_byte_offset, last_total_tokens, last_service_tier, "
                "service_tier_state FROM codex_session_files").fetchall() == [(256, 100, None, 0)]
            assert _triggers(conn) == _triggers(post)
            assert "trg_codex_accounting_upd" in _triggers(conn)
            assert any(name.startswith("trg_rm_") for name in _triggers(conn))
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            conn.execute("UPDATE codex_session_files SET last_service_tier='fast', "
                         "service_tier_state=1")
            conn.commit()
