"""Regression coverage for cache migration 028 (conversation-store split)."""
from __future__ import annotations

import pathlib
import shutil
import sqlite3
import sys

import pytest

from conftest import load_script, redirect_paths


MIGRATION = "028_split_conversation_store"
PREDECESSOR = "027_codex_fork_preamble_rebuild"
FIXTURE_DIR = (
    pathlib.Path(__file__).resolve().parent
    / "fixtures" / "migrations" / "per-migration" / MIGRATION
)
PRE_DB = FIXTURE_DIR / "pre.sqlite"
POST_DB = FIXTURE_DIR / "post.sqlite"
IDEMPOTENCY_COVERED = True


def _handler(db):
    return next(item.handler for item in db._CACHE_MIGRATIONS if item.name == MIGRATION)


def _dump(path):
    conn = sqlite3.connect(path)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def test_cache_registry_028_is_contiguous_after_027():
    ns = load_script()
    names = [migration.name for migration in ns["_CACHE_MIGRATIONS"]]
    idx = names.index(MIGRATION)
    assert names[idx - 1:idx + 1] == [PREDECESSOR, MIGRATION]
    assert ns["_CACHE_MIGRATIONS"][idx].seq == 28


def _tables(conn):
    return {name for name, in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


@pytest.mark.parametrize("golden", [
    "025_codex_conversation_normalization", MIGRATION])
@pytest.mark.parametrize("pending", [
    "fts5_unavailable", "conversation_search_split_pending"])
def test_an_old_cache_keeps_its_transcripts_and_builds_nothing_from_them(
    tmp_path, monkeypatch, golden, pending,
):
    """The upgrade of a cache from before the store split drops the only copy
    of a deleted transcript, or first writes gigabytes of a search index and
    of normalized rows that it drops a moment later."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    db = sys.modules["_cctally_db"]
    cache = sys.modules["_cctally_cache"]
    core = sys.modules["_cctally_core"]
    core.CACHE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_DIR.parent / golden / "pre.sqlite", core.CACHE_DB_PATH)
    old = sqlite3.connect(core.CACHE_DB_PATH)
    wanted = {table: old.execute(f"SELECT * FROM {table}").fetchall()
              for table in ("conversation_messages",
                            "codex_conversation_events")}
    old.execute("INSERT OR REPLACE INTO cache_meta VALUES (?, '1')", (pending,))
    old.commit()
    old.close()

    def never(*_args, **_kwargs):
        raise AssertionError("work on tables that 028 takes away")

    command = db._fts_integrity.conversation_fts_command

    def watched(conn, table, what, *args, **kwargs):
        if what == "rebuild" and conn.execute(
                "SELECT 1 FROM conversation_messages").fetchone():
            never()
        return command(conn, table, what, *args, **kwargs)

    monkeypatch.setattr(db._fts_integrity, "conversation_fts_command", watched)
    monkeypatch.setattr(cache, "_replay_codex_normalization", never)

    conn = ns["open_cache_db"]()
    try:
        assert all(wanted.values())
        for table, rows in wanted.items():
            assert conn.execute(f"SELECT * FROM old_{table}").fetchall() == rows
            assert conn.execute(
                f"SELECT count(*) FROM {table}").fetchone() == (0,)
        applied = {name for name, in conn.execute(
            "SELECT name FROM schema_migrations")}
        assert {MIGRATION, "025_codex_conversation_normalization"} <= applied
        # The empty tables have their indexes, or every open looks for them.
        assert {name for name, in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND tbl_name='conversation_messages' AND sql IS NOT NULL")}
    finally:
        conn.close()
    assert not core.CONVERSATIONS_DB_PATH.exists()


def test_a_split_that_waits_for_its_lock_builds_nothing_either(
    tmp_path, monkeypatch,
):
    """While 028 waits for a Codex sync, every command writes the whole search
    index of tables that go away."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    db = sys.modules["_cctally_db"]
    core = sys.modules["_cctally_core"]
    core.CACHE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(PRE_DB, core.CACHE_DB_PATH)
    old = sqlite3.connect(core.CACHE_DB_PATH)
    old.execute("INSERT OR REPLACE INTO cache_meta VALUES "
                "('conversation_search_split_pending', '1')")
    old.commit()
    old.close()

    def waits(*_args, **_kwargs):
        raise db.MigrationGateNotMet("held")

    monkeypatch.setattr(db, "_acquire_cache_db_codex_provider_flock", waits)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_cache"](conn)
        assert conn.execute(
            "SELECT count(*) FROM conversation_messages").fetchone() == (1,)
    finally:
        conn.close()


def test_028_keeps_accounting_and_reclaims_what_nobody_needs(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    db = sys.modules["_cctally_db"]
    core = sys.modules["_cctally_core"]
    # The freed pages take several 50-page chunks, so the reclaim must
    # carry on past its first chunk and stop when a chunk frees nothing.
    monkeypatch.setattr(db, "_028_VACUUM_CHUNK_PAGES", 50)
    conn = sqlite3.connect(core.CACHE_DB_PATH)
    try:
        # cache.db is INCREMENTAL and WAL in production, so 028 must hand the
        # dropped transcript store's pages back to the file system there.
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("PRAGMA journal_mode=WAL")
        db._apply_cache_schema(conn)
        bulk_text = "transcript prose " * 120
        conn.execute(
            "INSERT INTO session_entries "
            "(source_path,line_offset,timestamp_utc,model) "
            "VALUES ('core.jsonl',0,'2026-07-20T00:00:00Z','model')"
        )
        # Rows that are derived, so 028 drops them.
        conn.executemany(
            "INSERT INTO codex_conversation_messages "
            "(conversation_key,source_root_key,source_path,line_offset,kind,"
            "record_family,text,content_digest,content_len) "
            "VALUES ('c','root','bulk.jsonl',?,'user','event_msg',?,'d',0)",
            [(offset, bulk_text) for offset in range(1, 301)],
        )
        conn.execute(
            "INSERT INTO codex_conversation_events "
            "(source_path,line_offset,source_root_key,record_type,payload_json) "
            "VALUES ('codex.jsonl',1,'root','turn_context',"
            "'{\"payload\":{\"model\":\"gpt-5.3-codex-spark\"}}')"
        )
        conn.execute(
            "INSERT INTO quota_window_snapshots "
            "(source,source_root_key,source_path,line_offset,captured_at_utc,"
            "observed_slot,logical_limit_key,window_minutes,used_percent,resets_at_utc) "
            "VALUES ('codex','root','codex.jsonl',2,'2026-07-20T00:00:00Z',"
            "'secondary','limit',10080,12,'2026-07-27T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO codex_conversation_events "
            "(source_path,line_offset,source_root_key,record_type,payload_json) "
            "VALUES ('/before-context.jsonl',2,'root-before','turn_context',"
            "'{\"payload\":{\"model\":\"gpt-5.3-codex-spark\"}}')"
        )
        conn.execute(
            "INSERT INTO codex_session_files "
            "(path,size_bytes,mtime_ns,last_byte_offset,last_ingested_at,"
            "last_model,source_root_key) VALUES "
            "('/before-context.jsonl',10,1,10,'2026-07-20T00:00:00Z',"
            "'gpt-5.3-codex-spark','root-before')"
        )
        conn.execute(
            "INSERT INTO quota_window_snapshots "
            "(source,source_root_key,source_path,line_offset,captured_at_utc,"
            "observed_slot,logical_limit_key,window_minutes,used_percent,resets_at_utc) "
            "VALUES ('codex','root-before','/before-context.jsonl',1,"
            "'2026-07-20T00:00:00Z','secondary','unscoped-before',10080,12,"
            "'2026-07-27T00:00:00Z')"
        )
        conn.commit()
        pages_before = conn.execute("PRAGMA page_count").fetchone()[0]
        _handler(db)(conn)
        # The kept rows would only move into the free pages, to be dropped
        # from there; whoever drops them reclaims everything.
        assert conn.execute("PRAGMA page_count").fetchone()[0] == pages_before
        assert conn.execute(
            "SELECT count(*) FROM old_codex_conversation_events"
        ).fetchone() == (2,)
        assert "old_conversation_messages" not in _tables(conn)
        conn.execute("DROP TABLE old_codex_conversation_events")
        conn.commit()
        assert db.reclaim_dropped_tables(conn)
        # #998: on CPython 3.11 a bare `PRAGMA incremental_vacuum` steps once
        # and frees a single page, so cache.db kept the dropped transcript
        # store's pages on its freelist and never shrank after 028.
        # A stop after the first chunk leaves free pages behind on a store
        # whose dropped transcript corpus spans more than one chunk.
        assert conn.execute("PRAGMA freelist_count").fetchone() == (0,)
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        pages_after = conn.execute("PRAGMA page_count").fetchone()[0]
        # Bytes, not pages, so the bound holds at any page size: the file
        # gives back at least half of the dropped prose.
        assert page_size * (pages_before - pages_after) >= (
            300 * len(bulk_text) // 2)
        assert conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='codex_physical_mutation_seq'"
        ).fetchone() == ("1",)
        assert conn.execute("SELECT COUNT(*) FROM session_entries").fetchone() == (1,)
        assert conn.execute(
            "SELECT observed_model FROM quota_window_snapshots "
            "WHERE source_path='codex.jsonl'"
        ).fetchone() == ("gpt-5.3-codex-spark",)
        assert conn.execute(
            "SELECT observed_model FROM quota_window_snapshots "
            "WHERE source_path='/before-context.jsonl'"
        ).fetchone() == (None,)
        observations = ns["_cctally_quota"].load_codex_quota_observations(
            cache_conn=conn,
            source_root_keys={"root-before"},
        )
        before = next(
            item for item in observations
            if item.source_path == "/before-context.jsonl"
        )
        assert before.identity.logical_limit_key == "unscoped-before"
        assert "conversation_messages" not in _tables(conn)
        first = list(conn.iterdump())
        _handler(db)(conn)
        assert list(conn.iterdump()) == first
    finally:
        conn.close()


def test_028_per_migration_goldens_pin_core_split():
    assert PRE_DB.exists() and POST_DB.exists()
    pre = sqlite3.connect(PRE_DB)
    post = sqlite3.connect(POST_DB)
    try:
        assert pre.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE name=?", (MIGRATION,)
        ).fetchone() == (0,)
        assert post.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE name=?", (MIGRATION,)
        ).fetchone() == (1,)
        assert "conversation_messages" not in _tables(post)
        for table in ("conversation_messages", "codex_conversation_events"):
            assert post.execute(f"SELECT * FROM old_{table}").fetchall() == (
                pre.execute(f"SELECT * FROM {table}").fetchall())
        assert post.execute(
            "SELECT 1 FROM sqlite_master WHERE name='session_entries'"
        ).fetchone() is not None
    finally:
        pre.close()
        post.close()


def test_028_handler_matches_committed_post_golden(tmp_path, monkeypatch):
    work = tmp_path / "cache.db"
    shutil.copy(PRE_DB, work)
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "runtime")
    db = sys.modules["_cctally_db"]
    conn = sqlite3.connect(work)
    try:
        _handler(db)(conn)
        db._stamp_applied(conn, MIGRATION, "2026-07-20T12:00:00Z")
    finally:
        conn.close()
    assert _dump(work) == _dump(POST_DB)
