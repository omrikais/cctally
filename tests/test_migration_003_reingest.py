"""#164 Task A4: the flag-only `cache.db` migration
``003_conversation_reingest_tool_ids``."""
import sqlite3
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
import _cctally_db as db


def test_handler_is_flag_only_does_not_clear():
    """The 003 handler ONLY sets the flag — it must NOT touch
    conversation_messages."""
    conn = sqlite3.connect(":memory:")
    db._apply_cache_schema(conn)
    # an existing id-less row (pre-feature shape)
    conn.execute(
        "INSERT INTO conversation_messages "
        "(session_id,uuid,source_path,byte_offset,timestamp_utc,entry_type,"
        " text,blocks_json,is_sidechain) "
        "VALUES('s1','a1','a.jsonl',0,'t','assistant','',"
        "'[{\"kind\":\"tool_use\",\"name\":\"Read\",\"input_summary\":\"{}\"}]',0)")
    conn.commit()

    handler = None
    for m in db._CACHE_MIGRATIONS:
        if m.name == "003_conversation_reingest_tool_ids":
            handler = m.handler
            break
    assert handler is not None, "003_conversation_reingest_tool_ids not registered"
    handler(conn)

    # flag set, table UNCHANGED (the handler does not clear).
    assert conn.execute(
        "SELECT value FROM cache_meta WHERE key='conversation_reingest_pending'"
    ).fetchone() == ("1",)
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_messages"
    ).fetchone()[0] == 1
