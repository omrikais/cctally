"""#177 S6: `cache.db` migration 010, and the prompts facet of the search."""
import sqlite3
import sys
import pathlib

from _fts5_gate import require_fts5  # the ONE FTS5 capability gate (#630 S6)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
import _cctally_db as db


# === migration 010: flag-only ===

def test_migration_010_is_flag_only():
    c = sqlite3.connect(":memory:")
    db._apply_cache_schema(c)
    before = c.execute("SELECT name, sql FROM sqlite_master").fetchall()
    # invoke the handler by registry lookup (matches the dispatcher's call shape)
    handler = next(m.handler for m in db._CACHE_MIGRATIONS
                   if m.name == "010_conversation_search_split")
    handler(c)
    assert c.execute(
        "SELECT value FROM cache_meta WHERE key='conversation_search_split_pending'"
    ).fetchone() == ("1",)
    assert c.execute("SELECT name, sql FROM sqlite_master").fetchall() == before


def test_migration_010_registered_after_009():
    names = [m.name for m in db._CACHE_MIGRATIONS]
    assert "010_conversation_search_split" in names
    assert names.index("010_conversation_search_split") > names.index(
        "009_conversation_media_reingest")


# === #186: command-marker rows excluded from the prompts facet ===
#
# A `<local-command-stdout>` echo ingested via the REAL parser is stored
# entry_type='meta' so a kind='prompts' search (entry_type='human'
# filter) returns the real prompt but NEVER the command echo.

import _lib_conversation_query as cq
from _transcript_store import (  # noqa: F401 -- fixtures
    _loaded, new_store, store_conn, stores)


def test_command_marker_excluded_from_prompts_facet():
    require_fts5()
    c = store_conn()
    # a command echo + a REAL prompt sharing the distinctive word "needle"
    c.record(session_id="s1", uuid="u-echo", content=(
        "<local-command-stdout>needle output</local-command-stdout>"))
    c.record(session_id="s1", uuid="u-real",
             content="find the needle in the haystack")
    out = cq.search_conversations(c, "needle", kind="prompts")
    assert [h["uuid"] for h in out["hits"]] == ["u-real"], (
        "the command echo is META — never a prompt hit")
