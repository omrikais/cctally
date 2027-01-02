"""Issue #320: transcript storage is physically independent from cache.db."""

from __future__ import annotations

import datetime as dt
import json
import fcntl
import pathlib
import shutil
import sqlite3
import sys
import types


import _transcript_seed as seed
from conftest import (load_script, redirect_paths)


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _assistant_line(*, uuid: str, msg_id: str, request_id: str, text: str) -> str:
    return json.dumps({
        "type": "assistant",
        "uuid": uuid,
        "sessionId": "session-1",
        "requestId": request_id,
        "timestamp": "2026-07-20T00:00:00Z",
        "message": {
            "role": "assistant",
            "id": msg_id,
            "model": "claude-opus-4-7",
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    }) + "\n"


def test_conversation_paths_are_derived_from_app_dir(tmp_path, monkeypatch):
    ns = load_script()
    core = ns["_cctally_core"]
    data_dir = tmp_path / "split-data"
    monkeypatch.setenv("CCTALLY_DATA_DIR", str(data_dir))

    core._init_paths_from_env()

    assert core.CONVERSATIONS_DB_PATH == data_dir / "conversations.db"
    assert core.CONVERSATIONS_LOCK_PATH == data_dir / "conversations.db.lock"
    assert core.CONVERSATIONS_LOCK_CODEX_PATH == data_dir / "conversations.db.codex.lock"
    assert core.CONVERSATIONS_LOCK_MAINTENANCE_PATH == data_dir / "conversations.db.maintenance.lock"


def test_open_cache_db_never_opens_conversation_store(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    store = sys.modules["_cctally_store"]
    real_connect = store.sqlite3.connect
    conversation_path = ns["_cctally_core"].CONVERSATIONS_DB_PATH

    reached: list[str] = []

    def guarded_connect(database, *args, **kwargs):
        reached.append(str(database))
        if str(database) == str(conversation_path):
            raise AssertionError("core cache opener touched conversations.db")
        return real_connect(database, *args, **kwargs)

    # #630 S2: rebind the module name on the IMPORTING module. Every
    # store open — cache, conversations and stats alike — connects
    # through `_cctally_store`, so a rebind there is the whole
    # chokepoint, and `sqlite3.connect` itself is never mutated, so no
    # unrelated caller of the stdlib module sees this at all. The residual
    # is stated rather than implied: `_cctally_store.sqlite3` is shared by
    # every thread in this worker, so a concurrent STORE open inside the
    # window still reaches this trap. Narrower than patching
    # `sqlite3.connect`, not closure.
    _iso_sqlite3 = types.SimpleNamespace(**vars(store.sqlite3))
    _iso_sqlite3.connect = guarded_connect
    monkeypatch.setattr(store, "sqlite3", _iso_sqlite3)
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("SELECT 1").fetchone() == (1,)
    finally:
        conn.close()
    # This assertion is about a path NOT being opened, so a rebind that reaches
    # nothing would pass it vacuously — including when the cache opener really
    # does touch conversations.db.
    assert reached, (
        "the guarded connect never fired; the rebind missed the opener")


def test_core_sessions_panel_never_opens_conversation_store(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    cache = ns["open_cache_db"]()
    try:
        cache.execute(
            "INSERT INTO session_files "
            "(path,size_bytes,mtime_ns,last_byte_offset,last_ingested_at,"
            "session_id,project_path) VALUES "
            "('source.jsonl',100,1,100,'2026-07-20T00:00:00+00:00',"
            "'session-core','/project')"
        )
        cache.execute(
            "INSERT INTO session_entries "
            "(source_path,line_offset,timestamp_utc,model,input_tokens,output_tokens) "
            "VALUES ('source.jsonl',0,'2026-07-20T00:00:00+00:00',"
            "'claude-opus-4-7',10,5)"
        )
        cache.commit()
    finally:
        cache.close()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("core Sessions panel opened a transcript store")

    import _lib_transcript_store
    monkeypatch.setattr(_lib_transcript_store, "serving_index", forbidden)
    rows = ns["_tui_build_sessions"](
        dt.datetime(2026, 7, 21, tzinfo=dt.timezone.utc),
        skip_sync=True,
        use_session_cache=False,
    )
    assert [row.session_id for row in rows] == ["session-core"]
    assert rows[0].title is None


def test_core_refresh_survives_locked_then_missing_conversation_store(
    tmp_path, monkeypatch,
):
    """The decisive #320 gate: core refresh has no transcript dependency.
    Costs that stop, or change, while the conversations are being rebuilt."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    core = ns["_cctally_core"]
    import _lib_transcript_store as store

    projects = tmp_path / "data" / ".claude" / "projects" / "-tmp-project"
    projects.mkdir(parents=True)
    claude_source = projects / "session.jsonl"
    claude_source.write_text(
        _assistant_line(uuid="u1", msg_id="m1", request_id="r1", text="one")
    )

    codex_root = tmp_path / "codex-provider"
    rollout = codex_root / "sessions" / "2026" / "07" / "20" / "rollout.jsonl"
    rollout.parent.mkdir(parents=True)
    shutil.copyfile(
        REPO_ROOT / "tests" / "fixtures" / "codex-parity" / "v1" / "rollouts" / "modern-full.jsonl",
        rollout,
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_root))

    seed.index_transcripts("claude")
    seed.index_transcripts("codex")
    indexes = [store.serving_index(provider).path
               for provider in ("claude", "codex")]
    held, lock_fhs = [], []
    try:
        for path in (core.CONVERSATIONS_LOCK_PATH,
                     core.CONVERSATIONS_LOCK_CODEX_PATH,
                     core.CONVERSATIONS_LOCK_MAINTENANCE_PATH):
            fh = open(path, "a+")
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_fhs.append(fh)
        for path in indexes:
            held.append(sqlite3.connect(path))
            held[-1].execute("BEGIN EXCLUSIVE")

        cache = ns["open_cache_db"]()
        try:
            assert ns["sync_cache"](cache).files_processed == 1
            assert ns["sync_codex_cache"](cache).files_processed == 1
            assert cache.execute("SELECT COUNT(*) FROM session_entries").fetchone() == (1,)
            assert cache.execute(
                "SELECT COUNT(*) FROM codex_session_entries"
            ).fetchone() == (1,)
            assert cache.execute(
                "SELECT COUNT(*) FROM quota_window_snapshots"
            ).fetchone()[0] > 0
        finally:
            cache.close()
    finally:
        for conn in held:
            conn.rollback()
            conn.close()
        for fh in reversed(lock_fhs):
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()

    for path in indexes:
        for suffix in ("", "-wal", "-shm"):
            pathlib.Path(str(path) + suffix).unlink(missing_ok=True)
    claude_source.write_text(
        claude_source.read_text()
        + _assistant_line(uuid="u2", msg_id="m2", request_id="r2", text="two")
    )

    def accounting():
        cache = ns["open_cache_db"]()
        try:
            return [cache.execute(sql).fetchall() for sql in (
                "SELECT source_path,line_offset,timestamp_utc,model,"
                "input_tokens,output_tokens FROM session_entries "
                "ORDER BY source_path,line_offset",
                "SELECT source_path,line_offset,timestamp_utc,model,"
                "total_tokens FROM codex_session_entries "
                "ORDER BY source_path,line_offset",
                "SELECT source,source_root_key,source_path,line_offset,"
                "logical_limit_key,used_percent,resets_at_utc "
                "FROM quota_window_snapshots ORDER BY id")]
        finally:
            cache.close()

    cache = ns["open_cache_db"]()
    try:
        assert ns["sync_cache"](cache).files_processed == 1
    finally:
        cache.close()
    before = accounting()
    assert len(before[0]) == 2
    assert not any(path.exists() for path in indexes)

    seed.index_transcripts("claude")
    seed.index_transcripts("codex")
    for provider, table in (("claude", "conversation_messages"),
                            ("codex", "codex_conversation_messages")):
        conn = store.connect(store.serving_index(provider).path, "ro")
        try:
            assert conn.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0] > 0
        finally:
            conn.close()
    assert accounting() == before
