"""The transcript index file: what it accepts, what a search finds, which file
a reader gets and how far its write-ahead log may grow."""
from __future__ import annotations

import hashlib
import sqlite3

import pytest

from _old_conversation_store import old_store
from conftest import load_script, redirect_paths


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode()).digest()


@pytest.fixture
def ns(monkeypatch, tmp_path):
    loaded = load_script()
    redirect_paths(loaded, monkeypatch, tmp_path)
    return loaded


@pytest.fixture
def store(ns):
    import _lib_transcript_store
    return _lib_transcript_store


@pytest.fixture
def index(store):
    """A new Claude index with one registered file: (conn, file id, ref)."""
    ref = store.create_index("claude", reason="first install",
                             accounting_mark=None)
    conn = store.open_index(ref, mode="rw")
    file_id = _file(store, conn, "/p/a.jsonl")
    yield conn, file_id, ref
    conn.close()


def _file(store, conn, path, **facts):
    with store.transaction(conn):
        return store.register_file(conn, store.FileCursor(path=path, **facts))


def _row(store, offset, text="", **values):
    values = {"conversation_key": "s1", "kind": "human", "uuid": f"u{offset}",
              "timestamp_utc": "2026-07-01T00:00:00Z", **values}
    return store.RecordRow(
        offset=offset, length=10, record_sha256=_digest(f"{offset}{text}"),
        text=text, **values)


def _add(store, conn, file_id, rows, path="/p/a.jsonl", **facts):
    with store.transaction(conn):
        store.add_records(conn, file_id, rows, store.FileCursor(
            path=path, committed_offset=100, **facts))


# --- today's columns ---------------------------------------------------------

_TEXT = {
    "conversation_messages": {
        "text", "blocks_json", "search_tool", "search_thinking"},
    "codex_conversation_messages": {
        "text", "detail_json", "search_tool", "search_thinking"},
    "codex_conversation_events": {"payload_json"},
}
_UUID = "0198aaaa-0000-7000-8000-00000000000f"
_MESSAGE = {
    "session_id": "s1", "uuid": _UUID, "parent_uuid": None,
    "source_path": "/p/a.jsonl", "byte_offset": 7,
    "timestamp_utc": "2026-07-01T00:00:00.123Z", "entry_type": "assistant",
    "text": "t", "blocks_json": "[]", "model": "m", "msg_id": "msg_1",
    "req_id": "req_1", "cwd": "/w", "git_branch": "main", "is_sidechain": 1,
    "source_tool_use_id": "tu_1", "stop_reason": "end_turn",
    "attribution_skill": "k", "attribution_plugin": "p", "search_tool": "",
    "search_thinking": "", "account_key": "acc",
}
_CODEX = {
    "conversation_key": "v1.k", "source_root_key": "a" * 32,
    "source_path": "/r/a.jsonl", "line_offset": 9,
    "timestamp_utc": "2026-07-01T00:00:00Z", "turn_id": "turn-1",
    "call_id": "call-1", "kind": "tool_call", "event_type": "function_call",
    "record_family": "response_item", "model": "m", "text": "t",
    "content_digest": "0f" * 16, "content_len": 5, "detail_json": '{"a":1}',
    "search_tool": "", "search_thinking": "", "account_key": "acc",
}
_EVENT = {
    "source_path": "/r/a.jsonl", "line_offset": 9, "source_root_key": "a" * 32,
    "conversation_key": "v1.k", "native_thread_id": "n",
    "root_thread_id": "r", "parent_thread_id": None,
    "timestamp_utc": "2026-07-01T00:00:00Z", "record_type": "response_item",
    "event_type": "function_call", "turn_id": None, "call_id": None,
    "payload_json": "{}", "account_key": "acc",
}
_SPARSE = dict.fromkeys((
    "session_id", "timestamp_utc", "model", "msg_id", "req_id", "cwd",
    "git_branch", "source_tool_use_id", "stop_reason", "attribution_skill",
    "attribution_plugin", "account_key"))


def _today(ns, table, rows):
    """The rows as today's table gives them, without its text columns."""
    with old_store(ns["_cctally_core"].CONVERSATIONS_DB_PATH) as conn:
        for row in rows:
            conn.execute(
                f"INSERT INTO {table} ({','.join(row)}) "
                f"VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        names = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")
                 if r[1] not in _TEXT[table]]
        return names, conn.execute(
            f"SELECT {','.join(names)} FROM {table} ORDER BY id").fetchall()


@pytest.mark.parametrize("table,rows", [
    ("conversation_messages", [
        _MESSAGE,
        # An id that is no canonical UUID, and nothing that may be missing.
        {**_MESSAGE, **_SPARSE, "uuid": "u-2", "parent_uuid": _UUID.upper(),
         "byte_offset": 30, "entry_type": "human", "is_sidechain": 0}]),
    ("codex_conversation_messages", [
        _CODEX,
        {**_CODEX, "line_offset": 30, "timestamp_utc": None, "turn_id": None,
         "call_id": None, "event_type": None, "model": None,
         "record_family": "event_msg", "account_key": None}]),
    ("codex_conversation_events", [
        _EVENT,
        {**_EVENT, "line_offset": 30, "conversation_key": None,
         "native_thread_id": None, "root_thread_id": None,
         "timestamp_utc": None, "record_type": None, "event_type": None,
         "account_key": None},
        {**_EVENT, "line_offset": 60, "turn_id": "turn-1",
         "call_id": "call-1", "parent_thread_id": "p"}]),
])
def test_a_view_gives_what_todays_table_gives(ns, store, table, rows):
    """A list, filter or account scope that answers differently because a
    column is missing, renamed or of another type."""
    names, expected = _today(ns, table, rows)
    provider = "claude" if table == "conversation_messages" else "codex"
    path = rows[0]["source_path"]
    conn = store.open_index(store.create_index(
        provider, reason="first install", accounting_mark=None), mode="rw")
    try:
        root = {"source_root_key": rows[0].get("source_root_key")}
        file_id = _file(store, conn, path, **root)
        records = []
        for row in rows:
            row = {k: v for k, v in row.items()
                   if k not in ("source_path", "source_root_key")}
            offset = row.pop("byte_offset", None) or row.pop("line_offset")
            if table == "conversation_messages":
                row["conversation_key"] = row.pop("session_id")
                row["kind"] = row.pop("entry_type")
                row.pop("blocks_json")
            elif table == "codex_conversation_messages":
                row["record_type"] = row.pop("record_family")
                row.pop("detail_json")
            else:
                row["event_turn_id"] = row.pop("turn_id")
                row["event_call_id"] = row.pop("call_id")
                row.pop("payload_json")
            records.append(store.RecordRow(
                offset=offset, length=5, record_sha256=_digest(str(offset)),
                **row))
        _add(store, conn, file_id, records, path, **root)
        assert [r[1] for r in conn.execute(f"PRAGMA table_info({table})")
                if r[1] not in ("conversation_no", "uuid_key")] == names
        assert conn.execute(
            f"SELECT {','.join(names)} FROM {table} ORDER BY id"
        ).fetchall() == expected
    finally:
        conn.close()


# --- records and postings ----------------------------------------------------

def _hits(conn, word):
    return [r[0] for r in conn.execute(
        "SELECT r.offset FROM fts JOIN record r ON r.id = fts.rowid "
        "WHERE fts MATCH ? ORDER BY r.id", (word,))]


def test_a_record_read_twice_fails_the_batch(store, index):
    """A message shown twice after an interrupted fill repeats a batch."""
    conn, file_id, _ref = index
    _add(store, conn, file_id, [_row(store, 1, "walrus")])
    with pytest.raises(sqlite3.IntegrityError):
        _add(store, conn, file_id, [_row(store, 2, "otter"),
                                    _row(store, 1, "walrus")])
    assert _hits(conn, "walrus") == [1]
    assert _hits(conn, "otter") == []


def test_a_removed_record_is_gone_from_search_and_its_id_is_not_reused(
        store, index):
    """A search hit that opens another message than the one it found."""
    conn, file_id, _ref = index
    _add(store, conn, file_id, [_row(store, 1, "heron"),
                                _row(store, 2, "walrus")])
    record_id = conn.execute("SELECT MAX(id) FROM record").fetchone()[0]
    with store.transaction(conn):
        dead = store.remove_records(conn, [record_id])
    assert dead == len("walrus")
    assert conn.execute("SELECT rowid FROM fts WHERE fts MATCH 'walrus'"
                        ).fetchall() == [(record_id,)]
    assert _hits(conn, "walrus") == []
    assert store.dead_share(conn) == (len("walrus"), len("heronwalrus"))
    _add(store, conn, file_id, [_row(store, 2, "otter")])
    assert _hits(conn, "walrus") == []
    assert _hits(conn, "otter") == [2]


def test_records_outside_a_transaction_are_refused(store, index):
    """Records without their cursor after a crash between two commits."""
    conn, file_id, _ref = index
    with pytest.raises(sqlite3.ProgrammingError):
        store.add_records(conn, file_id, [_row(store, 1)],
                          store.FileCursor(path="/p/a.jsonl"))


def test_new_records_leave_their_conversation_to_be_derived(store, index):
    """A list that keeps the old title and count after a crash between the
    records and their derivation."""
    conn, file_id, _ref = index
    _add(store, conn, file_id, [_row(store, 1)])
    with store.transaction(conn):
        conn.execute("UPDATE conversation SET derive_pending = 0")
    _add(store, conn, file_id, [_row(store, 2)])
    assert conn.execute("SELECT key, derive_pending FROM conversation"
                        ).fetchall() == [("s1", 1)]


def test_a_batch_of_many_files_writes_one_segment(store, index):
    """Runaway writes: a fill over thousands of small files that merges its
    search index again and again, because every file started a segment."""
    conn, _file_id, _ref = index
    files = [_file(store, conn, f"/p/{n}.jsonl") for n in range(40)]
    with store.transaction(conn):
        for n, file_id in enumerate(files):
            store.add_records(
                conn, file_id,
                [_row(store, i, f"word{n} other{i}", model=f"m{n}",
                      conversation_key=f"s{n}") for i in range(5)],
                store.FileCursor(path=f"/p/{n}.jsonl", committed_offset=9))
    assert store.segment_count(conn) == 1


def test_the_turn_key_index_serves_the_turn_lookup(store, index):
    """A live tail that reads every message of a large history for each turn
    whose cost changed."""
    conn, file_id, _ref = index
    _add(store, conn, file_id, [_row(store, 1, msg_id="m", req_id="r")])
    store.build_turn_key_index(conn)
    store.build_turn_key_index(conn)
    plan = " ".join(str(r) for r in conn.execute(
        "EXPLAIN QUERY PLAN SELECT session_id FROM conversation_messages "
        "WHERE msg_id = 'm' AND req_id = 'r'"))
    assert "msg_id=? AND req_id=?" in plan


# --- anchors -----------------------------------------------------------------

def test_an_anchor_survives_compression_and_changes_with_its_record(store):
    """A viewer that loses its place after a rebuild, or keeps following a
    record that was replaced."""
    digest = _digest("record")
    anchor = store.anchor_id("x.jsonl", 12, digest)
    assert store.anchor_id("x.jsonl.zst", 12, digest) == anchor
    others = {store.anchor_id("x.jsonl", 12, _digest("recorD")),
              store.anchor_id("x.jsonl", 13, digest),
              store.anchor_id("y.jsonl", 12, digest)}
    assert anchor not in others and len(others) == 3
    assert all(0 <= value < 2 ** 52 for value in {anchor, *others})


# --- which file a reader gets --------------------------------------------------

def _new(store, *, finished=False):
    ref = store.create_index("claude", reason="test", accounting_mark="mark-1")
    if finished:
        conn = store.open_index(ref, mode="rw")
        store.enter_service(conn)
        conn.close()
    return ref


def _app_dir():
    import _cctally_core
    return _cctally_core.APP_DIR


def test_the_first_fill_serves_until_something_was_published(store):
    """An empty viewer for the whole time of a first install."""
    assert store.serving_index("claude") is None
    first, second = _new(store), _new(store)
    assert second.generation == first.generation + 1
    assert store.serving_index("claude").path == second.path
    assert store.serving_index("codex") is None
    store.write_pointer({"claude": first.generation})
    _new(store)
    serving = store.serving_index("claude")
    assert (serving.path, serving.active) == (first.path, True)


@pytest.mark.parametrize("text", [
    None, "", "{", "[1]", '{"schemaVersion": 1, "active": {"claude": "1"}}',
    '{"schemaVersion": 1, "active": {"claude": 0}}',
    '{"schemaVersion": 2, "active": {"claude": 1}}'])
def test_a_lost_pointer_never_promotes_an_unfinished_index(store, text):
    """A viewer that shows half of the history after a damaged pointer file,
    although a complete index lies beside it."""
    published = _new(store, finished=True)
    store.write_pointer({"claude": published.generation})
    _new(store)
    pointer = _app_dir() / "transcripts-active.json"
    if text is None:
        pointer.unlink()
    else:
        pointer.write_text(text)
    assert store.read_pointer() is None
    with pytest.raises(store.TranscriptStoreState) as caught:
        store.serving_index("claude")
    assert caught.value.state == "pointer_unreadable"


def test_a_published_index_that_is_gone_is_not_replaced_by_an_unfinished_one(
        store):
    """The same half history after the active file itself was lost."""
    store.write_pointer({"claude": 7})
    ref = _new(store)
    assert ref.generation == 8
    with pytest.raises(store.TranscriptStoreState) as caught:
        store.serving_index("claude")
    assert caught.value.state == "absent"


def test_a_new_index_remembers_why_it_was_started(store):
    """A repeated `cache-sync --rebuild` that starts over instead of
    continuing the fill of the interrupted one."""
    conn = store.open_index(_new(store), mode="ro")
    try:
        assert store.get_meta(conn, "accounting_mark") == "mark-1"
        assert store.get_meta(conn, "reason") == "test"
    finally:
        conn.close()


@pytest.mark.parametrize("damage", ["missing", "epoch"])
def test_an_index_this_build_cannot_read_is_absent(store, damage):
    """A traceback, or wrong columns, instead of a new fill after an update."""
    ref = _new(store)
    if damage == "missing":
        ref.path.unlink()
    else:
        conn = sqlite3.connect(ref.path)
        conn.execute(f"PRAGMA user_version = {store.INDEX_EPOCH + 1}")
        conn.close()
    for mode in ("ro", "rw"):
        with pytest.raises(store.TranscriptStoreState) as caught:
            store.open_index(ref, mode=mode)
        assert caught.value.state == "absent"
    assert ref.path.exists() == (damage == "epoch")


def test_a_reader_answers_busy_after_a_killed_fill(store, index, tmp_path):
    """A viewer that shows a half written batch, or fails with a database
    error, until the owner has rolled the batch back."""
    conn, file_id, ref = index
    _add(store, conn, file_id, [_row(store, 1, "walrus")])
    conn.execute("PRAGMA cache_size = 5")
    conn.execute("BEGIN IMMEDIATE")
    store.add_records(
        conn, file_id, [_row(store, n, f"text{n} " * 400) for n in range(2, 90)],
        store.FileCursor(path="/p/a.jsonl"))
    # What a killed process leaves behind: both files as they are now.
    crashed = store.IndexRef("claude", 9, _app_dir() / "transcripts-claude-9.db",
                             False)
    for suffix in ("", "-journal"):
        crashed.path.with_name(crashed.path.name + suffix).write_bytes(
            ref.path.with_name(ref.path.name + suffix).read_bytes())
    conn.execute("ROLLBACK")
    with pytest.raises(store.TranscriptStoreState) as caught:
        store.open_index(crashed, mode="ro")
    assert caught.value.state == "busy"
    owner = store.open_index(crashed, mode="rw")
    try:
        assert _hits(owner, "walrus") == [1]
        assert owner.execute("SELECT COUNT(*) FROM record").fetchone()[0] == 1
    finally:
        owner.close()
    store.open_index(crashed, mode="ro").close()


# --- the write-ahead log -------------------------------------------------------

class _Lock:
    """A provider lock that records what happened while it was not held."""

    def __init__(self, conn, path):
        self.conn, self.path, self.events = conn, path, []

    def _log(self):
        return self.path.with_name(self.path.name + "-wal").stat().st_size

    def release(self):
        self.events.append(("release", self._log() > 0))

    def acquire(self):
        self.events.append(("acquire", self._log() > 0))
        return True


@pytest.fixture
def served(store, index, monkeypatch):
    conn, file_id, ref = index
    store.enter_service(conn)
    monkeypatch.setattr(store, "LOG_LIMIT_BYTES", 400_000)
    _add(store, conn, file_id, [_row(store, 1, "walrus " * 3000)])
    return conn, file_id, ref


def test_a_batch_waits_for_an_empty_log(store, served):
    """Runaway disk use: a log that grows with every batch until the disk is
    full, or a hook that waits for the lock while the log is emptied."""
    conn, _file_id, ref = served
    lock = _Lock(conn, ref.path)
    assert store.admit_batch(conn, ref, 1000, lock)
    assert lock.events == []
    size = lock._log()
    assert store.admit_batch(conn, ref, store.LOG_LIMIT_BYTES - size, lock)
    assert lock.events == [("release", True), ("acquire", False)]


def test_a_batch_that_would_pass_the_limit_is_refused_before_it_writes(
        store, served, monkeypatch):
    """The same runaway log while a reader keeps it from being emptied."""
    import _lib_wal_checkpoint
    monkeypatch.setattr(_lib_wal_checkpoint, "BATCH_RETRIES", 0)
    conn, _file_id, ref = served
    reader = store.open_index(ref, mode="ro")
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM record").fetchone()
        with store.transaction(conn):
            store.set_meta(conn, "note", "a frame that the reader must not see")
        lock = _Lock(conn, ref.path)
        size = lock._log()
        assert not store.admit_batch(
            conn, ref, store.LOG_LIMIT_BYTES - size, lock)
        assert lock._log() == size
        assert [e[0] for e in lock.events] == ["release", "acquire"]
    finally:
        reader.close()


def test_the_fences_and_maintenance_of_the_family_share_one_lock(
        ns, tmp_path, monkeypatch):
    """A checkpoint that opens an index while another process replaces it:
    maintenance holds the lock of the family, not one per file."""
    import _cctally_core
    import _lib_wal_checkpoint as wal
    lock = str(_cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH.resolve())
    for name in ("conversations.db", "conversations-old-1.db",
                 "transcripts-kept.db", "transcripts-claude-3.db",
                 "transcripts-codex-12.db"):
        assert wal.maintenance_lock_path(_cctally_core.APP_DIR / name) == lock
    assert wal.maintenance_lock_path(_cctally_core.CACHE_DB_PATH) == str(
        _cctally_core.CACHE_LOCK_MAINTENANCE_PATH.resolve())
