"""`cache.db` migration 018 and the title index of its compatibility tables.

018 only arms a flag, and on a build without FTS5 no title trigger may stay:
it would fire against the missing table and roll back an older version's
ingest.
"""
from __future__ import annotations

import sqlite3
import sys
import pathlib

import pytest
from _fts5_gate import require_fts5  # the ONE FTS5 capability gate (#630 S6)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
import _cctally_db as db   # noqa: E402

_FLAG = "conversation_title_fts_backfill_pending"


def _conn():
    c = sqlite3.connect(":memory:")
    db._apply_cache_schema(c)
    return c


def _migration_handler(name):
    for m in db._CACHE_MIGRATIONS:
        if m.name == name:
            return m.handler
    raise AssertionError(f"cache migration {name} not registered")


def _flag(conn, key=_FLAG):
    row = conn.execute("SELECT value FROM cache_meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _upsert_title(conn, sid, title):
    conn.execute(
        "INSERT INTO conversation_ai_titles"
        "(session_id,ai_title,source_path,byte_offset) VALUES(?,?,?,?) "
        "ON CONFLICT(session_id) DO UPDATE SET ai_title=excluded.ai_title",
        (sid, title, "a.jsonl", 0))


# --- I-2a: schema + migration registration --------------------------------

def test_apply_cache_schema_creates_title_fts():
    """Fresh installs get the external-content title FTS table from
    ``_apply_cache_schema`` (FTS5-available branch)."""
    c = _conn()
    require_fts5()
    cols = [r[1] for r in c.execute("PRAGMA table_info(conversation_title_fts)")]
    assert "ai_title" in cols


def test_018_registered_and_flag_only():
    """018 is flag-only for existing installs: arms the title-FTS backfill flag,
    no data table touched; the dispatcher central-stamps the marker."""
    c = _conn()
    assert _flag(c) is None
    _migration_handler("018_create_conversation_title_fts")(c)
    assert _flag(c) == "1"


def test_018_idempotent_rerun():
    c = _conn()
    h = _migration_handler("018_create_conversation_title_fts")
    h(c)
    h(c)  # must not raise
    assert _flag(c) == "1"


# --- title-FTS trigger sync ------------------------------------------------

def test_title_fts_triggers_sync_insert_update_delete():
    c = _conn()
    require_fts5()
    _upsert_title(c, "s1", "refactor the cache module")
    rows = c.execute(
        "SELECT rowid FROM conversation_title_fts "
        "WHERE conversation_title_fts MATCH 'refactor'").fetchall()
    assert len(rows) == 1
    # update path (AU trigger): the new term matches, the old does not
    _upsert_title(c, "s1", "rewrite the parser")
    assert c.execute(
        "SELECT count(*) FROM conversation_title_fts "
        "WHERE conversation_title_fts MATCH 'refactor'").fetchone()[0] == 0
    assert c.execute(
        "SELECT count(*) FROM conversation_title_fts "
        "WHERE conversation_title_fts MATCH 'parser'").fetchone()[0] == 1
    # delete path (AD trigger)
    c.execute("DELETE FROM conversation_ai_titles WHERE session_id='s1'")
    assert c.execute(
        "SELECT count(*) FROM conversation_title_fts "
        "WHERE conversation_title_fts MATCH 'parser'").fetchone()[0] == 0


# --- P1-6: FTS5-absent build must not roll back the ingest -----------------

def test_fts5_absent_title_upsert_does_not_roll_back(monkeypatch):
    """P1-6: on a build without FTS5, the title triggers are dropped (same
    envelope as the message FTS), so a ``conversation_ai_titles`` upsert succeeds
    instead of erroring on the missing fts5 module and rolling back the txn."""
    c = sqlite3.connect(":memory:")
    monkeypatch.setattr(db, "_fts5_available", lambda conn: False)
    db._apply_cache_schema(c)
    # No conversation_title_fts vtable on a no-FTS5 build.
    has_tfts = c.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type='table' AND name='conversation_title_fts'").fetchone()
    assert has_tfts is None
    # No title trigger may survive (it would fire against the missing vtable).
    trigs = [r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' "
        "AND name LIKE 'conv_title_fts_%'").fetchall()]
    assert trigs == []
    # The upsert must NOT raise / roll back.
    _upsert_title(c, "s1", "no fts here")
    got = c.execute(
        "SELECT ai_title FROM conversation_ai_titles WHERE session_id='s1'"
    ).fetchone()
    assert got and got[0] == "no fts here"
