"""`cache.db` migration 017 arms its own flag, never the shared one of
003, 004 and 005."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
from _script_loader import load_script_module  # the ONE cctally loader (#630 S6)


BIN_DIR = Path(__file__).resolve().parent.parent / "bin"

_MIGRATION = "017_arm_nested_agent_reingest"
_FLAG = "conversation_reingest_nested_agent_pending"
_SHARED_FLAG = "conversation_reingest_pending"


@pytest.fixture(scope="module")
def cctally_module():
    """Load bin/cctally once per module (registers the cache migrations)."""
    if str(BIN_DIR) not in sys.path:
        sys.path.insert(0, str(BIN_DIR))
    mod = load_script_module()
    return mod


def _handler(cctally_module):
    for m in cctally_module._CACHE_MIGRATIONS:
        if m.name == _MIGRATION:
            return m.handler
    raise AssertionError(f"cache migration {_MIGRATION} not registered")


def _flag(conn, key) -> "str | None":
    row = conn.execute(
        "SELECT value FROM cache_meta WHERE key=?", (key,)
    ).fetchone()
    return row[0] if row else None


def _fresh_cache_db(cctally_module, path):
    db = sys.modules["_cctally_db"]
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    db._apply_cache_schema(conn)
    return conn


def test_017_registered_and_contiguous(cctally_module):
    """017 is registered at its contiguous position in the cache registry (its
    ``017`` numeric prefix matches its 1-based index), so the import-time
    contiguity assertion held. (017 was the registry head when it landed; #217 S2
    appended 018, so this no longer asserts 017 is *last* — only that it sits at
    index 17.)"""
    names = [m.name for m in cctally_module._CACHE_MIGRATIONS]
    assert _MIGRATION in names
    assert names.index(_MIGRATION) + 1 == 17, "017 must sit at registry index 17"


def test_017_arms_nested_agent_reingest_flag(cctally_module, tmp_path):
    """The handler arms the DISTINCT nested-agent reingest flag and does NOT touch
    the shared conversation_reingest_pending flag."""
    conn = _fresh_cache_db(cctally_module, tmp_path / "cache.db")
    try:
        assert _flag(conn, _FLAG) is None
        assert _flag(conn, _SHARED_FLAG) is None

        _handler(cctally_module)(conn)

        assert _flag(conn, _FLAG) == "1", "handler must arm the distinct flag"
        assert _flag(conn, _SHARED_FLAG) is None, \
            "handler must NOT re-arm the shared conversation_reingest_pending flag"
    finally:
        conn.close()


def test_017_handler_idempotent_on_rerun(cctally_module, tmp_path):
    """A second handler run must not raise and leaves the flag set to '1'."""
    conn = _fresh_cache_db(cctally_module, tmp_path / "cache.db")
    try:
        handler = _handler(cctally_module)
        handler(conn)
        handler(conn)
        assert _flag(conn, _FLAG) == "1"
    finally:
        conn.close()
