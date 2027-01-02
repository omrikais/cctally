"""#302 Task 5 — the browse rail reads what the owner derived, never the
messages (the whole point of storing it)."""
import re

import pytest

import _lib_conversation_query as cq
from _transcript_store import (  # noqa: F401 -- fixtures
    _loaded, new_store, store_conn, stores)

_MODEL = "claude-opus-4-8"


def test_authoritative_rail_issues_no_conversation_messages_sql():
    """Machine-safety failure detected: a list request that reads every record
    of the listed conversations instead of what was derived from them."""
    c = store_conn()
    c.message(session_id="s1", uuid="h1", entry_type="human", text="hi",
              timestamp_utc="2026-06-01T00:00:00Z", cwd="/home/u/proj",
              git_branch="main")
    c.message(session_id="s1", uuid="a1", entry_type="assistant", text="hello",
              timestamp_utc="2026-06-01T00:00:05Z", model=_MODEL, msg_id="m1",
              req_id="r1")
    c.message(session_id="s2", uuid="h2", source_path="b.jsonl",
              entry_type="human", text="budget?", cwd="/home/u/other",
              timestamp_utc="2026-06-04T00:00:00Z", git_branch="dev")
    c.title("s2", "T", "b.jsonl")
    reader, asked = c.reader, []
    execute = reader.execute
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(reader, "execute", lambda sql, args=(): (
            asked.append(sql), execute(sql, args))[1])
        res = cq.list_conversations(reader, limit=50)
    assert asked
    assert not [sql for sql in asked
                if re.search(r"\b(conversation_messages|record)\b", sql)]
    by_id = {row["session_id"]: row for row in res["conversations"]}
    assert by_id["s2"]["title"] == "T"
    assert by_id["s1"]["models"] == [_MODEL]
    assert by_id["s1"]["git_branch"] == "main"
