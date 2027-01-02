"""Cache 066 adds one empty table and changes no row, also when it runs again."""
from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from conftest import load_script

IDEMPOTENCY_COVERED = True
MIGRATION = "066_transcript_source_state"
FIXTURE_DIR = Path(__file__).parent / "fixtures/migrations/per-migration" / MIGRATION


def test_upgrade_keeps_every_cost_and_can_run_again(tmp_path):
    """User failure: an upgrade that loses the costs of a deleted transcript,
    or that fails each time after it was stopped before its marker was
    written."""
    load_script()
    import _cctally_db as db

    def definition(conn):
        return conn.execute("SELECT sql FROM sqlite_master WHERE name = "
                            "'transcript_source_state'").fetchone()

    for stem in ("pre", "post"):
        shutil.copyfile(FIXTURE_DIR / f"{stem}.sqlite", tmp_path / stem)
    handler = next(m.handler for m in db._CACHE_MIGRATIONS if m.name == MIGRATION)
    with (closing(sqlite3.connect(tmp_path / "pre")) as conn,
          closing(sqlite3.connect(tmp_path / "post")) as post,
          closing(sqlite3.connect(":memory:")) as fresh):
        db._apply_cache_schema(fresh)
        assert conn.execute("PRAGMA user_version").fetchone() == (65,)
        assert post.execute("PRAGMA user_version").fetchone() == (66,)
        assert definition(conn) is None
        delivered = definition(post)
        assert delivered is not None and delivered == definition(fresh)
        before = sorted(conn.iterdump())
        assert sum("INTO \"session_entries\"" in line for line in before) == 2
        for _ in range(2):
            handler(conn)
            after = sorted(conn.iterdump())
            after.remove(delivered[0] + ";")
            assert after == before
