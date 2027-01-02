"""The `conversations.db` of the versions before #945, for tests of the way out
of it.

No code of those versions runs here. The schema is the last one they had, in
`OLD_STORES/latest.sqlite`, and `read` writes the rows that they wrote for a
transcript. `OLD_STORES/before-NNN.sqlite` are stores as migration NNN of the
old registry found them. Nothing can build these files again.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
from pathlib import Path

OLD_STORES = Path(__file__).parent / "fixtures" / "transcripts" / "old-stores"

_MESSAGE = (
    "session_id", "uuid", "parent_uuid", "timestamp_utc", "entry_type", "text",
    "blocks_json", "model", "msg_id", "req_id", "cwd", "git_branch",
    "is_sidechain", "source_tool_use_id", "stop_reason", "attribution_skill",
    "attribution_plugin", "search_tool", "search_thinking")
_EVENT = (
    "source_path", "line_offset", "source_root_key", "conversation_key",
    "native_thread_id", "root_thread_id", "parent_thread_id", "timestamp_utc",
    "record_type", "event_type", "turn_id", "call_id", "payload_json")
_CODEX_MESSAGE = (
    "conversation_key", "source_root_key", "source_path", "line_offset",
    "timestamp_utc", "turn_id", "call_id", "kind", "event_type",
    "record_family", "model", "text", "content_digest", "content_len",
    "detail_json", "search_tool", "search_thinking")


@contextlib.contextmanager
def old_store(path: Path):
    """The old store at ``path``, made when there is none."""
    path = Path(path)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(OLD_STORES / "latest.sqlite", path)
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("DELETE FROM conversation_source_files")
            conn.execute("DELETE FROM codex_conversation_source_files")
            conn.commit()
    with contextlib.closing(sqlite3.connect(path)) as conn:
        yield conn
        conn.commit()


def read(path: Path, provider: str) -> None:
    """Read every transcript of ``provider`` on from where the old store at
    ``path`` stands, as its version did under the login of now."""
    import _lib_transcript_sources as sources
    with old_store(path) as conn:
        for source in sources.adapter(provider).discover().sources:
            _READ[provider](conn, source)


def _insert(conn, table, names, rows) -> None:
    conn.executemany(
        f"INSERT OR IGNORE INTO {table} ({', '.join(names)}) "
        f"VALUES ({', '.join('?' * len(names))})", rows)


def _set_cursor(conn, table, source, stat, end, **values) -> None:
    row = {"path": source.path, "size_bytes": stat.st_size,
           "mtime_ns": stat.st_mtime_ns, "last_byte_offset": end,
           "last_ingested_at": dt.datetime.now(dt.timezone.utc).isoformat(),
           "device_id": stat.st_dev, "inode": stat.st_ino,
           "source_ctime_ns": stat.st_ctime_ns, **values}
    conn.execute(f"DELETE FROM {table} WHERE path = ?", (source.path,))
    _insert(conn, table, tuple(row), [tuple(row.values())])


def _read_claude(conn, source) -> None:
    import _cctally_core
    import _lib_conversation as parsing
    account = _cctally_core._resolve_active_claude_identity()["account_key"]
    data = Path(source.place).read_bytes()
    known = conn.execute(
        "SELECT last_byte_offset, source_incarnation_id "
        "FROM conversation_source_files WHERE path = ?",
        (source.path,)).fetchone()
    at, incarnation = known or (0, parsing.new_source_incarnation_id())
    rows, stamps = [], []
    while (end := data.find(b"\n", at) + 1):
        raw, offset, at = data[at:end], at, end
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        title = parsing.parse_ai_title(record, offset)
        if title is not None:
            conn.execute(
                "INSERT OR REPLACE INTO conversation_ai_titles "
                "(session_id, ai_title, source_path, byte_offset) "
                "VALUES (?, ?, ?, ?)",
                (title.session_id, title.ai_title, source.path, offset))
        message = parsing.parse_message_row(record, offset)
        if message is not None:
            rows.append((source.path, offset, account, *(
                getattr(message, name) for name in _MESSAGE)))
            stamps.append((source.path, incarnation, offset,
                           parsing.record_sha256(
                               parsing.strip_record_terminator(raw)), account))
    _insert(conn, "conversation_messages",
            ("source_path", "byte_offset", "account_key", *_MESSAGE), rows)
    _insert(conn, "claude_conversation_account_stamps",
            ("canonical_source_path", "source_incarnation_id", "byte_offset",
             "record_sha256", "account_key"), stamps)
    _set_cursor(conn, "conversation_source_files", source,
                os.stat(source.place), at, source_incarnation_id=incarnation,
                committed_prefix_sha256=hashlib.sha256(data[:at]).hexdigest())


def _read_codex(conn, source) -> None:
    import _cctally_cache
    import _lib_codex_conversation as normal
    import _lib_jsonl
    if conn.execute("SELECT 1 FROM codex_conversation_source_files "
                    "WHERE path = ?", (source.path,)).fetchone():
        raise NotImplementedError("a rollout is read once")
    account = _cctally_cache._resolve_codex_account_for_root(
        Path(source.home)).account_key
    with open(source.place, "rb") as fh:
        events = [one.event for one in
                  _lib_jsonl._iter_codex_fused_records_with_offsets(
                      fh, source.path,
                      source_root_key=source.source_root_key)]
        end = fh.tell()
    _insert(conn, "codex_conversation_events", (*_EVENT, "account_key"), [
        (*(getattr(event, name) for name in _EVENT), account)
        for event in events])
    messages = normal.normalize_codex_events(
        events, initial=normal.CodexStickyState()).rows
    _insert(conn, "codex_conversation_messages",
            (*_CODEX_MESSAGE, "account_key"), [
        (*(getattr(row, name) for name in _CODEX_MESSAGE), account)
        for row in messages])
    _set_cursor(conn, "codex_conversation_source_files", source,
                os.stat(source.place), end, source_root_key=source.source_root_key)


_READ = {"claude": _read_claude, "codex": _read_codex}
