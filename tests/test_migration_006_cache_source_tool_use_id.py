"""`cache.db` migration 006 arms its own flag, never the shared one of
003, 004 and 005."""
import sqlite3
import sys
import pathlib


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
import _cctally_db as db


def _handler():
    for m in db._CACHE_MIGRATIONS:
        if m.name == "006_conversation_reingest_source_tool_use_id":
            return m.handler
    raise AssertionError(
        "006_conversation_reingest_source_tool_use_id not registered")


def test_handler_sets_distinct_flag_only():
    """The 006 handler sets the DISTINCT flag and must NOT set the shared 005
    flag (which would re-arm the kernel's human-fallback)."""
    conn = sqlite3.connect(":memory:")
    db._apply_cache_schema(conn)
    _handler()(conn)
    assert conn.execute(
        "SELECT value FROM cache_meta "
        "WHERE key='conversation_source_tool_use_reingest_pending'"
    ).fetchone() == ("1",)
    # the shared flag is NOT armed
    assert conn.execute(
        "SELECT value FROM cache_meta WHERE key='conversation_reingest_pending'"
    ).fetchone() is None
