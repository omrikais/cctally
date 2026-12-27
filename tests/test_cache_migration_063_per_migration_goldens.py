"""Cache 063 must preserve quota and ledger rows, including on retry."""
from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from conftest import load_script

IDEMPOTENCY_COVERED = True
MIGRATION = "063_codex_capture_exceptions"
FIXTURE_DIR = Path(__file__).parent / "fixtures/migrations/per-migration" / MIGRATION


def _definition(conn):
    return conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' "
        "AND name='idx_qws_codex_capture_exceptions'").fetchone()


def test_upgrade_preserves_history_and_retries_before_stamp(tmp_path):
    load_script()
    import _cctally_db as db
    import _cctally_quota as quota

    for stem in ("pre", "post"):
        shutil.copyfile(FIXTURE_DIR / f"{stem}.sqlite", tmp_path / stem)
    handler = next(m.handler for m in db._CACHE_MIGRATIONS if m.name == MIGRATION)
    with (closing(sqlite3.connect(tmp_path / "pre")) as conn,
          closing(sqlite3.connect(tmp_path / "post")) as post,
          closing(sqlite3.connect(":memory:")) as fresh):
        db._apply_cache_schema(fresh)
        assert conn.execute("PRAGMA user_version").fetchone() == (62,)
        assert post.execute("PRAGMA user_version").fetchone() == (63,)
        assert _definition(conn) is None
        assert _definition(post) and _definition(post) == _definition(fresh)
        before = sorted(conn.iterdump())
        for _ in range(2):
            handler(conn)
            assert _definition(conn) == _definition(post)
            after = sorted(conn.iterdump())
            after.remove(_definition(conn)[0] + ";")
            assert after == before
        # Exercise the forced partial-index query over pre-upgrade evidence.
        prefix = ("r" * 32, "limit-primary", "primary", 300)
        spans = conn.execute(
            quota._CODEX_PREFIX_ANCHOR_EXTREMA_SQL
            + db.CODEX_CAPTURE_EXCEPTIONS_INDEX
            + quota._CODEX_PREFIX_CAPTURE_PROBE_SQL, prefix).fetchall()
        assert [row[3] for row in spans] == [1]
