"""Cache 064 adds two indexes and changes no row, also when it runs again."""
from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from conftest import load_script

IDEMPOTENCY_COVERED = True
MIGRATION = "064_codex_hook_probe_indexes"
FIXTURE_DIR = Path(__file__).parent / "fixtures/migrations/per-migration" / MIGRATION


def test_upgrade_keeps_every_row_and_can_run_again(tmp_path):
    """User failure: an upgrade that loses usage history, or that fails each
    time after it was stopped before its marker was written."""
    load_script()
    import _cctally_db as db

    indexes = (db.CODEX_UNOWNED_ENTRIES_INDEX, db.CODEX_BARRIER_OPEN_INDEX)

    def definitions(conn):
        return [sql for (sql,) in conn.execute(
            "SELECT sql FROM sqlite_master WHERE name IN (?, ?) "
            "ORDER BY name DESC", indexes)]

    for stem in ("pre", "post"):
        shutil.copyfile(FIXTURE_DIR / f"{stem}.sqlite", tmp_path / stem)
    handler = next(m.handler for m in db._CACHE_MIGRATIONS if m.name == MIGRATION)
    with (closing(sqlite3.connect(tmp_path / "pre")) as conn,
          closing(sqlite3.connect(tmp_path / "post")) as post,
          closing(sqlite3.connect(":memory:")) as fresh):
        db._apply_cache_schema(fresh)
        assert conn.execute("PRAGMA user_version").fetchone() == (63,)
        assert post.execute("PRAGMA user_version").fetchone() == (64,)
        assert definitions(conn) == []
        delivered = definitions(post)
        assert len(delivered) == 2 and delivered == definitions(fresh)
        before = sorted(conn.iterdump())
        for _ in range(2):
            handler(conn)
            assert definitions(conn) == delivered
            after = sorted(conn.iterdump())
            for sql in delivered:
                after.remove(sql + ";")
            assert after == before
