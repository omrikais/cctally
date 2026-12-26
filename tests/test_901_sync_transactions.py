"""#901 G10: sync transactions, metadata writes and checkpoints (Q13).

Spec ``docs/superpowers/specs/2026-10-03-901-dashboard-disk-writes.md`` §4.9,
§5.3c (W7–W9) and §6.2 G10. Every store here is built through the product's
own ingest (``sync_codex_cache`` + ``sync_codex_conversations``) over synthetic
rollouts in a temporary ``CODEX_HOME``; nothing reads a real data directory.

Measurement. A transaction is what the connection's trace shows between two
``COMMIT`` statements. A committed file is one cursor upsert inside a committed
transaction, matched in order to a TEMP cursor log that only committed
transactions keep (a rolled-back savepoint takes its log row with it). WAL
frames are counted from the ``-wal`` file of a store whose connection runs
``wal_autocheckpoint = 0`` with the writer-owned checkpoint policy switched off
through its test seam, so nothing checkpoints during a measured pass and the WAL
only grows.

RED proof (spec G10): (a) fails on the per-file-transaction tree, where nine
changed files commit nine transactions, exactly as the one-file control does.
(b) is a correctness guard.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import sqlite3
import struct
import subprocess
import sys
import time
import types
from dataclasses import dataclass

import pytest

from conftest import load_script, redirect_paths

BIN_DIR = pathlib.Path(__file__).resolve().parent.parent / "bin"
TESTS_DIR = pathlib.Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

KIB = 1024
BASE = dt.datetime(2026, 7, 20, 0, 0, 0, tzinfo=dt.timezone.utc)
MODEL = "gpt-synthetic-codex"
QUERY = "needle"
#: Seconds between two synthetic turns of one file.
TURN_SPACING = 10


# ── synthetic rollout records ────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _no_detached_drains(monkeypatch):
    """Patch each fresh sibling, including loads through imported aliases."""
    import conftest
    import subprocess
    import sys

    real_load = conftest.load_script_module
    real_popen = subprocess.Popen
    escaped = []

    def patch_current():
        update = sys.modules.get("_cctally_update")
        if update is not None:
            monkeypatch.setattr(update, "_spawn_detached", lambda command: True)

    def load_without_detaching(*args, **kwargs):
        module = real_load(*args, **kwargs)
        patch_current()
        return module

    def guard_detached(*popenargs, **kwargs):
        argv = popenargs[0] if popenargs else kwargs.get("args")
        if (kwargs.get("start_new_session") and isinstance(argv, (list, tuple))
                and argv and str(argv[-1]).startswith("_codex-")):
            escaped.append(tuple(argv))
            raise AssertionError("a Codex detached worker escaped test isolation")
        return real_popen(*popenargs, **kwargs)

    # Every conftest.load_script alias resolves this primitive at call time;
    # wrapping only this module's load_script name would miss helper-owned loads.
    monkeypatch.setattr(conftest, "load_script_module", load_without_detaching)
    monkeypatch.setattr(subprocess, "Popen", guard_detached)
    patch_current()
    yield
    assert not escaped, f"detached Codex worker attempts: {escaped!r}"


def _ts(seconds: int) -> str:
    return (BASE + dt.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _record(kind: str, payload: dict, seconds: int) -> dict:
    return {"payload": payload, "timestamp": _ts(seconds), "type": kind}


def _session_id(conversation: str) -> str:
    digest = hashlib.sha256(conversation.encode("utf-8")).hexdigest()
    return (
        f"{digest[:8]}-{digest[8:12]}-4{digest[13:16]}-8{digest[17:20]}-"
        f"{digest[20:32]}"
    )


def _session_meta(conversation: str, seconds: int) -> dict:
    session_id = _session_id(conversation)
    return _record("session_meta", {
        "context_window": 272000,
        "cwd": f"/synthetic/g10/{conversation}",
        "git": {"branch": "g10-branch", "repository": "g10-repository"},
        "id": session_id,
        "model": MODEL,
        "model_provider": "g10-provider",
        "session_id": session_id,
        "source": "codex",
        "thread_source": "g10-thread-source",
    }, seconds)


def _turn(conversation: str, number: int, start: int, *, pad: str = "") -> list[dict]:
    """One complete turn: five normalized messages plus its token count."""
    label = f"{conversation}-{number:04d}"
    turn_id = f"turn-{label}"
    call_id = f"call-{label}"
    return [
        _record("turn_context", {
            "model": MODEL, "model_context_window": 272000, "turn_id": turn_id,
        }, start),
        _record("response_item", {
            "content": [{
                "text": f"Prompt {label} asks about the {QUERY} {pad}",
                "type": "input_text",
            }],
            "phase": "input", "role": "user", "type": "message",
        }, start + 1),
        _record("response_item", {
            "content": [{"text": f"Reasoning {label} weighs the {QUERY}",
                         "type": "reasoning_text"}],
            "encrypted_content": "g10-encrypted",
            "summary": [{"text": f"Summary of {label}", "type": "summary_text"}],
            "type": "reasoning",
        }, start + 2),
        _record("response_item", {
            "arguments": json.dumps({"path": f"{call_id}.txt"}),
            "call_id": call_id, "name": "fixture_function",
            "type": "function_call",
        }, start + 3),
        _record("response_item", {
            "call_id": call_id, "output": {"ok": True, "text": f"output {label}"},
            "type": "function_call_output",
        }, start + 4),
        _record("response_item", {
            "content": [{"text": f"Answer {label} names the {QUERY}",
                         "type": "output_text"}],
            "phase": "output", "role": "assistant", "type": "message",
        }, start + 5),
        _record("event_msg", {
            "info": {
                "last_token_usage": {
                    "cached_input_tokens": 60, "input_tokens": 240,
                    "output_tokens": 80, "reasoning_output_tokens": 20,
                    "total_tokens": 320,
                },
                "model_context_window": 272000,
                "rate_limits": {},
                "total_token_usage": {"total_tokens": 320 * (number + 1)},
            },
            "type": "token_count",
        }, start + 6),
    ]


def _lines(records: list[dict]) -> str:
    return "".join(json.dumps(record) + "\n" for record in records)


@dataclass
class Rollout:
    """One synthetic rollout file: a conversation and its next turn number."""

    name: str
    conversation: str
    path: pathlib.Path
    next_turn: int
    clock: int


# ── stores ───────────────────────────────────────────────────────────────────


_PROBES = """
CREATE TEMP TABLE IF NOT EXISTS g10_generation_log(old_value TEXT, new_value TEXT);
CREATE TEMP TABLE IF NOT EXISTS g10_cursor_log(
    path TEXT NOT NULL, old_offset INTEGER, new_offset INTEGER NOT NULL);
CREATE TEMP TRIGGER IF NOT EXISTS g10_generation_ai
AFTER INSERT ON cache_meta WHEN new.key = 'codex_find_projection_generation'
BEGIN
    INSERT INTO g10_generation_log VALUES (NULL, new.value);
END;
CREATE TEMP TRIGGER IF NOT EXISTS g10_generation_au
AFTER UPDATE ON cache_meta WHEN new.key = 'codex_find_projection_generation'
BEGIN
    INSERT INTO g10_generation_log VALUES (old.value, new.value);
END;
CREATE TEMP TRIGGER IF NOT EXISTS g10_cursor_ai
AFTER INSERT ON codex_conversation_source_files BEGIN
    INSERT INTO g10_cursor_log VALUES (new.path, NULL, new.last_byte_offset);
END;
CREATE TEMP TRIGGER IF NOT EXISTS g10_cursor_au
AFTER UPDATE ON codex_conversation_source_files BEGIN
    INSERT INTO g10_cursor_log VALUES (
        new.path, old.last_byte_offset, new.last_byte_offset);
END;
"""

_CURSOR_UPSERT = "INSERT INTO CODEX_CONVERSATION_SOURCE_FILES"
_GENERATION_KEY = "codex_find_projection_generation"


def wal_frames(db_path) -> int:
    """Frames in a ``-wal`` file that only grows (``wal_autocheckpoint = 0``)."""
    wal = pathlib.Path(f"{db_path}-wal")
    try:
        data = wal.read_bytes()[:32]
        size = wal.stat().st_size
    except OSError:
        return 0
    if size < 32 or len(data) < 32:
        return 0
    page_size = struct.unpack(">I", data[8:12])[0]
    return (size - 32) // (page_size + 24)


@dataclass
class Transaction:
    statements: list[str]

    @property
    def cursor_upserts(self) -> int:
        return sum(
            1 for s in self.statements
            if s.lstrip().upper().startswith(_CURSOR_UPSERT)
        )

    @property
    def generation_writes(self) -> int:
        return sum(
            1 for s in self.statements
            if _GENERATION_KEY in s and not s.lstrip().startswith("--")
            and s.lstrip().upper().startswith("INSERT")
        )


def split_transactions(statements: list[str]) -> list[Transaction]:
    """Committed transactions, in order; a full ROLLBACK discards its own.

    CPython traces the expanded SQL of the running statement, and SQLite calls
    the trace again at the start of every trigger program that statement fires,
    so one execution can appear several times, with the nested statements of a
    virtual table (FTS5's ``-- REPLACE INTO ...``) in between. Nested
    statements are dropped, and consecutive duplicates are one execution: every
    traced write that matters here is either parameterized with a fresh value
    (the cursor's ingest time) or separated from its next execution by other
    top-level statements.
    """
    committed: list[Transaction] = []
    current: list[str] = []
    previous = None
    for statement in statements:
        if statement.lstrip().startswith("--") or statement == previous:
            continue
        previous = statement
        head = statement.lstrip().upper()
        if head.startswith("COMMIT") or head.startswith("END"):
            committed.append(Transaction(current))
            current = []
        elif head.startswith("ROLLBACK") and not head.startswith("ROLLBACK TO"):
            current = []
        else:
            current.append(statement)
    return committed


@dataclass
class PassTrace:
    stats: object
    transactions: list[Transaction]
    #: Committed cursor advances, in commit order: (path, consumed bytes).
    cursors: list[tuple[str, int]]
    frames: int
    generation_advances: int
    #: (files_processed, in_transaction) at every "ingest" progress report.
    progress: list[tuple[int, bool]]

    @property
    def ingest_transactions(self) -> list[Transaction]:
        return [t for t in self.transactions if t.cursor_upserts]

    def files_per_transaction(self) -> list[list[tuple[str, int]]]:
        grouped = []
        remaining = list(self.cursors)
        for transaction in self.ingest_transactions:
            grouped.append(remaining[:transaction.cursor_upserts])
            remaining = remaining[transaction.cursor_upserts:]
        assert not remaining, "every committed cursor belongs to a transaction"
        return grouped


class Env:
    """One synthetic ``CODEX_HOME`` shared by several independent stores."""

    def __init__(self, tmp_path: pathlib.Path, monkeypatch) -> None:
        self.ns = load_script()
        self.mp = monkeypatch
        self.tmp = tmp_path
        self.provider = tmp_path / "provider"
        self.sessions = self.provider / "sessions" / "2026" / "07" / "20"
        self.sessions.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("CODEX_HOME", str(self.provider))
        # Frames are read from the -wal file's length, which is only a frame
        # count while nothing checkpoints; the stores below run
        # wal_autocheckpoint = 0 themselves.
        monkeypatch.setenv("CCTALLY_TEST_W9_DISABLE", "1")
        import _cctally_cache as cache
        import _lib_codex_conversation_query as query

        # #1187: the writer hold reads only this clock; frozen, no commit
        # count below depends on the runner's speed (spec 8, T3).
        monkeypatch.setattr(cache, "_CODEX_HOLD_CLOCK", lambda: 0.0)
        self.cache = cache
        self.query = query
        self.rollouts: dict[str, Rollout] = {}

    # -- files -----------------------------------------------------------------

    def rollout(self, name: str, conversation: str, turns: int, *,
                start: int = 0, first_turn: int = 0,
                exact_bytes: "int | None" = None) -> Rollout:
        path = self.sessions / f"rollout-{name}.jsonl"
        rollout = Rollout(name, conversation, path, first_turn, start)

        def render(pad: str) -> str:
            records = [_session_meta(conversation, start)]
            for index in range(turns):
                records.extend(_turn(
                    conversation, first_turn + index,
                    start + 1 + index * TURN_SPACING,
                    pad=pad if index == 0 else "",
                ))
            return _lines(records)

        text = render("")
        if exact_bytes is not None:
            missing = exact_bytes - len(text.encode("utf-8"))
            assert missing >= 0, (name, exact_bytes, len(text))
            text = render("x" * missing)
            assert len(text.encode("utf-8")) == exact_bytes
        path.write_text(text, encoding="utf-8")
        rollout.next_turn = first_turn + turns
        rollout.clock = start + 1 + turns * TURN_SPACING
        self.rollouts[name] = rollout
        return rollout

    def append(self, name: str, turns: int = 1) -> int:
        """Append whole turns to a rollout; return the bytes appended."""
        rollout = self.rollouts[name]
        records = []
        for index in range(turns):
            records.extend(_turn(
                rollout.conversation, rollout.next_turn + index,
                rollout.clock + index * TURN_SPACING))
        text = _lines(records)
        with rollout.path.open("a", encoding="utf-8") as fh:
            fh.write(text)
        rollout.next_turn += turns
        rollout.clock += turns * TURN_SPACING
        return len(text.encode("utf-8"))

    def truncate_lines(self, name: str, lines: int) -> None:
        path = self.rollouts[name].path
        kept = path.read_text(encoding="utf-8").splitlines(keepends=True)[:lines]
        path.write_text("".join(kept), encoding="utf-8")

    def store(self, name: str) -> "Store":
        return Store(self, self.tmp / name)


class Store:
    def __init__(self, env: Env, data_dir: pathlib.Path) -> None:
        self.env = env
        self.data_dir = data_dir
        self.activate()
        self.conn = env.ns["open_conversations_db"]()
        self.conn.execute("PRAGMA wal_autocheckpoint = 0")
        self.conn.executescript(_PROBES)
        self.conn.commit()

    @property
    def db_path(self) -> pathlib.Path:
        return self.data_dir / ".local" / "share" / "cctally" / "conversations.db"

    def activate(self) -> None:
        redirect_paths(
            self.env.ns, self.env.mp, self.data_dir)

    def close(self) -> None:
        self.conn.close()

    def sync_cache(self) -> None:
        self.activate()
        core = self.env.ns["open_cache_db"]()
        try:
            self.env.cache.sync_codex_cache(core)
        finally:
            core.close()

    def run_pass(self, *, batch_files: "int | None" = None,
                 expect_failed: int = 0) -> PassTrace:
        self.sync_cache()
        self.activate()
        conn = self.conn
        conn.execute("DELETE FROM g10_cursor_log")
        conn.execute("DELETE FROM g10_generation_log")
        conn.commit()
        statements: list[str] = []
        progress: list[tuple[int, bool]] = []

        def on_progress(phase, stats):
            if phase == "ingest":
                progress.append((stats.files_processed, conn.in_transaction))

        frames_before = wal_frames(self.db_path)
        with pytest.MonkeyPatch.context() as patch:
            if batch_files is not None:
                patch.setattr(
                    self.env.cache, "CODEX_CONVERSATION_BATCH_FILES",
                    batch_files, raising=False)
            conn.set_trace_callback(statements.append)
            try:
                stats = self.env.cache.sync_codex_conversations(
                    conn, progress=on_progress)
            finally:
                conn.set_trace_callback(None)
        frames = wal_frames(self.db_path) - frames_before
        assert stats.files_failed == expect_failed, stats
        cursors = [
            (path, int(new) - int(old or 0))
            for path, old, new in conn.execute(
                "SELECT path, old_offset, new_offset FROM g10_cursor_log "
                "ORDER BY rowid")
        ]
        advances = conn.execute(
            "SELECT COUNT(*) FROM g10_generation_log").fetchone()[0]
        return PassTrace(
            stats, split_transactions(statements), cursors, frames, advances,
            progress)

    # -- views -----------------------------------------------------------------

    def keys(self) -> list[str]:
        return [row[0] for row in self.conn.execute(
            "SELECT conversation_key FROM codex_conversation_rollups "
            "ORDER BY conversation_key")]

    def key_for(self, rollout: Rollout) -> str:
        rows = {row[0] for row in self.conn.execute(
            "SELECT DISTINCT conversation_key FROM codex_conversation_messages "
            "WHERE source_path=?", (str(rollout.path),))}
        assert len(rows) == 1, rows
        return rows.pop()

    def render_revisions(self) -> dict[str, int]:
        return dict(self.conn.execute(
            "SELECT conversation_key, render_revision "
            "FROM codex_conversation_rollups"))

    def generation(self) -> int:
        row = self.conn.execute(
            "SELECT value FROM cache_meta WHERE key=?", (_GENERATION_KEY,)
        ).fetchone()
        return int(row[0]) if row else 0

    def cursor(self, rollout: Rollout):
        return self.conn.execute(
            "SELECT size_bytes, last_byte_offset, last_conversation_key "
            "FROM codex_conversation_source_files WHERE path=?",
            (str(rollout.path),),
        ).fetchone()

    def rows_for(self, rollout: Rollout) -> dict[str, list]:
        path = str(rollout.path)
        return {
            "events": self.conn.execute(
                "SELECT line_offset, payload_json FROM codex_conversation_events "
                "WHERE source_path=? ORDER BY line_offset", (path,)).fetchall(),
            "messages": self.conn.execute(
                "SELECT id, line_offset, kind, text FROM codex_conversation_messages "
                "WHERE source_path=? ORDER BY line_offset", (path,)).fetchall(),
        }

    def rollup(self, key: str):
        return self.conn.execute(
            "SELECT * FROM codex_conversation_rollups WHERE conversation_key=?",
            (key,)).fetchone()

    def projection(self, key: str) -> list[tuple]:
        return self.conn.execute(
            "SELECT * FROM codex_find_projection WHERE conversation_key=? "
            "ORDER BY message_id, surface", (key,)).fetchall()

    def find(self, key: str, *, limit: int = 2, cursor: "str | None" = None):
        return self.env.query.find_occurrences_in_codex_conversation(
            self.conn, key, QUERY, regex=False, case_sensitive=False,
            kind="all", limit=limit, cursor=cursor)

    def outline(self, key: str):
        return self.env.query.get_codex_conversation_outline(
            self.conn, key, effective_speed="standard")


def _columns(conn: sqlite3.Connection, table: str, drop: set[str]) -> str:
    return ",".join(
        row[1] for row in conn.execute(f"PRAGMA table_info({table})")
        if row[1] not in drop)


def semantic(conn: sqlite3.Connection) -> dict[str, list]:
    """Every stored row on its semantic columns (surrogate ids, ingest times
    and render revisions removed; message ids replaced by physical position)."""
    out: dict[str, list] = {}
    for table, drop in (
        ("codex_conversation_events", {"id"}),
        ("codex_conversation_messages", {"id"}),
        ("codex_conversation_source_files", {"last_ingested_at"}),
        ("codex_conversation_rollups", {"render_revision"}),
    ):
        out[table] = sorted(
            conn.execute(
                f"SELECT {_columns(conn, table, drop)} FROM {table}").fetchall(),
            key=repr)
    out["codex_conversation_file_touches"] = sorted(conn.execute(
        "SELECT m.source_path, m.line_offset, t.conversation_key, t.source_path, "
        "t.file_path, t.tool FROM codex_conversation_file_touches t "
        "JOIN codex_conversation_messages m ON m.id = t.message_id"
    ).fetchall(), key=repr)
    projection_columns = _columns(conn, "codex_find_projection", {"message_id"})
    out["codex_find_projection"] = sorted(conn.execute(
        "SELECT m.source_path, m.line_offset, "
        + ",".join(f"p.{name}" for name in projection_columns.split(","))
        + " FROM codex_find_projection p "
        "JOIN codex_conversation_messages m ON m.id = p.message_id"
    ).fetchall(), key=repr)
    return out


def assert_same(actual: dict[str, list], expected: dict[str, list]) -> None:
    """Per-table equality that names only the rows that differ."""
    assert sorted(actual) == sorted(expected)
    for table in sorted(expected):
        missing = [row for row in expected[table] if row not in actual[table]]
        extra = [row for row in actual[table] if row not in expected[table]]
        if missing or extra or len(actual[table]) != len(expected[table]):
            pytest.fail(
                f"{table} differs\nmissing: {missing!r}\nextra: {extra!r}",
                pytrace=False)


def from_zero(env: Env, name: str) -> dict[str, list]:
    """A fresh store ingesting the same rollout files from byte zero."""
    store = env.store(name)
    try:
        store.run_pass()
        return semantic(store.conn)
    finally:
        store.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


# ── (a) bounded batches inside one Codex conversation-sync pass ─────────────


def _assert_bounded(trace: PassTrace) -> None:
    for files in trace.files_per_transaction():
        consumed = sum(size for _path, size in files)
        if len(files) == 1:
            continue
        assert len(files) <= 4, files
        assert consumed <= 256 * KIB, files


def _nine_file_corpus(env: Env) -> list[Rollout]:
    """Ten small rollout files over four conversations, two to three files
    each, so batches cross conversation boundaries."""
    layout = (
        ("01", "alpha", 0), ("02", "alpha", 1000), ("03", "bravo", 0),
        ("04", "charlie", 0), ("05", "bravo", 1000), ("06", "alpha", 2000),
        ("07", "delta", 0), ("08", "charlie", 1000), ("09", "delta", 1000),
        ("10", "charlie", 2000),
    )
    return [
        env.rollout(name, conversation, 2, start=start,
                    first_turn=start // 10)
        for name, conversation, start in layout
    ]


def test_a_small_changed_files_share_bounded_transactions(env):
    rollouts = _nine_file_corpus(env)
    batched = env.store("batched")
    control = env.store("control")
    try:
        first = batched.run_pass()
        first_control = control.run_pass(batch_files=1)
        _assert_bounded(first)
        assert len(first_control.ingest_transactions) == len(rollouts)
        assert len(first.ingest_transactions) < len(rollouts), (
            "ten new small files must not commit ten transactions")

        keys = batched.keys()
        assert len(keys) == 4
        stale_cursor = batched.find(keys[0])["page"]["next_cursor"]
        assert stale_cursor is not None
        for key in keys:
            batched.outline(key)
        revisions_before = batched.render_revisions()
        generation_before = batched.generation()

        for rollout in rollouts:
            env.append(rollout.name)
        trace = batched.run_pass()
        control_trace = control.run_pass(batch_files=1)

        # Bounded, batched, and cheaper than one file per transaction.
        _assert_bounded(trace)
        assert [len(files) for files in trace.files_per_transaction()] == [4, 4, 2]
        assert len(control_trace.ingest_transactions) == len(rollouts)
        assert len(trace.ingest_transactions) < len(control_trace.ingest_transactions)
        assert trace.frames < control_trace.frames, (trace.frames, control_trace.frames)
        assert trace.stats.files_processed == len(rollouts)
        assert control_trace.stats.files_processed == len(rollouts)

        # The generation advanced exactly once per committed transaction that
        # changed find-visible state (every appended turn is find-visible).
        assert all(t.generation_writes == 1 for t in trace.ingest_transactions)
        assert trace.generation_advances == len(trace.ingest_transactions)
        assert batched.generation() - generation_before == trace.generation_advances
        assert trace.generation_advances < control_trace.generation_advances

        # Progress is reported only once a batch has committed.
        assert trace.progress and all(
            not in_transaction for _processed, in_transaction in trace.progress)
        assert [p for p, _ in trace.progress if p] == [4, 8, 10]

        # Render, find and outline invalidation for every changed conversation.
        revisions_after = batched.render_revisions()
        assert all(revisions_after[k] > revisions_before[k] for k in keys)
        with pytest.raises(env.query.StaleFindCursor):
            batched.find(keys[0], cursor=stale_cursor)
        real = env.query._outline_envelope
        misses: list[str] = []

        def spy(conn, conversation_key, **kwargs):
            misses.append(conversation_key)
            return real(conn, conversation_key, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(env.query, "_outline_envelope", spy)
            for key in keys:
                batched.outline(key)
        assert sorted(misses) == keys

        # Same stored content as the control and as a from-zero rebuild.
        batched_rows = semantic(batched.conn)
        assert_same(batched_rows, semantic(control.conn))
        assert_same(batched_rows, from_zero(env, "rebuild"))
    finally:
        batched.close()
        control.close()


def test_a_exactly_four_small_files_commit_together(env):
    for index in range(4):
        env.rollout(f"0{index}", f"conv{index}", 1)
    store = env.store("store")
    try:
        trace = store.run_pass()
        assert [len(f) for f in trace.files_per_transaction()] == [4]
    finally:
        store.close()


def test_a_four_64_kib_files_commit_together_and_four_80_kib_files_do_not(env):
    for index in range(4):
        env.rollout(f"a{index}", f"exact{index}", 1, exact_bytes=64 * KIB)
    store = env.store("store")
    try:
        trace = store.run_pass()
        groups = trace.files_per_transaction()
        assert [len(f) for f in groups] == [4]
        assert sum(size for _p, size in groups[0]) == 256 * KIB

        for index in range(4):
            env.rollout(f"b{index}", f"over{index}", 1, exact_bytes=80 * KIB)
        trace = store.run_pass()
        groups = trace.files_per_transaction()
        assert [len(f) for f in groups] == [3, 1]
        _assert_bounded(trace)
    finally:
        store.close()


def test_a_an_oversized_file_between_small_ones_runs_alone(env):
    env.rollout("01", "small1", 1)
    env.rollout("02", "small2", 1)
    big = env.rollout("03", "big", 1, exact_bytes=300 * KIB)
    env.rollout("04", "small3", 1)
    env.rollout("05", "small4", 1)
    store = env.store("store")
    try:
        trace = store.run_pass()
        groups = trace.files_per_transaction()
        assert [len(f) for f in groups] == [2, 1, 2]
        assert groups[1] == [(str(big.path), 300 * KIB)]
        _assert_bounded(trace)
    finally:
        store.close()


# ── (b) a failing file, and a crash before the batch's COMMIT ───────────────


def _four_conversations(env: Env) -> list[Rollout]:
    return [env.rollout(f"0{i}", f"conv{i}", 3, start=0) for i in range(4)]


def test_b_an_error_in_the_third_file_rolls_back_that_file_alone(env):
    rollouts = _four_conversations(env)
    store = env.store("store")
    # The same input without the injected error: "converges" means the retried
    # pass ends where an uninterrupted pass does. (A truncation reset seeds the
    # cursor's token total from the replaced generation, so a from-zero rebuild
    # is not the reference for that one column; that is today's behaviour.)
    control = env.store("control")
    try:
        store.run_pass()
        control.run_pass()
        third = rollouts[2]
        third_key = store.key_for(third)
        before_rows = store.rows_for(third)
        before_cursor = store.cursor(third)
        before_rollup = store.rollup(third_key)
        before_projection = store.projection(third_key)
        before_others = {r.name: store.cursor(r) for r in rollouts}

        env.append(rollouts[0].name)
        env.append(rollouts[1].name)
        # The third file is truncated, so its pass deletes rows before the
        # injected error: the savepoint must restore them and must not count
        # the reset.
        env.truncate_lines(third.name, 8)
        env.append(rollouts[3].name)

        real = env.cache._insert_codex_normalized_rows

        def failing(conn, rows, touches, account_by_physical):
            real(conn, rows, touches, account_by_physical)
            if any(row.source_path == str(third.path) for row in rows):
                raise sqlite3.OperationalError("g10 injected failure")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(env.cache, "_insert_codex_normalized_rows", failing)
            trace = store.run_pass(expect_failed=1)

        assert trace.stats.files_processed == 3
        assert trace.stats.files_reset_truncated == 0
        groups = trace.files_per_transaction()
        assert [len(f) for f in groups] == [3], "the batch's other files commit"
        assert {path for path, _ in groups[0]} == {
            str(r.path) for i, r in enumerate(rollouts) if i != 2}
        assert store.rows_for(third) == before_rows
        assert store.cursor(third) == before_cursor
        assert store.rollup(third_key) == before_rollup
        assert store.projection(third_key) == before_projection
        for index, rollout in enumerate(rollouts):
            if index != 2:
                assert store.cursor(rollout) != before_others[rollout.name]
                assert store.cursor(rollout)[1] == rollout.path.stat().st_size

        # The next pass converges.
        retry = store.run_pass()
        assert retry.stats.files_processed == 1
        assert retry.stats.files_reset_truncated == 1
        uninterrupted = control.run_pass()
        assert uninterrupted.stats.files_processed == 4
        assert_same(semantic(store.conn), semantic(control.conn))
    finally:
        store.close()
        control.close()


_CRASH_CHILD = r"""
import os, sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
import pytest
from conftest import load_script, redirect_paths
import pathlib
os.environ["CODEX_HOME"] = sys.argv[4]
os.environ["CCTALLY_TEST_W9_DISABLE"] = "1"
ns = load_script()
patch = pytest.MonkeyPatch()
patch.setattr(sys.modules["_cctally_update"], "_spawn_detached", lambda command: True)
redirect_paths(ns, patch, pathlib.Path(sys.argv[3]))
import _lib_codex_conversation_query as query
real = query.materialize_codex_find_projection


def crash(conn, keys, **kwargs):
    real(conn, keys, **kwargs)
    os._exit(17)


query.materialize_codex_find_projection = crash
conn = ns["open_conversations_db"]()
ns["sync_codex_conversations"](conn)
os._exit(0)
"""


def test_b_a_crash_before_the_batch_commit_leaves_no_file_committed(env):
    rollouts = _four_conversations(env)
    store = env.store("store")
    try:
        store.run_pass()
        for rollout in rollouts[:3]:
            env.append(rollout.name)
        store.sync_cache()
        before = {r.name: (store.cursor(r), store.rows_for(r)) for r in rollouts}
        snapshot = semantic(store.conn)
    finally:
        store.close()

    child = subprocess.run(
        [sys.executable, "-c", _CRASH_CHILD, str(TESTS_DIR), str(BIN_DIR),
         str(store.data_dir), str(env.provider)],
        capture_output=True, text=True, timeout=60,
    )
    assert child.returncode == 17, child.stderr[-2000:]

    store = env.store("store")
    try:
        assert {
            r.name: (store.cursor(r), store.rows_for(r)) for r in rollouts
        } == before, "no file of the crashed batch committed"
        assert_same(semantic(store.conn), snapshot)
        retry = store.run_pass()
        assert retry.stats.files_processed == 3
        assert_same(semantic(store.conn), from_zero(env, "rebuild"))
    finally:
        store.close()


# ── (c) a pass with no new data writes nothing ──────────────────────────────


_READ_HEADS = ("SELECT", "PRAGMA", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT",
               "RELEASE", "WITH", "ATTACH", "DETACH", "EXPLAIN", "--")


def test_reconcile_repairs_in_atomic_batches_and_survives_a_failed_batch(env):
    """#972 §5.4: the per-pass rollup reconcile rewrites drifted rollups in
    bounded batches, each atomic with its render revision. A database error in
    one batch loses only that batch (earlier ones stay committed), fails the
    pass, and the next full pass repairs the rest; a settled pass writes
    nothing."""
    size = env.cache.CODEX_ROLLUP_RECONCILE_BATCH
    count = size + 6
    for index in range(count):
        env.rollout(f"r{index:03d}", f"recon{index:03d}", 1)
    store = env.store("store")
    try:
        store.run_pass()
        keys = store.keys()
        assert len(keys) == count
        labels = {k: store.conn.execute(
            "SELECT project_key, project_label FROM codex_conversation_rollups "
            "WHERE conversation_key=?", (k,)).fetchone() for k in keys}
        store.conn.execute("UPDATE codex_conversation_rollups "
                           "SET project_key='stale', project_label='stale'")
        store.conn.commit()
        revisions = store.render_revisions()
        real = env.cache._recompute_codex_rollups
        batches: list[list[str]] = []

        def reconcile_spy(conn, conversation_keys, **kwargs):
            if kwargs.get("attribution_cache") is None:   # a walk batch
                return real(conn, conversation_keys, **kwargs)
            batches.append(sorted(conversation_keys))
            real(conn, conversation_keys, **kwargs)
            if len(batches) == 2 and failing:
                raise sqlite3.OperationalError("injected: reconcile batch 2")
            return None

        def project(key):
            return store.conn.execute(
                "SELECT project_key, project_label FROM codex_conversation_rollups "
                "WHERE conversation_key=?", (key,)).fetchone()

        failing = True
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(env.cache, "_recompute_codex_rollups", reconcile_spy)
            with pytest.raises(sqlite3.OperationalError, match="batch 2"):
                store.run_pass()
            assert not store.conn.in_transaction
            assert batches == [sorted(keys)[:size], sorted(keys)[size:]]
            first, second = batches
            after = store.render_revisions()
            assert all(project(k) == labels[k] for k in first)
            assert len({after[k] for k in first}) == 1      # one revision
            assert all(after[k] > revisions[k] for k in first)
            assert all(project(k) == ("stale", "stale") for k in second)
            assert all(after[k] == revisions[k] for k in second)

            batches.clear()
            failing = False
            trace = store.run_pass()
            assert trace.stats.rollups_reattributed == len(second)
            assert batches == [second]
            repaired = store.render_revisions()
            assert all(project(k) == labels[k] for k in keys)
            assert len({repaired[k] for k in second}) == 1
            assert all(repaired[k] > after[first[0]] for k in second)
            assert all(repaired[k] == after[k] for k in first)

            batches.clear()
            trace = store.run_pass()
            assert trace.stats.rollups_reattributed == 0
            assert batches == []                  # no reconcile transaction
            assert store.render_revisions() == repaired
            assert not any("codex_conversation_rollups" in s.lower()
                           and s.lstrip().upper().startswith(("INSERT", "UPDATE"))
                           for t in trace.transactions for s in t.statements)
    finally:
        store.close()


def test_rollup_writer_derives_every_key_before_its_first_write(env):
    """#972 §5.8 rule 5. The first rollup write takes the conversations write
    lock; deriving later keys after it held that lock across their full-row
    loads (seconds per reconcile batch on a large store), stalling every
    other writer. Every derivation read must precede the first write, for a
    call that both upserts and deletes."""
    for index in range(3):
        env.rollout(f"w{index}", f"order{index}", 1)
    store = env.store("store")
    try:
        store.run_pass()
        keys = store.keys()
        assert len(keys) == 3
        statements: list[str] = []
        conn = store.conn
        conn.execute("BEGIN")
        conn.set_trace_callback(statements.append)
        try:
            env.cache._recompute_codex_rollups(
                conn, [*keys, "v1.no-such-conversation"], inputs_changed=True)
        finally:
            conn.set_trace_callback(None)
            conn.rollback()
        derivation_tables = ("codex_conversation_messages",
                             "codex_conversation_threads",
                             "codex_conversation_rollups")
        reads = [i for i, sql in enumerate(statements)
                 if sql.lstrip().upper().startswith(("SELECT", "WITH"))
                 and any(t in sql for t in derivation_tables)]
        writes = [i for i, sql in enumerate(statements)
                  if sql.lstrip().upper().startswith(
                      ("INSERT", "UPDATE", "DELETE", "REPLACE"))]
        assert reads and writes
        assert any(statements[i].lstrip().upper().startswith("DELETE")
                   for i in writes)
        assert max(reads) < min(writes), statements
    finally:
        store.close()


def _claude_line(session: str, number: int, text: str) -> str:
    return json.dumps({
        "type": "assistant",
        "uuid": f"{session}-u{number}",
        "sessionId": session,
        "requestId": f"{session}-r{number}",
        "timestamp": _ts(number),
        "cwd": "/synthetic/g10/claude",
        "message": {
            "role": "assistant",
            "id": f"{session}-m{number}",
            "model": "claude-opus-4-7",
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    }) + "\n"


class Pinned:
    """Hold a read transaction on each store, so no close or automatic
    checkpoint can reset its WAL during a measured window: the ``-wal`` file
    then only grows, and its growth is the frames the window wrote."""

    def __init__(self, *paths: pathlib.Path) -> None:
        self.paths = paths
        self.conns = []
        for path in paths:
            conn = sqlite3.connect(path)
            conn.execute("BEGIN")
            conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            self.conns.append(conn)
        self.before = [wal_frames(path) for path in paths]

    def frames(self) -> dict[str, int]:
        return {
            path.name: wal_frames(path) - before
            for path, before in zip(self.paths, self.before)
        }

    def close(self) -> None:
        for conn in self.conns:
            conn.rollback()
            conn.close()


class Writes:
    """Every write statement any store connection runs in a window."""

    def __init__(self, env: Env) -> None:
        import _cctally_store as store_mod

        self.store_mod = store_mod
        self.statements: list[str] = []
        self.previous = store_mod._TRACE_HOOK

    def __enter__(self) -> "Writes":
        self.store_mod._TRACE_HOOK = self.statements.append
        return self

    def __exit__(self, *exc) -> None:
        self.store_mod._TRACE_HOOK = self.previous

    def writes(self) -> list[str]:
        return sorted({
            s.strip()[:160] for s in self.statements
            if not s.lstrip().upper().startswith(_READ_HEADS)
        })


def _tick_cache_sync(env: Env) -> None:
    """One dashboard tick's cache sync: a fresh connection, both legs."""
    conn = env.ns["open_cache_db"]()
    try:
        env.cache.sync_cache(conn)
        env.cache.sync_codex_cache(conn)
    finally:
        conn.close()


def _conversation_pass(env: Env) -> None:
    """One whole conversation-sync pass: open, both providers, close."""
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_claude_conversations(conn)
        env.cache.sync_codex_conversations(conn)
    finally:
        conn.close()


def _advance_container_status_clock(env: Env, *, seconds: float) -> None:
    """Run the Codex container status recorder `seconds` later than now.

    Only that recorder's clock moves: the shim replaces `dt` for the length of
    its call, so no other product clock read, and no `isinstance` check against
    `datetime`, sees a different class."""
    original = env.cache._record_codex_container_status
    real = env.cache.dt

    class Later(real.datetime):
        @classmethod
        def now(cls, tz=None):
            return real.datetime.now(tz) + real.timedelta(seconds=seconds)

    clock = types.SimpleNamespace(**{**vars(real), "datetime": Later})

    def record(*args, **kwargs):
        previous = env.cache.dt
        env.cache.dt = clock
        try:
            return original(*args, **kwargs)
        finally:
            env.cache.dt = previous

    env.mp.setattr(env.cache, "_record_codex_container_status", record)


def _no_op_fixture(env: Env, tmp_path: pathlib.Path) -> pathlib.Path:
    for index in range(3):
        env.rollout(f"0{index}", f"conv{index}", 2)
    data = tmp_path / "store"
    redirect_paths(env.ns, env.mp, data)
    projects = data / ".claude" / "projects" / "-synthetic-g10-claude"
    projects.mkdir(parents=True, exist_ok=True)
    (projects / "session-g10.jsonl").write_text(
        "".join(_claude_line("session-g10", n, f"claude {QUERY} {n}")
                for n in range(4)),
        encoding="utf-8")
    return data / ".local" / "share" / "cctally"


def test_c_a_tick_and_a_conversation_pass_with_no_new_data_write_no_frames(
    env, tmp_path,
):
    share = _no_op_fixture(env, tmp_path)
    cache_db = share / "cache.db"
    conversations_db = share / "conversations.db"
    _tick_cache_sync(env)
    _conversation_pass(env)
    stats = []
    conn = env.ns["open_conversations_db"]()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_source_files").fetchone()[0] == 3
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_source_files").fetchone()[0] == 1
    finally:
        conn.close()
    # One more round settles state that a first pass legitimately completes
    # (backfills, first-observation markers).
    _tick_cache_sync(env)
    _conversation_pass(env)
    # A real tick follows the previous one by seconds, not microseconds. The
    # Codex container status, stamped with a one-second clock, wrote nothing
    # here only when the measured window happened to fall inside the settle
    # round's second; it rewrote its `observedAt` on every later pass, one
    # frame in each store (review I3c F1). Its clock is moved two seconds on
    # for the measured window, so the window is always past that second.
    _advance_container_status_clock(env, seconds=2)

    # Measured through the product's own open–sync–close cycle on the now
    # current-schema stores, each opening its connections through the full
    # writable opener as the dashboard does, never on an already-open
    # connection (Q14): an opener that rewrites page 1 on every open writes a
    # frame per pass however little the pass itself writes.
    pinned = Pinned(cache_db, conversations_db)
    try:
        with Writes(env) as tick:
            _tick_cache_sync(env)
        tick_frames = pinned.frames()
        with Writes(env) as conversation:
            _conversation_pass(env)
        pass_frames = {
            name: pinned.frames()[name] - tick_frames[name]
            for name in tick_frames
        }
    finally:
        pinned.close()
    failures = []
    if tick_frames != {"cache.db": 0, "conversations.db": 0}:
        failures.append(
            f"a no-op tick wrote {tick_frames}:\n" + "\n".join(tick.writes()))
    if pass_frames != {"cache.db": 0, "conversations.db": 0}:
        failures.append(
            f"a no-op conversation pass wrote {pass_frames}:\n"
            + "\n".join(conversation.writes()))
    if failures:
        pytest.fail("\n\n".join(failures), pytrace=False)
    del stats


# ── (d)-(f) cache.db: the accounting cursor, incarnations, one finalization ─


def _quota_record(seconds: int, used: float) -> dict:
    """A quota-only ``token_count``: a weekly window and no spend."""
    reset = int((BASE + dt.timedelta(days=5)).timestamp())
    return _record("event_msg", {
        "type": "token_count",
        "info": {
            "rate_limits": {
                "limit_id": "codex",
                "limit_name": "codex",
                "plan_type": "pro",
                "primary": {
                    "used_percent": float(used),
                    "window_minutes": 10080,
                    "resets_at": reset,
                },
            },
        },
    }, seconds)


def _messages_only(conversation: str, number: int, start: int) -> list[dict]:
    """A user prompt and an answer with no token count: no accounting row."""
    label = f"{conversation}-m{number:04d}"
    return [
        _record("response_item", {
            "content": [{"text": f"Prompt {label}", "type": "input_text"}],
            "phase": "input", "role": "user", "type": "message",
        }, start),
        _record("response_item", {
            "content": [{"text": f"Answer {label}", "type": "output_text"}],
            "phase": "output", "role": "assistant", "type": "message",
        }, start + 1),
    ]


class CacheStore:
    """One cache.db over the shared synthetic ``CODEX_HOME``."""

    _PROBES = """
    CREATE TEMP TABLE IF NOT EXISTS g10_incarnation_writes(op TEXT NOT NULL);
    CREATE TEMP TRIGGER IF NOT EXISTS g10_incarnation_ai
    AFTER INSERT ON codex_file_incarnations BEGIN
        INSERT INTO g10_incarnation_writes VALUES ('insert');
    END;
    CREATE TEMP TRIGGER IF NOT EXISTS g10_incarnation_au
    AFTER UPDATE ON codex_file_incarnations BEGIN
        INSERT INTO g10_incarnation_writes VALUES ('update');
    END;
    """

    def __init__(self, env: Env, name: str) -> None:
        self.env = env
        self.data_dir = env.tmp / name
        self.activate()
        self.conn = env.ns["open_cache_db"]()
        self.conn.executescript(self._PROBES)
        self.conn.commit()

    def activate(self) -> None:
        redirect_paths(
            self.env.ns, self.env.mp, self.data_dir)

    def close(self) -> None:
        self.conn.close()

    def sync(self, **kwargs):
        self.activate()
        self.conn.execute("DELETE FROM g10_incarnation_writes")
        self.conn.commit()
        stats = self.env.cache.sync_codex_cache(self.conn, **kwargs)
        assert stats.files_failed == 0, stats
        return stats

    def change_log(self) -> list[tuple]:
        return self.conn.execute(
            "SELECT mutation_seq, change_kind, source_root_key, source_path "
            "FROM codex_accounting_change_log ORDER BY mutation_seq").fetchall()

    def accounting_seq(self) -> int:
        row = self.conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='codex_accounting_mutation_seq'").fetchone()
        return int(row[0]) if row else 0

    def file_row(self, rollout: Rollout):
        return self.conn.execute(
            "SELECT size_bytes, last_byte_offset, last_native_thread_id "
            "FROM codex_session_files WHERE path=?", (str(rollout.path),),
        ).fetchone()

    def incarnation_writes(self) -> list[str]:
        return [row[0] for row in self.conn.execute(
            "SELECT op FROM g10_incarnation_writes ORDER BY rowid")]

    def accounting(self) -> dict[str, list]:
        """Accounting and quota results on their semantic columns."""
        out: dict[str, list] = {}
        for table, drop in (
            ("codex_session_entries", {"id"}),
            ("quota_window_snapshots", {"id"}),
            ("codex_session_files", {"last_ingested_at"}),
            ("codex_file_incarnations", {"updated_at_utc"}),
            ("codex_file_accounts", {"decided_at_utc"}),
            ("codex_conversation_threads", {"first_seen_utc", "last_seen_utc"}),
        ):
            out[table] = sorted(self.conn.execute(
                f"SELECT {_columns(self.conn, table, drop)} FROM {table}"
            ).fetchall(), key=repr)
        quota = sys.modules["_cctally_quota"]
        out["observations"] = sorted(
            (repr(obs) for obs in quota.load_codex_quota_observations(
                cache_conn=self.conn)))
        return out


def _accounting_rollout(env: Env, name: str, conversation: str) -> Rollout:
    rollout = env.rollout(name, conversation, 2)
    with rollout.path.open("a", encoding="utf-8") as fh:
        fh.write(_lines([_quota_record(rollout.clock, 10.0)]))
    rollout.clock += 1
    return rollout


def test_d_an_append_advances_the_cursor_without_an_accounting_log_entry(env):
    store = CacheStore(env, "store")
    try:
        main = _accounting_rollout(env, "01", "main")
        store.sync()
        before_log = store.change_log()
        before_seq = store.accounting_seq()
        before_row = store.file_row(main)

        # Records with no accounting row: only the cursor moves.
        with main.path.open("a", encoding="utf-8") as fh:
            fh.write(_lines(_messages_only("main", 0, main.clock)))
        main.clock += 2
        store.sync()
        after_row = store.file_row(main)
        assert after_row[1] == main.path.stat().st_size > before_row[1]
        assert store.change_log() == before_log, "no artificial invalidation"
        assert store.accounting_seq() == before_seq

        # A new file still logs.
        other = _accounting_rollout(env, "02", "other")
        store.sync()
        logged = {row[3] for row in store.change_log()[len(before_log):]}
        assert str(other.path) in logged
        after_new = store.change_log()

        # An identity change still logs: the file's terminal thread changes
        # with no accounting row appended.
        with main.path.open("a", encoding="utf-8") as fh:
            fh.write(_lines([_session_meta("main-forked", main.clock)]))
        main.clock += 1
        store.sync()
        assert store.file_row(main)[2] != after_row[2], "thread identity moved"
        logged = [row for row in store.change_log()[len(after_new):]]
        assert [row[3] for row in logged] == [str(main.path)]
        assert store.accounting_seq() > before_seq

        # Accounting and quota results equal a from-zero ingest of the input.
        quota_append = _quota_record(main.clock, 20.0)
        with main.path.open("a", encoding="utf-8") as fh:
            fh.write(_lines(_turn("main", 50, main.clock) + [quota_append]))
        store.sync()
        reference = CacheStore(env, "reference")
        try:
            reference.sync()
            assert_same(store.accounting(), reference.accounting())
        finally:
            reference.close()
    finally:
        store.close()


def test_d_the_cursor_upsert_sets_every_column_of_the_table(env):
    """``INSERT OR REPLACE`` rewrote every column; the upsert must set every
    non-key column too, so no column keeps a stale value it used to reset."""
    store = CacheStore(env, "store")
    try:
        columns = {
            row[1] for row in store.conn.execute(
                "PRAGMA table_info(codex_session_files)")}
        import inspect
        source = inspect.getsource(env.cache._write_codex_file_batch)
        # #968 shares the authoritative statements with legacy callers and
        # the container-aware walks. The latter must cover the entire table;
        # the former deliberately preserves previously accepted evidence.
        statement = env.cache._CODEX_CURSOR_UPSERT_WITH_CONTAINER_SQL
        assert "_CODEX_CURSOR_UPSERT_WITH_CONTAINER_SQL" in source
        assert "ON CONFLICT(path) DO UPDATE SET" in statement
        updated = {
            part.split("=")[0].strip()
            for part in statement.split("DO UPDATE SET", 1)[1].split(",")
        }
        assert updated == columns - {"path"}
        container_columns = {
            name for name, _decl in (
                env.cache._cctally_db_sib._CODEX_CONTAINER_CURSOR_COLUMNS
                + env.cache._cctally_db_sib._CODEX_CONTAINER_CACHE_ONLY_COLUMNS)
        }
        legacy = env.cache._CODEX_CURSOR_UPSERT_SQL
        assert "_CODEX_CURSOR_UPSERT_SQL" in source
        assert "ON CONFLICT(path) DO UPDATE SET" in legacy
        legacy_updated = {
            part.split("=")[0].strip()
            for part in legacy.split("DO UPDATE SET", 1)[1].split(",")
        }
        assert legacy_updated == columns - {"path"} - container_columns
    finally:
        store.close()


def test_e_re_observing_an_unchanged_identity_writes_no_incarnation_row(env):
    store = CacheStore(env, "store")
    try:
        main = _accounting_rollout(env, "01", "main")
        store.sync()
        incarnations = store.conn.execute(
            "SELECT * FROM codex_file_incarnations").fetchall()
        assert incarnations
        env.append(main.name)
        store.sync()
        assert store.file_row(main)[1] == main.path.stat().st_size
        assert store.incarnation_writes() == []
        assert store.conn.execute(
            "SELECT * FROM codex_file_incarnations").fetchall() == incarnations
    finally:
        store.close()


def test_f_a_failing_maintenance_stage_keeps_the_earlier_stages(
    env, monkeypatch, capsys,
):
    """A failing adoption unit rolls back alone: resolution's effects stay,
    reconciliation is skipped while the unit's item remains (recorded owed,
    #980 D4), and the item is still owed, so the next clean sync settles it."""
    store = CacheStore(env, "store")
    try:
        _accounting_rollout(env, "01", "main")
        store.sync()
        stages: list[str] = []
        db = env.cache._cctally_db_sib
        real_resolution = db.backfill_codex_quota_observed_model
        real_reconcile = env.cache.reconcile_codex_window_attribution_spend
        real_adoption = env.cache.apply_codex_window_spend_adoption_unit

        def resolution(conn):
            stages.append("resolution")
            conn.execute(
                "INSERT OR REPLACE INTO cache_meta(key,value) VALUES('g10_stage_1','1')")
            return real_resolution(conn)

        def adoption(conn, **kwargs):
            stages.append("adoption")
            conn.execute(
                "INSERT OR REPLACE INTO cache_meta(key,value) VALUES('g10_stage_2','1')")
            raise sqlite3.OperationalError("g10 injected adoption failure")

        def reconcile(conn, **kwargs):
            stages.append("reconcile")
            conn.execute(
                "INSERT OR REPLACE INTO cache_meta(key,value) VALUES('g10_stage_3','1')")
            return real_reconcile(conn, **kwargs)

        monkeypatch.setattr(db, "backfill_codex_quota_observed_model", resolution)
        monkeypatch.setattr(
            env.cache, "apply_codex_window_spend_adoption_unit", adoption)
        monkeypatch.setattr(
            env.cache, "reconcile_codex_window_attribution_spend", reconcile)
        env.append("01")
        capsys.readouterr()
        stats = store.sync()
        err = capsys.readouterr().err
        assert stages == ["resolution", "adoption"]
        assert stats.maintenance_failed is True
        assert stats.full_walk_complete is False
        assert "[cache-sync] could not adopt Codex window spend: " \
               "g10 injected adoption failure" in err
        meta = dict(store.conn.execute(
            "SELECT key, value FROM cache_meta WHERE key LIKE 'g10_stage_%'"))
        assert meta == {"g10_stage_1": "1"}
        debt = env.cache.load_codex_finalization_debt(store.conn)
        assert debt.first_item() is not None and debt.attribution
        assert store.conn.execute(
            "SELECT 1 FROM cache_meta "
            "WHERE key='dashboard_codex_full_walk_complete'").fetchone() is None
        assert store.conn.execute(
            "SELECT 1 FROM cache_meta WHERE key='codex_ingest_backlog'"
        ).fetchone() is None
        assert not store.conn.in_transaction

        # Recovery: the next clean sync settles the owed item and completes.
        monkeypatch.setattr(
            env.cache, "apply_codex_window_spend_adoption_unit", real_adoption)
        stats = store.sync()
        assert stats.maintenance_failed is False
        assert stats.full_walk_complete is True
        assert stages[-1] == "reconcile"
        assert env.cache.load_codex_finalization_debt(store.conn).empty
        assert store.conn.execute(
            "SELECT 1 FROM cache_meta "
            "WHERE key='dashboard_codex_full_walk_complete'").fetchone() is not None
    finally:
        store.close()


def test_f_the_finalization_commits_once_after_the_last_file(env):
    """W8: resume and backlog state, parse health, the walk's markers, the
    maintenance stages and the completion marker share one commit, and W11
    (Q14) puts the last batch's files in that same commit."""
    store = CacheStore(env, "store")
    try:
        main = _accounting_rollout(env, "01", "main")
        store.sync()
        env.append(main.name)
        statements: list[str] = []
        store.conn.set_trace_callback(statements.append)
        try:
            stats = store.sync()
        finally:
            store.conn.set_trace_callback(None)
        assert stats.files_processed == 1 and stats.full_walk_complete
        heads = [s.lstrip().upper() for s in statements
                 if not s.lstrip().startswith("--")]
        last_cursor = max(
            index for index, head in enumerate(heads)
            if head.startswith("INSERT") and "INTO CODEX_SESSION_FILES" in head)
        first_cursor = min(
            index for index, head in enumerate(heads)
            if head.startswith("INSERT") and "INTO CODEX_SESSION_FILES" in head)
        # A commit before the walk (the attribution rehydration's, when the
        # journal grew) is not the walk's.
        commits = [index for index, head in enumerate(heads)
                   if head.startswith("COMMIT") and index > first_cursor]
        assert len(commits) == 1 and commits[0] > last_cursor, commits
        finalization = [
            index for index, head in enumerate(heads)
            if "CODEX_FINALIZATION_STAGE" in head]
        assert finalization and last_cursor < min(finalization) < commits[0]
    finally:
        store.close()


# ── (l) one accounting transaction per unbudgeted sync (W11) ────────────────


def _commits(statements: list[str]) -> int:
    return sum(
        1 for s in statements
        if s.lstrip().upper().startswith(("COMMIT", "END"))
        and not s.lstrip().startswith("--"))


def _traced_sync(store: CacheStore, **kwargs):
    """One `sync_codex_cache` on the store's connection with every statement
    traced; returns the stats and the trace."""
    store.activate()
    store.conn.execute("DELETE FROM g10_incarnation_writes")
    store.conn.commit()
    statements: list[str] = []
    store.conn.set_trace_callback(statements.append)
    try:
        stats = store.env.cache.sync_codex_cache(store.conn, **kwargs)
    finally:
        store.conn.set_trace_callback(None)
    return stats, statements


def _per_file_control(env: Env, monkeypatch, name: str):
    """A store whose unbudgeted sync commits per file, as before W11: the
    pre-change path kept as the test seam `_CODEX_W11_ENABLED`."""
    store = CacheStore(env, name)
    real = store.sync

    def sync(**kwargs):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(env.cache, "_CODEX_W11_ENABLED", False,
                          raising=False)
            return real(**kwargs)

    store.sync = sync
    return store


def _ledgers(store: CacheStore) -> dict[str, list]:
    """The two change ledgers on their semantic columns (no sequence)."""
    out = {}
    for table in ("codex_accounting_change_log", "quota_window_change_log"):
        columns = _columns(store.conn, table, {"seq", "mutation_seq"})
        out[table] = sorted(store.conn.execute(
            f"SELECT {columns} FROM {table}").fetchall(), key=repr)
    return out


def _three_changed_files(env: Env) -> list[Rollout]:
    return [_accounting_rollout(env, f"l{index}", f"conv-l{index}")
            for index in range(3)]


def _settle(*stores: CacheStore) -> None:
    """Sync twice: the second sync replays the attribution decisions the
    first journaled (its pre-walk rehydration commit), so a measured sync
    afterwards is the steady state."""
    for store in stores:
        store.sync()
        store.sync()


def _append_turn_and_quota(env: Env, rollout: Rollout, used: float) -> None:
    with rollout.path.open("a", encoding="utf-8") as fh:
        fh.write(_lines(
            _turn(rollout.conversation, rollout.next_turn, rollout.clock)
            + [_quota_record(rollout.clock + 7, used)]))
    rollout.next_turn += 1
    rollout.clock += TURN_SPACING


def test_l_an_unbudgeted_sync_over_three_changed_files_commits_once(env):
    store = CacheStore(env, "store")
    try:
        rollouts = _three_changed_files(env)
        _settle(store)
        for rollout in rollouts:
            _append_turn_and_quota(env, rollout, 30.0)
        stats, statements = _traced_sync(store)
        assert stats.files_processed == 3 and stats.files_failed == 0
        assert _commits(statements) == 1, (
            f"{_commits(statements)} commits to cache.db for one tick")
        assert stats.full_walk_complete
    finally:
        store.close()


def test_l_the_hook_budgeted_path_still_commits_per_file(env):
    store = CacheStore(env, "store")
    try:
        rollouts = _three_changed_files(env)
        _settle(store)
        for rollout in rollouts:
            _append_turn_and_quota(env, rollout, 30.0)
        stats, statements = _traced_sync(store, budget_seconds=1e6)
        assert stats.files_processed == 3
        # One commit per file plus the finalization, exactly as before W11.
        assert _commits(statements) == 4, _commits(statements)
    finally:
        store.close()


def test_l_one_transaction_equals_the_per_file_control(env, monkeypatch):
    store = CacheStore(env, "store")
    control = _per_file_control(env, monkeypatch, "control")
    try:
        rollouts = _three_changed_files(env)
        for target in (store, control):
            target.sync()
        steps = (
            lambda: [_append_turn_and_quota(env, r, 40.0) for r in rollouts],
            lambda: rollouts.append(
                _accounting_rollout(env, "l9", "conv-l9")),
            lambda: [env.append(r.name) for r in rollouts[:2]],
        )
        for step in steps:
            step()
            mine = store.sync()
            theirs = control.sync()
            assert (mine.files_processed, mine.rows_changed,
                    mine.files_skipped_unchanged) == (
                theirs.files_processed, theirs.rows_changed,
                theirs.files_skipped_unchanged)
            assert_same(store.accounting(), control.accounting())
            assert_same(_ledgers(store), _ledgers(control))
    finally:
        store.close()
        control.close()


def _inject_second_file_failure(env: Env, patch, failing: str) -> None:
    """Fail the named file's apply after its every DML, on both attempts: the
    late failure G10 (l) injects (before its savepoint is released, or, per
    file, before its commit)."""
    current = {"path": None}
    real_write = env.cache._write_codex_file_batch
    real_bump = env.cache._bump_codex_physical_mutation_seq

    def write(conn, **kwargs):
        current["path"] = kwargs["path_str"]
        try:
            return real_write(conn, **kwargs)
        finally:
            current["path"] = None

    def bump(conn):
        if current["path"] == failing:
            raise sqlite3.OperationalError("g10 injected file failure")
        return real_bump(conn)

    patch.setattr(env.cache, "_write_codex_file_batch", write)
    patch.setattr(env.cache, "_bump_codex_physical_mutation_seq", bump)


def test_l_an_error_in_the_second_file_rolls_back_that_file_alone(
    env, monkeypatch,
):
    store = CacheStore(env, "store")
    control = _per_file_control(env, monkeypatch, "control")
    try:
        rollouts = _three_changed_files(env)
        _settle(store, control)
        for rollout in rollouts:
            _append_turn_and_quota(env, rollout, 50.0)
        before = store.file_row(rollouts[1])
        results = {}
        for name, target in (("store", store), ("control", control)):
            with pytest.MonkeyPatch.context() as patch:
                _inject_second_file_failure(env, patch, str(rollouts[1].path))
                if name == "control":
                    patch.setattr(env.cache, "_CODEX_W11_ENABLED", False,
                                  raising=False)
                target.activate()
                results[name] = env.cache.sync_codex_cache(target.conn)
        mine, theirs = results["store"], results["control"]
        assert mine.files_failed == 1 and mine.files_processed == 2, mine
        assert store.file_row(rollouts[1]) == before, (
            "the failed file's cursor moved")
        for rollout in (rollouts[0], rollouts[2]):
            assert store.file_row(rollout)[1] == rollout.path.stat().st_size
        assert not store.conn.in_transaction
        # Its resolver and statistics state as a per-file walk leaves them.
        for field in ("files_failed", "files_processed", "rows_changed",
                      "lines_seen", "lines_malformed", "token_events_skipped",
                      "skip_reasons"):
            assert getattr(mine, field) == getattr(theirs, field), field
        assert_same(store.accounting(), control.accounting())
        assert_same(_ledgers(store), _ledgers(control))

        # The next clean sync converges with the control's.
        store.sync()
        control.sync()
        assert_same(store.accounting(), control.accounting())
        assert_same(_ledgers(store), _ledgers(control))
    finally:
        store.close()
        control.close()


@pytest.mark.parametrize("failure", ["corruption", "non_database"])
def test_l_a_targeted_batch_that_raises_rolls_back_and_releases_its_flocks(
    env, failure,
):
    """#901 Amendment 19 PR-5. A targeted (``only_paths``) W11 batch that
    raises — SQLite corruption, which the batch re-raises untouched, or a
    non-database exception, which rolls back only the failing file — used to
    leave the batch's transaction open on the caller's connection: a targeted
    call owes no walk marker, so nothing in ``finally`` rolled back, and the
    writer flocks were released over an uncommitted write. The ``finally``
    now rolls back whatever is still open when it is not finalizing: no
    transaction remains, the flocks are free, and the committed state is the
    state before the call."""
    import _cctally_core as core
    import _lib_cache_writer_lock as writer_lock

    store = CacheStore(env, "store")
    try:
        rollouts = _three_changed_files(env)
        _settle(store)
        for rollout in rollouts:
            _append_turn_and_quota(env, rollout, 60.0)
        before_rows = [store.file_row(rollout) for rollout in rollouts]
        before = store.accounting()
        failing = str(rollouts[1].path)
        current = {"path": None}
        real_write = env.cache._write_codex_file_batch
        real_bump = env.cache._bump_codex_physical_mutation_seq
        applied = []

        def write(conn, **kwargs):
            current["path"] = kwargs["path_str"]
            try:
                return real_write(conn, **kwargs)
            finally:
                applied.append(kwargs["path_str"])
                current["path"] = None

        def bump(conn):
            if current["path"] == failing:
                if failure == "corruption":
                    raise sqlite3.DatabaseError(
                        "database disk image is malformed")
                raise RuntimeError("pr5 injected non-database failure")
            return real_bump(conn)

        expected = (sqlite3.DatabaseError if failure == "corruption"
                    else RuntimeError)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(env.cache, "_write_codex_file_batch", write)
            patch.setattr(env.cache, "_bump_codex_physical_mutation_seq", bump)
            store.activate()
            with pytest.raises(expected):
                env.cache.sync_codex_cache(
                    store.conn,
                    only_paths={str(rollout.path) for rollout in rollouts})
        assert applied[:1] == [str(rollouts[0].path)] and failing in applied, (
            "non-vacuity: a file applied in the batch before the failure",
            applied)
        assert not store.conn.in_transaction, "the batch was left open"
        held = writer_lock.acquire_cache_writer_flocks(
            core.CACHE_LOCK_PATH, core.CACHE_LOCK_CODEX_PATH)
        assert held, "the writer flocks are still held"
        writer_lock.release_cache_writer_flocks(held)
        assert [store.file_row(rollout) for rollout in rollouts] == before_rows
        assert_same(store.accounting(), before)
        # The next targeted call applies all three files cleanly.
        stats = store.sync(
            only_paths={str(rollout.path) for rollout in rollouts})
        assert stats.files_processed == 3
        assert all(store.file_row(rollout)[1] == rollout.path.stat().st_size
                   for rollout in rollouts)
    finally:
        store.close()


def _inject_whole_transaction_loss(env: Env, patch, failing: str, *,
                                   times: "int | None") -> dict:
    """G10 (n): lose the whole transaction while the named file is applied —
    a real ``ROLLBACK`` on the batch connection, then a ``DatabaseError`` —
    on its first ``times`` attempts (every attempt for None). Records, per
    loss, whether a transaction was open and how many files had been applied
    before it in that transaction."""
    seen = {"path": None, "applied": [], "losses": []}
    real_write = env.cache._write_codex_file_batch
    real_bump = env.cache._bump_codex_physical_mutation_seq

    def write(conn, **kwargs):
        if not conn.in_transaction:
            seen["applied"] = []
        seen["path"] = kwargs["path_str"]
        try:
            result = real_write(conn, **kwargs)
        finally:
            seen["path"] = None
        seen["applied"].append(kwargs["path_str"])
        return result

    def bump(conn):
        if seen["path"] == failing and (
                times is None or len(seen["losses"]) < times):
            seen["losses"].append(
                (conn.in_transaction, len(seen["applied"])))
            conn.execute("ROLLBACK")
            raise sqlite3.OperationalError(
                "g10 injected whole-transaction loss")
        return real_bump(conn)

    patch.setattr(env.cache, "_write_codex_file_batch", write)
    patch.setattr(env.cache, "_bump_codex_physical_mutation_seq", bump)
    return seen


def _refuse_second_admission(env: Env, patch, writes: list, drops: list,
                             commits: list) -> None:
    """#1187 split mode on a deterministic schedule: a frozen hold clock
    (no isolation), and the writer hold refuses only its first admission
    question, the second file of the walk's batch, so the first commits as
    a prefix. Records each file write, each re-preparation drop and each
    carrying commit's kind and files."""
    patch.setattr(env.cache, "_CODEX_HOLD_CLOCK", lambda: 0.0)
    real_admit = env.cache._CodexWriterHold.admit
    asked = {"n": 0}

    def admit(self, kind, work):
        asked["n"] += 1
        if asked["n"] == 1:
            return False
        return real_admit(self, kind, work)

    def trace(event, *args):
        if event == "prepare_drop":
            drops.append(args[0])

    def postcommit(kind, manifest):
        commits.append((kind, [item["path"]
                               for item in manifest.get("files", ())]))

    real_write = env.cache._write_codex_file_batch

    def write(conn, **kwargs):
        writes.append(kwargs["path_str"])
        return real_write(conn, **kwargs)

    patch.setattr(env.cache._CodexWriterHold, "admit", admit)
    patch.setattr(env.cache, "_CODEX_W11_TRACE", trace, raising=False)
    patch.setattr(env.cache, "_CODEX_HOLD_POSTCOMMIT_HOOK", postcommit,
                  raising=False)
    patch.setattr(env.cache, "_write_codex_file_batch", write)


def _journal(store: CacheStore) -> list:
    """The store's journal records on their stable fields: what replay sees,
    without the content id and with an attribution decision's wall-clock
    stamp dropped (a quota observation's stamp is its capture time)."""
    journal = store.data_dir / ".local" / "share" / "cctally" / "journal"
    out = []
    for segment in sorted(journal.glob("*.jsonl")):
        for line in segment.read_text().splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            record.pop("id", None)
            if record.get("t") == "op":
                record.pop("at", None)
            out.append(json.dumps(record, sort_keys=True))
    return sorted(out)


@pytest.mark.parametrize("mode", ("single", "split"))
@pytest.mark.parametrize("repeat", ("re-preparation-succeeds",
                                    "same-file-fails-again"))
def test_n_a_whole_transaction_loss_in_a_later_file_converges_with_the_control(
    env, monkeypatch, repeat, mode,
):
    """A whole-transaction loss re-prepares the files it undid. #1187 split
    mode (review F3): the walk's writer hold refuses the second file, so the
    first commits as a prefix and the loss strikes a transaction carrying
    the second and third. The prefix must stand, written once, and only the
    two undone files are prepared again; re-applying a committed file would
    publish it twice, dropping the undone one would lose its rows."""
    store = CacheStore(env, "store")
    control = _per_file_control(env, monkeypatch, "control")
    try:
        rollouts = _three_changed_files(env)
        _settle(store, control)
        for rollout in rollouts:
            _append_turn_and_quota(env, rollout, 70.0)
        failing = str(rollouts[2].path)
        times = 1 if repeat == "re-preparation-succeeds" else None
        results, committed, losses = {}, {}, {}
        writes: list = []
        drops: list = []
        commits: list = []
        for name, target in (("store", store), ("control", control)):
            with pytest.MonkeyPatch.context() as patch:
                if name == "store" and mode == "split":
                    _refuse_second_admission(env, patch, writes, drops,
                                             commits)
                seen = _inject_whole_transaction_loss(
                    env, patch, failing, times=times)
                if name == "control":
                    patch.setattr(env.cache, "_CODEX_W11_ENABLED", False,
                                  raising=False)
                target.activate()
                committed[name] = []
                results[name] = env.cache.sync_codex_cache(
                    target.conn, _on_file_committed=committed[name].append)
                losses[name] = seen["losses"]
        mine, theirs = results["store"], results["control"]
        if mode == "split":
            first, second, third = (str(r.path) for r in rollouts)
            assert mine.split_mode, mine
            # The first file committed alone as a prefix, before the loss.
            assert commits[0] == ("w11_prefix", [first]), commits
            # Written once; the two undone files were prepared again.
            assert writes.count(first) == 1, writes
            assert writes.count(second) >= 2, writes
            assert first not in drops and set(drops) >= {second, third}, (
                drops)
        assert losses["store"] and losses["store"][0][0], (
            "the injected loss did not strike an open batch transaction")
        assert losses["store"][0][1] >= 1, (
            "the loss did not strike a later file of the batch",
            losses["store"])
        assert len(losses["store"]) == len(losses["control"]) == (
            1 if times == 1 else 2), losses
        assert not store.conn.in_transaction
        expected_failed = 0 if times == 1 else 1
        assert mine.files_failed == expected_failed, mine
        for field in ("files_failed", "files_processed", "rows_changed",
                      "files_reset_truncated", "lines_seen",
                      "lines_malformed", "token_events_skipped",
                      "skip_reasons"):
            assert getattr(mine, field) == getattr(theirs, field), field
        assert sorted(committed["store"]) == sorted(committed["control"]), (
            "post-commit callbacks differ", committed)
        assert len(committed["store"]) == len(set(committed["store"]))
        for rollout in rollouts:
            assert store.file_row(rollout) == control.file_row(rollout), (
                rollout.name)
        assert_same(store.accounting(), control.accounting())
        assert_same(_ledgers(store), _ledgers(control))
        assert any('"codex-quota"' in record for record in _journal(store)), (
            "non-vacuity: the batch must journal quota observations")
        assert _journal(store) == _journal(control), (
            "the journal appends differ from the per-file control's")

        # Converged: the next clean sync leaves both equal again.
        store.sync()
        control.sync()
        for rollout in rollouts:
            assert store.file_row(rollout) == control.file_row(rollout)
            assert store.file_row(rollout)[1] == rollout.path.stat().st_size
        assert_same(store.accounting(), control.accounting())
        assert_same(_ledgers(store), _ledgers(control))
        assert _journal(store) == _journal(control)
    finally:
        store.close()
        control.close()


# ── #1033: W11's per-file merges with summary-backed anchor seeds ───────────

_FULL_SEED_PREFIX = "SELECT source_path, line_offset, id, resets_at_utc"


def _quota_record_at(seconds: int, used: float, minutes_after: int) -> dict:
    """A quota-only weekly ``token_count`` whose reset is ``minutes_after``
    minutes past the default weekly reset."""
    record = _quota_record(seconds, used)
    primary = record["payload"]["info"]["rate_limits"]["primary"]
    primary["resets_at"] += 60 * minutes_after
    return record


def _evidence_matches_rows(store: CacheStore) -> None:
    """The ready summary equals a Python aggregate of the physical rows."""
    conn = store.conn
    assert conn.execute(
        "SELECT value FROM cache_meta WHERE key='codex_reset_anchor_evidence'"
    ).fetchone() == ("ready",)
    oracle: dict = {}
    for row in conn.execute(
            "SELECT source_root_key, observed_slot, logical_limit_key, "
            "resets_at_utc, source_path, line_offset, id "
            "FROM quota_window_snapshots "
            "WHERE source='codex' AND observed_slot IS NOT NULL"):
        count, minimum = oracle.get(row[:4], (0, tuple(row[4:])))
        oracle[row[:4]] = (count + 1, min(minimum, tuple(row[4:])))
    summary = {row[:4]: (row[4], tuple(row[5:8])) for row in conn.execute(
        "SELECT source_root_key, observed_slot, logical_limit_key, "
        "resets_at_utc, row_count, min_source_path, min_line_offset, min_id "
        "FROM codex_reset_anchor_evidence WHERE stale = 0")}
    assert summary == oracle


def _full_reads(statements: list[str]) -> int:
    return sum(s.startswith(_FULL_SEED_PREFIX) for s in statements)


def _spy_summary_seeds(env: Env, patch) -> list[bool]:
    """Per call of the reset-anchor summary seed, whether it served the group
    (False: it fell back to the full history read)."""
    served: list[bool] = []
    real = env.cache._codex_reset_anchor_summary_seed

    def spy(*args, **kwargs):
        result = real(*args, **kwargs)
        served.append(result is not None)
        return result

    patch.setattr(env.cache, "_codex_reset_anchor_summary_seed", spy)
    return served


@pytest.mark.parametrize("failure", (
    "file-rollback", "transaction-loss", "deferred-loss"))
def test_l_summary_seeded_merges_survive_rollback_like_the_control(
    env, monkeypatch, failure,
):
    """#1033 (W11 with summary seeds): merges lost or duplicated across a
    rolled-back file. l0 gains a reset 20 minutes late (its own component),
    l1 the bridge 10 minutes late (which retires l0's new anchor) and l2 a
    member of l0's component. l1 fails: by a file-level rollback, or by a
    whole-transaction loss that re-prepares the later files. Or, in the
    deferred-file case, the batch is deferred to the finalization transaction
    and that transaction is lost, which withdraws all three files. Every seed
    comes from the evidence summary, whose rows include the batch's
    uncommitted inserts and drop the rolled-back ones, and the stored anchors
    equal the per-file control's, before and after the convergent sync that
    lands the bridge."""
    store = CacheStore(env, "store")
    control = _per_file_control(env, monkeypatch, "control")
    try:
        rollouts = _three_changed_files(env)
        _settle(store, control)
        for rollout, minutes in zip(rollouts, (20, 10, 25)):
            with rollout.path.open("a", encoding="utf-8") as fh:
                fh.write(_lines([_quota_record_at(
                    rollout.clock + 7, 60.0, minutes)]))
            rollout.clock += TURN_SPACING
        failing = str(rollouts[1].path)
        before_rows = [store.file_row(rollout) for rollout in rollouts]
        results, traces, served, losses = {}, {}, {}, {}
        for name, target in (("store", store), ("control", control)):
            if failure == "deferred-loss":
                # The parse-health record is written when absent.
                target.conn.execute(
                    "DELETE FROM cache_meta WHERE key='parse_health_codex'")
                target.conn.commit()
            with pytest.MonkeyPatch.context() as patch:
                if failure == "file-rollback":
                    _inject_second_file_failure(env, patch, failing)
                elif failure == "transaction-loss":
                    _inject_whole_transaction_loss(
                        env, patch, failing, times=None)
                else:
                    losses[name] = _inject_parse_health_transaction_loss(
                        env, patch)
                if name == "control":
                    patch.setattr(env.cache, "_CODEX_W11_ENABLED", False,
                                  raising=False)
                served[name] = _spy_summary_seeds(env, patch)
                target.activate()
                traces[name] = []
                target.conn.set_trace_callback(traces[name].append)
                try:
                    results[name] = env.cache.sync_codex_cache(target.conn)
                finally:
                    target.conn.set_trace_callback(None)
        assert any(served["store"]) and _full_reads(traces["store"]) == 0, (
            served["store"], _full_reads(traces["store"]))
        if failure == "deferred-loss":
            assert losses["store"] == [True], (
                "the injected loss did not strike the deferred batch", losses)
            assert results["store"].files_failed == 3, results["store"]
            assert [store.file_row(r) for r in rollouts] == before_rows, (
                "a withdrawn file's cursor moved")
        else:
            assert results["store"].files_failed == 1, results["store"]
            assert (store.file_row(rollouts[1])
                    == control.file_row(rollouts[1]))
            assert_same(store.accounting(), control.accounting())
        _evidence_matches_rows(store)

        statements: list[str] = []
        store.activate()
        store.conn.set_trace_callback(statements.append)
        with pytest.MonkeyPatch.context() as patch:
            again = _spy_summary_seeds(env, patch)
            try:
                store.sync()
            finally:
                store.conn.set_trace_callback(None)
        control.sync()
        # #973 spec 5.6: with placement active a re-read reading already
        # counted at its key is skipped before any anchor resolution, so the
        # re-sync may seed nothing; whatever it seeds must still come from the
        # summary, never a full history read.
        assert all(again) and _full_reads(statements) == 0, again
        assert_same(store.accounting(), control.accounting())
        _evidence_matches_rows(store)
        anchors = {row[0] for row in store.conn.execute(
            "SELECT DISTINCT canonical_resets_at_utc FROM quota_window_snapshots"
            " WHERE source='codex'")}
        assert len(anchors) == 1, (
            "non-vacuity: the bridge must have merged both components",
            anchors)
    finally:
        store.close()
        control.close()


def _inject_parse_health_transaction_loss(env: Env, patch) -> list:
    """901-QI-001: lose the finalization transaction inside the parse-health
    write — a real ``ROLLBACK`` on the sync connection, then a
    ``DatabaseError``, which `_update_parse_health_meta` swallows. Records,
    per loss, whether a transaction was open when it struck."""
    losses: list[bool] = []
    real_set = env.cache._set_cache_meta

    def set_meta(conn, key, value):
        if key == "parse_health_codex" and not losses:
            losses.append(conn.in_transaction)
            conn.execute("ROLLBACK")
            raise sqlite3.OperationalError(
                "g10 injected finalization transaction loss")
        return real_set(conn, key, value)

    patch.setattr(env.cache, "_set_cache_meta", set_meta)
    return losses


def _full_walk_marker(store: CacheStore) -> bool:
    import _lib_ingest_frontier as frontier

    return store.conn.execute(
        "SELECT 1 FROM cache_meta WHERE key=?",
        (frontier.CODEX_FULL_WALK_COMPLETE_KEY,)).fetchone() is not None


def test_n_a_finalization_transaction_loss_never_publishes_the_last_batch(
    env, monkeypatch,
):
    """901-QI-001. W11's last batch rides W8's finalization transaction.
    When SQLite ended that transaction inside the parse-health write (which
    swallows the error), the next stage opened a new one and the final
    commit published the batch's files — callbacks, statistics and a
    certified full walk — although their rows and cursors were rolled back.
    The lost files are now withdrawn as a crash before the commit would
    leave them, and the next sync ingests them: the end state then equals
    the per-file control's."""
    store = CacheStore(env, "store")
    control = _per_file_control(env, monkeypatch, "control")
    try:
        rollouts = _three_changed_files(env)
        _settle(store, control)
        for rollout in rollouts:
            _append_turn_and_quota(env, rollout, 80.0)
        before_rows = [store.file_row(rollout) for rollout in rollouts]
        before = store.accounting()
        assert _full_walk_marker(store) and _full_walk_marker(control)
        results, committed, losses = {}, {}, {}
        for name, target in (("store", store), ("control", control)):
            # The parse-health record is written when absent (first adoption).
            target.conn.execute(
                "DELETE FROM cache_meta WHERE key='parse_health_codex'")
            target.conn.commit()
            with pytest.MonkeyPatch.context() as patch:
                losses[name] = _inject_parse_health_transaction_loss(env, patch)
                if name == "control":
                    patch.setattr(env.cache, "_CODEX_W11_ENABLED", False,
                                  raising=False)
                target.activate()
                committed[name] = []
                results[name] = env.cache.sync_codex_cache(
                    target.conn, _on_file_committed=committed[name].append)
        mine, theirs = results["store"], results["control"]
        assert losses["store"] == [True] and losses["control"] == [True], (
            "the injected loss did not strike an open finalization", losses)
        assert theirs.files_processed == 3 and len(committed["control"]) == 3, (
            "non-vacuity: the per-file control committed every file")
        assert not store.conn.in_transaction
        # The rolled-back files are neither published nor counted.
        assert committed["store"] == [], (
            "rolled-back files were published", committed["store"])
        # Each withdrawn file reads as failed, so no caller takes the sync
        # for a clean one (901-QI-001).
        assert (mine.files_processed, mine.rows_changed,
                mine.files_failed) == (0, 0, 3), mine
        assert (mine.lines_seen, mine.lines_malformed,
                mine.token_events_skipped, mine.skip_reasons) == (
            0, 0, 0, {}), mine
        assert not mine.full_walk_complete, "a lost batch certified the walk"
        assert not _full_walk_marker(store), (
            "the completion marker survived a lost batch")
        assert [store.file_row(r) for r in rollouts] == before_rows, (
            "a rolled-back file's cursor moved")
        assert_same(store.accounting(), before)

        # The next clean sync ingests them: the end state is the control's.
        again = store.sync()
        assert again.files_processed == 3 and again.full_walk_complete
        control.sync()
        for rollout in rollouts:
            assert store.file_row(rollout) == control.file_row(rollout), (
                rollout.name)
            assert store.file_row(rollout)[1] == rollout.path.stat().st_size
        assert_same(store.accounting(), control.accounting())
        assert_same(_ledgers(store), _ledgers(control))
        assert _full_walk_marker(store) and _full_walk_marker(control)
    finally:
        store.close()
        control.close()


_ACCOUNT_A = "a" * 32
_ACCOUNT_B = "b" * 32
_DAY = 86_400
_MODERN_FULL = (TESTS_DIR / "fixtures" / "codex-parity" / "v1" / "rollouts"
                / "modern-full.jsonl")


def _identify_codex_roots(env: Env, patch, active: dict) -> None:
    """Every Codex root resolves to the identified account ``active["key"]``."""
    cache = env.cache
    patch.setattr(
        cache, "_resolve_codex_account_for_root",
        lambda _root: cache._CodexRootAccount(
            "identified", active["key"],
            {"account_key": active["key"], "natural_id": active["key"]}))


def _attribution(store: CacheStore) -> list[tuple]:
    return sorted(store.conn.execute(
        "SELECT source_path, line_offset, account_key "
        "FROM codex_session_entries").fetchall(), key=repr)


@pytest.mark.parametrize("split", [False, True])
def test_n_a_finalization_loss_keeps_the_adoption_owed_by_committed_batches(
    env, monkeypatch, split,
):
    """901-QI-002. Withdrawing a lost last batch rolled back the whole
    finalization, including the window spend adoption owed by batches that
    had already committed. The next sync visits only the withdrawn tail, whose
    bounded adoption range no longer reaches that historic spend, so it stayed
    unattributed for good while later syncs certified completion. After the
    loss and a clean retry, attribution, costs and completion must equal the
    per-file control's.

    #1187: with split mode off this is today's single mode (the deferred
    tail is withdrawn). With it on, the one-file cap forces split mode: the
    tail commits as a prefix, the lost walk-end transaction aborts the sync
    (`_CodexSplitTransactionLost`, returned as today's lost finalization: a
    failed file and no certified walk; review F9), and the retry settles
    both batches' debt."""
    store = CacheStore(env, "store")
    control = _per_file_control(env, monkeypatch, "control")
    try:
        # Historic spend ingested while the root had no identity: NULL.
        historic = env.rollout("q-historic", "conv-q-historic", 2, start=-_DAY)
        _settle(store, control)
        assert {row[2] for row in _attribution(store)
                if row[0] == str(historic.path)} == {None}
        monkeypatch.setattr(env.cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
        _identify_codex_roots(env, monkeypatch, {"key": _ACCOUNT_A})
        # A committed batch: identified weekly evidence whose nominal range,
        # [BASE - 2 d, BASE + 5 d), holds the historic spend.
        first = env.rollout("q-first", "conv-q-first", 1, start=0)
        with first.path.open("a", encoding="utf-8") as fh:
            fh.write(_lines([_quota_record(first.clock, 20.0)]))
        # The deferred tail, three weeks on: its own adoption range excludes
        # the historic spend.
        tail = env.rollout("q-tail", "conv-q-tail", 1, start=22 * _DAY)
        results = {}
        for name, target in (("store", store), ("control", control)):
            target.conn.execute(
                "DELETE FROM cache_meta WHERE key='parse_health_codex'")
            target.conn.commit()
            with pytest.MonkeyPatch.context() as patch:
                losses = _inject_parse_health_transaction_loss(env, patch)
                if name == "control":
                    patch.setattr(env.cache, "_CODEX_W11_ENABLED", False,
                                  raising=False)
                elif not split:
                    patch.setattr(env.cache, "_CODEX_HOLD_SPLIT_ENABLED",
                                  False)
                target.activate()
                results[name] = env.cache.sync_codex_cache(target.conn)
            assert losses == [True], (name, losses)
        # Non-vacuity: the first batch committed; the tail was withdrawn in
        # single mode and committed as a prefix in split mode.
        assert store.file_row(first)[1] == first.path.stat().st_size
        if split:
            assert store.file_row(tail)[1] == tail.path.stat().st_size
            assert not _full_walk_marker(store)
        else:
            assert store.file_row(tail) is None, "the tail was not withdrawn"
        assert {row[2] for row in _attribution(control)
                if row[0] == str(historic.path)} == {_ACCOUNT_A}, (
            "non-vacuity: the control adopts the historic spend")

        # A clean retry on both.
        store.sync()
        control.sync()
        assert _attribution(store) == _attribution(control), (
            "the adoption owed by a committed batch was lost")
        assert_same(store.accounting(), control.accounting())
        for rollout in (historic, first, tail):
            assert store.file_row(rollout) == control.file_row(rollout)
        assert _full_walk_marker(store) and _full_walk_marker(control)
        mine = results["store"]
        assert mine.files_failed == 1 and not mine.full_walk_complete, mine
        assert not mine.walk_certified, mine
    finally:
        store.close()
        control.close()


class _TailHandler:
    """The handler surface `_qualified_conversation_events` touches."""

    no_sync = False

    def __init__(self) -> None:
        self.responses: list = []
        self.errors: list[str] = []

    def send_response(self, code, message=None) -> None:
        self.responses.append(code)

    def send_header(self, *_args) -> None:
        pass

    def end_headers(self) -> None:
        pass

    def _respond_json(self, code, body) -> None:
        self.responses.append((code, body))

    def log_error(self, fmt, *args) -> None:
        self.errors.append(fmt % args)


def _account_tail_cycle(env: Env, key: str, account: str, path: str,
                        seen: dict, *, inject=None) -> dict:
    """One cycle of the real account-scoped Codex live tail: the dashboard's
    own `_ingest` under the watch kernel's acknowledgement rule. Records the
    ingest's stats, the transcript ingests it ran, the watch's new `seen` and
    whether it emitted."""
    import _lib_conversation_watch as watch

    conv = sys.modules["_cctally_dashboard_conversation"]
    # #787 / #861 spec 5.9: the transcript ingest runs through the request
    # entry, whose body calls the cache module's full function.
    cache = sys.modules["_cctally_cache"]
    real_transcript = cache.sync_codex_conversations
    out: dict = {"transcript": [], "losses": None}

    def transcript(writer, **kwargs):
        out["transcript"].append(sorted(kwargs.get("only_paths") or ()))
        return real_transcript(writer, **kwargs)

    def stream(handler, conn, **kwargs):
        def ingest(changed):
            out["stats"] = kwargs["ingest"](changed)
            return out["stats"]

        probe = kwargs["stat_fn"]
        committed = kwargs["committed_sig"]
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(cache, "sync_codex_conversations", transcript)
            if inject is not None:
                out["losses"] = inject(patch)
            out["seen"], out["emitted"] = watch.watch_step(
                [path], dict(seen), stat_fn=probe, ingest_fn=ingest,
                committed_sig_fn=committed)

    handler = _TailHandler()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(conv, "_run_conversation_events_stream", stream)
        conv._qualified_conversation_events(handler, key, account)
    assert handler.errors == [], handler.errors
    assert handler.responses == [200], handler.responses
    return out


def _tail_state(env: Env, name: str) -> dict:
    redirect_paths(
        env.ns, env.mp, env.tmp / name)
    out = {}
    conn = env.ns["open_conversations_db"]()
    try:
        out["messages"] = sorted(conn.execute(
            "SELECT text, account_key FROM codex_conversation_messages"
        ).fetchall(), key=repr)
        out["events"] = sorted(conn.execute(
            "SELECT DISTINCT account_key FROM codex_conversation_events"
        ).fetchall(), key=repr)
    finally:
        conn.close()
    cache = env.ns["open_cache_db"]()
    try:
        out["entries"] = sorted(cache.execute(
            "SELECT line_offset, total_tokens, account_key "
            "FROM codex_session_entries").fetchall(), key=repr)
        out["files"] = cache.execute(
            "SELECT size_bytes, last_byte_offset FROM codex_session_files"
        ).fetchall()
    finally:
        cache.close()
    return out


def test_n_a_lost_targeted_accounting_batch_holds_the_account_switch_tail(
    env, monkeypatch,
):
    """901-QI-001 (targeted). The account-scoped Codex live tail advances the
    accounting cache first, so transcript ingest never stamps a new account's
    bytes from the previous account's range. When that targeted accounting
    batch lost its finalization transaction, the withdrawal still reported a
    clean ingest: the tail went on to ingest the transcript under the surviving
    A range, stamped B's messages as A, committed its cursor, and the watch
    acknowledged it, so no later accounting retry could repair them.

    #787 / #861 spec 5.9: the tail's accounting now runs through the request
    entry's budgeted walk, which commits the file before its parse-health
    write. The same injected loss therefore rolls back only that write: the
    batch is not lost, B's range is durable before the transcript runs, and
    the tail converges with the control in one cycle. The owner walk's
    withdrawal stays covered by
    ``test_n_a_finalization_transaction_loss_never_publishes_the_last_batch``."""
    active = {"key": _ACCOUNT_A}
    _identify_codex_roots(env, monkeypatch, active)
    rollout = env.sessions / "rollout-switch.jsonl"
    rollout.write_bytes(_MODERN_FULL.read_bytes())
    path = str(rollout)
    env.ns["DashboardHTTPHandler"]  # loads the dashboard siblings
    keys = {}
    for name in ("store", "control"):
        redirect_paths(
            env.ns, env.mp, env.tmp / name)
        cache = env.ns["open_cache_db"]()
        try:
            env.cache.sync_codex_cache(cache)
            keys[name] = cache.execute(
                "SELECT conversation_key FROM codex_conversation_threads"
            ).fetchone()[0]
            cache.execute(
                "DELETE FROM cache_meta WHERE key='parse_health_codex'")
            cache.commit()
        finally:
            cache.close()
        conn = env.ns["open_conversations_db"]()
        try:
            env.cache.sync_codex_conversations(conn)
        finally:
            conn.close()
    assert keys["store"] == keys["control"]
    key = keys["store"]
    seen = {path: ("plain", rollout.stat().st_size)}

    # The account switches, and the rollout grows under B.
    active["key"] = _ACCOUNT_B
    with rollout.open("a", encoding="utf-8") as fh:
        fh.write(_lines([
            {"payload": {"images": [], "local_images": [],
                         "message": "bravo codex tail",
                         "text_elements": [{"text": "bravo codex tail"}],
                         "type": "user_message"},
             "timestamp": "2026-07-14T12:20:00Z", "type": "event_msg"},
            {"payload": {"info": {
                "last_token_usage": {
                    "cached_input_tokens": 0, "input_tokens": 500,
                    "output_tokens": 100, "reasoning_output_tokens": 0,
                    "total_tokens": 600},
                "model_context_window": 272000, "rate_limits": {},
                "total_token_usage": {"total_tokens": 2200}},
                "type": "token_count"},
             "timestamp": "2026-07-14T12:21:00Z", "type": "event_msg"},
        ]))

    redirect_paths(
        env.ns, env.mp, env.tmp / "store")
    lost = _account_tail_cycle(
        env, key, _ACCOUNT_A, path, seen,
        inject=lambda patch: _inject_parse_health_transaction_loss(env, patch))
    assert lost["losses"] == [True], (
        "the injected loss did not strike the targeted accounting batch",
        lost["losses"])
    assert lost["stats"].targeted_clean, (
        "the request walk withdrew a batch its loss did not strike",
        lost["stats"])
    assert lost["transcript"] == [[path]], (
        "the transcript was not ingested after a durable accounting batch",
        lost["transcript"])

    redirect_paths(
        env.ns, env.mp, env.tmp / "control")
    control = _account_tail_cycle(env, key, _ACCOUNT_A, path, seen)
    assert control["stats"].targeted_clean
    assert control["transcript"] == [[path]]
    assert lost["seen"] == control["seen"]
    mine, theirs = _tail_state(env, "store"), _tail_state(env, "control")
    assert ("bravo codex tail", _ACCOUNT_B) in theirs["messages"], (
        "non-vacuity: the control stamps the B tail as B")
    assert mine == theirs


def _inject_planned_losses(env: Env, patch, plan: dict) -> dict:
    """Lose the whole transaction while each planned file is applied, on its
    first ``plan[path]`` attempts (every attempt for None); counts the losses
    per file."""
    seen: dict = {"path": None, "losses": {}}
    real_write = env.cache._write_codex_file_batch
    real_bump = env.cache._bump_codex_physical_mutation_seq

    def write(conn, **kwargs):
        seen["path"] = kwargs["path_str"]
        try:
            return real_write(conn, **kwargs)
        finally:
            seen["path"] = None

    def bump(conn):
        path = seen["path"]
        count = seen["losses"].get(path, 0)
        if path in plan and (plan[path] is None or count < plan[path]):
            seen["losses"][path] = count + 1
            conn.execute("ROLLBACK")
            raise sqlite3.OperationalError("g10 injected planned loss")
        return real_bump(conn)

    patch.setattr(env.cache, "_write_codex_file_batch", write)
    patch.setattr(env.cache, "_bump_codex_physical_mutation_seq", bump)
    return seen["losses"]


def test_l_an_eager_requeue_never_withdraws_a_tail_a_later_slice_committed(
    env, monkeypatch,
):
    """OV-2 (the `_CODEX_W11_EAGER_PREPARE_FOR_TESTS` seam). The last slice of
    a final flush defers its files to the finalization while an earlier slice
    requeued a file. The final flush of the re-prepared files then commits a
    non-last slice, which commits the deferred files too; when its last slice
    applies nothing, the finalization's savepoint check found no savepoint and
    withdrew files that had committed. Callbacks, statistics and the end state
    must equal the per-file control's."""
    store = CacheStore(env, "store")
    control = _per_file_control(env, monkeypatch, "control")
    try:
        rollouts = [_accounting_rollout(env, f"e{index}", f"conv-e{index}")
                    for index in range(4)]
        _settle(store, control)
        for rollout in rollouts:
            _append_turn_and_quota(env, rollout, 60.0)
        plan = {str(rollouts[1].path): 1, str(rollouts[2].path): None}
        results, committed, losses = {}, {}, {}
        for name, target in (("store", store), ("control", control)):
            with pytest.MonkeyPatch.context() as patch:
                losses[name] = _inject_planned_losses(env, patch, plan)
                if name == "store":
                    patch.setattr(
                        env.cache, "_CODEX_W11_EAGER_PREPARE_FOR_TESTS", True,
                        raising=False)
                    patch.setattr(env.cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
                else:
                    patch.setattr(env.cache, "_CODEX_W11_ENABLED", False,
                                  raising=False)
                target.activate()
                committed[name] = []
                results[name] = env.cache.sync_codex_cache(
                    target.conn, _on_file_committed=committed[name].append)
        mine, theirs = results["store"], results["control"]
        assert losses["store"] == losses["control"] == {
            str(rollouts[1].path): 1, str(rollouts[2].path): 2}, losses
        assert not store.conn.in_transaction
        assert sorted(committed["store"]) == sorted(committed["control"]), (
            "post-commit callbacks differ", committed)
        for field in ("files_failed", "files_processed", "rows_changed",
                      "lines_seen", "full_walk_complete"):
            assert getattr(mine, field) == getattr(theirs, field), (
                field, mine, theirs)
        for rollout in rollouts:
            assert store.file_row(rollout) == control.file_row(rollout), (
                rollout.name)
        assert_same(store.accounting(), control.accounting())

        store.sync()
        control.sync()
        for rollout in rollouts:
            assert store.file_row(rollout) == control.file_row(rollout)
        assert_same(store.accounting(), control.accounting())
        assert _full_walk_marker(store) and _full_walk_marker(control)
    finally:
        store.close()
        control.close()


_CACHE_CRASH_CHILD = r"""
import os, sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
import pytest
from conftest import load_script, redirect_paths
import pathlib
os.environ["CODEX_HOME"] = sys.argv[4]
os.environ["CCTALLY_TEST_W9_DISABLE"] = "1"
ns = load_script()
patch = pytest.MonkeyPatch()
patch.setattr(sys.modules["_cctally_update"], "_spawn_detached", lambda command: True)
redirect_paths(ns, patch, pathlib.Path(sys.argv[3]))
import _cctally_cache as cache
cache._CODEX_BATCH_PRECOMMIT_HOOK = lambda: os._exit(19)
conn = ns["open_cache_db"]()
cache.sync_codex_cache(conn)
os._exit(0)
"""


def test_l_a_crash_before_the_commit_leaves_no_file_committed(env):
    store = CacheStore(env, "store")
    try:
        rollouts = _three_changed_files(env)
        _settle(store)
        for rollout in rollouts:
            _append_turn_and_quota(env, rollout, 60.0)
        before = store.accounting()
        before_files = {r.name: store.file_row(r) for r in rollouts}
    finally:
        store.close()

    child = subprocess.run(
        [sys.executable, "-c", _CACHE_CRASH_CHILD, str(TESTS_DIR),
         str(BIN_DIR), str(store.data_dir), str(env.provider)],
        capture_output=True, text=True, timeout=60,
    )
    assert child.returncode == 19, child.stderr[-2000:]

    store = CacheStore(env, "store")
    try:
        assert {r.name: store.file_row(r) for r in rollouts} == before_files
        assert_same(store.accounting(), before)
        retry = store.sync()
        assert retry.files_processed == 3
        reference = CacheStore(env, "reference")
        try:
            reference.sync()
            # The crashed call's journal appends replay idempotently.
            assert_same(store.accounting(), reference.accounting())
        finally:
            reference.close()
    finally:
        store.close()


def _probe_parsing_outside_transactions(env: Env, monkeypatch,
                                        conn: sqlite3.Connection) -> list:
    """Record whether a write transaction was open at every parsed record."""
    seen: list[bool] = []
    real = env.cache._iter_codex_fused_records_with_offsets

    def probe(*args, **kwargs):
        for emission in real(*args, **kwargs):
            seen.append(conn.in_transaction)
            yield emission

    monkeypatch.setattr(env.cache, "_iter_codex_fused_records_with_offsets",
                        probe)
    return seen


def test_l_no_write_transaction_is_open_while_a_file_is_parsed(
    env, monkeypatch,
):
    store = CacheStore(env, "store")
    try:
        rollouts = _three_changed_files(env)
        store.sync()
        for rollout in rollouts:
            _append_turn_and_quota(env, rollout, 70.0)
        seen = _probe_parsing_outside_transactions(env, monkeypatch, store.conn)
        store.sync()
        assert seen and not any(seen), "a record was parsed inside a transaction"
    finally:
        store.close()


#: Bytes of padding that make one appended turn carry about 1.5 MiB.
_MIB = 1024 * 1024


def _pad_turn(env: Env, rollout: Rollout, nbytes: int) -> int:
    """Append one turn whose prompt carries ``nbytes`` of padding."""
    text = _lines(_turn(rollout.conversation, rollout.next_turn,
                        rollout.clock, pad="p" * nbytes))
    with rollout.path.open("a", encoding="utf-8") as fh:
        fh.write(text)
    rollout.next_turn += 1
    rollout.clock += TURN_SPACING
    return len(text.encode("utf-8"))


class W11Trace:
    """The preparation trace W11 emits: each file's preparation start and end,
    each batch's commit, and the release of its prepared records."""

    def __init__(self) -> None:
        self.events: list[tuple] = []

    def __call__(self, *event) -> None:
        self.events.append(event)

    def batches(self) -> list[list[str]]:
        return [list(event[1]) for event in self.events if event[0] == "commit"]

    def violations(self, *, limit_files: int, limit_bytes: int) -> list[str]:
        """Every breach of 901-SR-035's observed preparation bound."""
        problems: list[str] = []
        held: dict[str, int] = {}
        committed_since_release = True
        pending_release = False
        for event in self.events:
            kind = event[0]
            if kind == "prepare_start":
                if pending_release:
                    problems.append(
                        f"{event[1]} prepared before the previous batch's "
                        "records were released")
                held[event[1]] = int(event[2])
                if len(held) > 1 and sum(held.values()) > limit_bytes:
                    problems.append(
                        f"held {sum(held.values())} bytes over {len(held)} "
                        "files, above one batch")
                if len(held) > limit_files:
                    problems.append(f"held {len(held)} files, above one batch")
            elif kind == "prepare_drop":
                held.pop(event[1], None)
            elif kind == "commit":
                for path in event[1]:
                    if path not in held:
                        problems.append(f"{path} committed but never prepared")
                pending_release = True
            elif kind == "release":
                for path in event[1]:
                    held.pop(path, None)
                pending_release = False
        if held:
            problems.append(f"never released: {sorted(held)}")
        return problems


def _bound_case(env: Env, monkeypatch, kind: str):
    """The three bound cases' corpora, synced once and then changed."""
    if kind == "files":
        rollouts = [env.rollout(f"b{index:03d}", f"conv-b{index:03d}", 1)
                    for index in range(65)]
    elif kind == "bytes":
        rollouts = [env.rollout(f"y{index}", f"conv-y{index}", 1)
                    for index in range(3)]
    else:
        rollouts = [env.rollout(f"o{index}", f"conv-o{index}", 1)
                    for index in range(3)]
    return rollouts


def _change_bound_case(env: Env, rollouts: list[Rollout], kind: str) -> None:
    if kind == "files":
        for rollout in rollouts:
            env.append(rollout.name)
    elif kind == "bytes":
        for rollout in rollouts:
            _pad_turn(env, rollout, int(1.5 * _MIB))
    else:
        _pad_turn(env, rollouts[0], 1024)
        _pad_turn(env, rollouts[1], 5 * _MIB)
        _pad_turn(env, rollouts[2], 1024)


@pytest.mark.parametrize("kind, batches", [
    ("files", [64, 1]), ("bytes", [2, 1]), ("oversized", [1, 1, 1]),
])
def test_l_a_large_catch_up_commits_in_bounded_batches(
    env, monkeypatch, kind, batches,
):
    """64 files commit together and a 65th starts a second batch; new input
    crossing 4 MiB splits; a file whose own new input exceeds 4 MiB is applied
    alone. Every batch is prepared with no write transaction open, and the
    result equals the per-file control's."""
    store = CacheStore(env, "store")
    control = _per_file_control(env, monkeypatch, "control")
    try:
        rollouts = _bound_case(env, monkeypatch, kind)
        _settle(store, control)
        _change_bound_case(env, rollouts, kind)
        trace = W11Trace()
        monkeypatch.setattr(env.cache, "_CODEX_W11_TRACE", trace, raising=False)
        seen = _probe_parsing_outside_transactions(env, monkeypatch, store.conn)
        stats, statements = _traced_sync(store)
        monkeypatch.setattr(env.cache, "_CODEX_W11_TRACE", None, raising=False)
        assert stats.files_processed == len(rollouts) and stats.files_failed == 0
        assert [len(batch) for batch in trace.batches()] == batches, (
            trace.batches())
        # #1187: a committing flush enters split mode, whose walk-end and
        # verdict commit after the last batch.
        assert stats.split_mode
        assert _commits(statements) >= len(batches)
        assert seen and not any(seen)
        assert trace.violations(limit_files=64, limit_bytes=4 * _MIB) == []
        control.sync()
        assert_same(store.accounting(), control.accounting())
        assert_same(_ledgers(store), _ledgers(control))
    finally:
        store.close()
        control.close()


@pytest.mark.parametrize("kind", ["files", "bytes"])
def test_l_an_eager_preparation_fails_the_observed_bound(
    env, monkeypatch, kind,
):
    """The oracle is not vacuous: preparing every file first and committing
    bounded slices afterwards (kept as a test seam) breaks the trace bound."""
    store = CacheStore(env, "store")
    try:
        rollouts = _bound_case(env, monkeypatch, kind)
        store.sync()
        _change_bound_case(env, rollouts, kind)
        trace = W11Trace()
        monkeypatch.setattr(env.cache, "_CODEX_W11_TRACE", trace, raising=False)
        monkeypatch.setattr(env.cache, "_CODEX_W11_EAGER_PREPARE_FOR_TESTS",
                            True, raising=False)
        stats = store.sync()
        assert stats.files_processed == len(rollouts)
        assert trace.events, "the seam emitted no trace"
        assert trace.violations(limit_files=64, limit_bytes=4 * _MIB), (
            "an eager preparation passed the bound")
    finally:
        store.close()


def _wal_frames_for_page(db: pathlib.Path, pgno: int, start_frame: int) -> int:
    """WAL frames after ``start_frame`` whose page is ``pgno``."""
    data = pathlib.Path(f"{db}-wal").read_bytes()
    page_size = struct.unpack(">I", data[8:12])[0]
    frame = 32
    count = 0
    index = 0
    while frame + 24 <= len(data):
        if index >= start_frame and struct.unpack(
                ">I", data[frame:frame + 4])[0] == pgno:
            count += 1
        frame += 24 + page_size
        index += 1
    return count


def test_l_replaying_an_unchanged_quota_journal_leaves_sqlite_sequence(env):
    store = CacheStore(env, "store")
    try:
        _three_changed_files(env)
        store.sync()
        import _cctally_journal as journal
        import _lib_journal

        # Decoded exactly as the ingest cycle's step 2 hands them to its cache
        # leg: `(record, segment, offset)` in canonical order.
        records = []
        for seg, off, raw in journal._read_range(
                None, journal.journal_high_water()):
            record = _lib_journal.decode_line(raw)
            if record is not None and journal._is_codex_quota_obs(record):
                records.append((record, seg, off))
        assert records, "the walk journaled its quota observations"
        db = store.data_dir / ".local" / "share" / "cctally" / "cache.db"
        sequence_page = store.conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE name='sqlite_sequence'"
        ).fetchone()[0]
        seq_before = store.conn.execute(
            "SELECT name, seq FROM sqlite_sequence ORDER BY name").fetchall()
        pinned = Pinned(db)
        try:
            start = wal_frames(db)
            assert journal._cache_applier(records) is None
            frames = _wal_frames_for_page(db, sequence_page, start)
        finally:
            pinned.close()
        assert frames == 0, (
            f"an unchanged replay wrote sqlite_sequence ({frames} frame(s))")
        assert store.conn.execute(
            "SELECT name, seq FROM sqlite_sequence ORDER BY name").fetchall() \
            == seq_before
    finally:
        store.close()


# ── (g) writer-owned checkpoints ─────────────────────────────────────────────


MIB = 1024 * 1024


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _wal_module():
    import importlib

    return importlib.import_module("_lib_wal_checkpoint")


@pytest.fixture
def w9(monkeypatch):
    """The W9 module with a fresh per-process registry and an injected clock."""
    monkeypatch.delenv("CCTALLY_TEST_W9_DISABLE", raising=False)
    wal = _wal_module()
    clock = FakeClock()
    monkeypatch.setattr(wal, "CLOCK", clock)
    wal.reset_policies()
    yield wal, clock
    wal.reset_policies()


def _wal_db(path: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS blobs(id INTEGER PRIMARY KEY, b BLOB)")
    conn.commit()
    return conn


def _write_pages(conn: sqlite3.Connection, nbytes: int) -> None:
    conn.execute("INSERT INTO blobs(b) VALUES (randomblob(?))", (int(nbytes),))
    conn.commit()


def _main_file_digest(db_path: pathlib.Path) -> str:
    """The main database file's bytes; a checkpoint is what changes them."""
    return hashlib.sha256(pathlib.Path(db_path).read_bytes()).hexdigest()


def _wal_salt(db_path: pathlib.Path) -> "bytes | None":
    """The WAL header's two salts: a new value is a new WAL generation."""
    try:
        header = pathlib.Path(f"{db_path}-wal").read_bytes()[:32]
    except OSError:
        return None
    return header[16:24] if len(header) == 32 else None


def _shm_backfill(db_path: pathlib.Path) -> tuple[int, int]:
    """(mxFrame, nBackfill) from the wal-index, as the reclaim planner reads it.

    It opens and closes its own descriptor of the -shm. Closing any descriptor
    of a file releases every POSIX lock this process holds on that inode, so
    the read drops this process's SQLite read-mark and dead-man-switch locks on
    the -shm (SQLite's in-process bookkeeping still sees them; another process
    does not). Do not call it while this process holds a lock there that
    another process relies on now or will rely on later, for example while a
    reader of this process is pinned and a child process checkpoints, or is
    yet to start and checkpoint (#1098)."""
    if str(BIN_DIR) not in sys.path:
        # Once per process: an insertion per call grew a worker's sys.path by
        # one entry per poll (#1126 review F7).
        sys.path.insert(0, str(BIN_DIR))
    import _lib_reclaim_planner as planner

    raw = pathlib.Path(f"{db_path}-shm").read_bytes()
    header = planner.parse_wal_index_header(raw[:96])
    order = "<" if sys.byteorder == "little" else ">"
    n_backfill = struct.unpack(order + "I", raw[96:100])[0]
    return header.max_frame, n_backfill


def test_g_the_frame_source_counts_wal_frames_on_this_sqlite(w9, tmp_path):
    wal, _clock = w9
    db = tmp_path / "frames.db"
    conn = _wal_db(db)
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    page = int(conn.execute("PRAGMA page_size").fetchone()[0])
    try:
        assert wal.take_frames(conn) is not None, "the runtime exposes the count"
        for pages in (1, 7, 300):
            before = wal_frames(db)
            _write_pages(conn, pages * page)
            counted = wal.take_frames(conn)
            assert counted == wal_frames(db) - before > pages, (pages, counted)
        # A checkpointed, restarted WAL reuses its file: the length stays while
        # frames are appended, and the counter still counts every one of them.
        assert wal.checkpoint_complete(
            conn.execute("PRAGMA wal_checkpoint(RESTART)").fetchone())
        length = pathlib.Path(f"{db}-wal").stat().st_size
        _write_pages(conn, 40 * page)
        counted = wal.take_frames(conn)
        assert pathlib.Path(f"{db}-wal").stat().st_size == length
        max_frame, _backfill = _shm_backfill(db)
        assert counted == max_frame > 40
        assert wal.take_frames(conn) == 0, "reading consumes the count"
    finally:
        conn.close()


# ── #1136 T1: the retention settlement's counter reads ──────────────────────
# The deletion charge settles to f = CACHE_WRITE read on its own connection:
# a reader that consumed the count, miscounted frames or read another
# connection's handle would settle a charge below the bytes actually written.


def _one_page_db(db: pathlib.Path) -> sqlite3.Connection:
    conn = _wal_db(db)
    conn.execute("CREATE TABLE IF NOT EXISTS one(x INTEGER)")
    conn.execute("INSERT INTO one(x) VALUES (0)")
    conn.commit()
    return conn


def _bump(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE one SET x = x + 1")
    conn.commit()


def test_cache_write_read_without_reset_is_cumulative(w9, tmp_path):
    wal, _clock = w9
    db = tmp_path / "cumulative.db"
    conn = _one_page_db(db)
    try:
        assert wal.reset_cache_writes(conn) is True
        assert wal.read_cache_writes(conn) == 0
        before = wal_frames(db)
        _write_pages(conn, 3 * 4096)
        first = wal.read_cache_writes(conn)
        assert first == wal.read_cache_writes(conn), "a plain read keeps it"
        _bump(conn)
        second = wal.read_cache_writes(conn)
        assert second == wal_frames(db) - before > first > 0
    finally:
        conn.close()


def test_cache_write_counts_wal_frames(w9, tmp_path):
    wal, _clock = w9
    db = tmp_path / "pages.db"
    conn = _one_page_db(db)
    try:
        for commits in (1, 5, 12):
            assert wal.reset_cache_writes(conn)
            before = wal_frames(db)
            for _ in range(commits):
                _bump(conn)
            assert wal.read_cache_writes(conn) == commits
            assert wal_frames(db) - before == commits
    finally:
        conn.close()


def test_reader_refused_under_trace_refs(w9, tmp_path, monkeypatch):
    """A Py_TRACE_REFS build carries two more header pointers, so the W9
    offset would name the wrong word: every read is refused there."""
    wal, _clock = w9
    conn = _one_page_db(tmp_path / "trace.db")
    try:
        assert wal.cache_write_reader_admitted() is True
        monkeypatch.setattr(sys, "getobjects", lambda *a: [], raising=False)
        assert wal.cache_write_reader_admitted() is False
        assert wal.reset_cache_writes(conn) is False
        assert wal.read_cache_writes(conn) is None
        assert wal.handle_total_changes(conn) is None
        assert wal.handle_filename(conn) is None
        assert wal.handle_vfs_name(conn) is None
    finally:
        conn.close()


def test_handle_total_changes_matches_connection(w9, tmp_path):
    wal, _clock = w9
    conn = _one_page_db(tmp_path / "changes.db")
    try:
        for _ in range(3):
            _bump(conn)
        assert wal.handle_total_changes(conn) == conn.total_changes > 0
    finally:
        conn.close()


def test_handle_filename_and_vfs_name(w9, tmp_path):
    wal, _clock = w9
    db = tmp_path / "named.db"
    conn = _one_page_db(db)
    try:
        assert wal.handle_filename(conn) == os.path.realpath(db)
        assert wal.handle_vfs_name(conn) == "unix"
        assert wal.handle_vfs_name(conn) == "unix", "the string is freed"
    finally:
        conn.close()


def _synced_writers(env: Env, tmp_path: pathlib.Path):
    share = _no_op_fixture(env, tmp_path)
    cache_conn = env.ns["open_cache_db"]()
    env.cache.sync_cache(cache_conn)
    env.cache.sync_codex_cache(cache_conn)
    conversations = env.ns["open_conversations_db"]()
    env.cache.sync_claude_conversations(conversations)
    env.cache.sync_codex_conversations(conversations)
    return share, cache_conn, conversations


def _autocheckpoint(conn) -> int:
    return int(conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0])


def test_g_sync_writers_own_their_checkpoints_and_other_connections_do_not(
    env, w9, tmp_path, monkeypatch,
):
    monkeypatch.delenv("CCTALLY_TEST_W9_DISABLE", raising=False)
    share, cache_conn, conversations = _synced_writers(env, tmp_path)
    others = []
    try:
        assert _autocheckpoint(cache_conn) == 0
        assert _autocheckpoint(conversations) == 0
        plain_cache = env.ns["open_cache_db"]()
        plain_conversations = env.ns["open_conversations_db"]()
        reader = env.cache.open_conversations_db_readonly()
        others += [plain_cache, plain_conversations, reader]
        assert [_autocheckpoint(c) for c in others] == [1000, 1000, 1000]
        retention = sys.modules.get("_lib_conversation_retention") or (
            __import__("_lib_conversation_retention"))
        reclaim = retention.open_reclaim_connection(share / "conversations.db")
        deletion = retention.open_deletion_connection(share / "conversations.db")
        others += [reclaim, deletion]
        assert _autocheckpoint(reclaim) == 0, "reclaim keeps its own setting"
        assert _autocheckpoint(deletion) == 1000, "deletion keeps the default"
    finally:
        for conn in others + [cache_conn, conversations]:
            conn.close()


def test_g_without_a_readable_frame_count_the_writer_keeps_the_default(
    env, w9, tmp_path, monkeypatch,
):
    wal, _clock = w9
    monkeypatch.delenv("CCTALLY_TEST_W9_DISABLE", raising=False)
    monkeypatch.setattr(wal, "take_frames", lambda conn, reset=True: None)
    _share, cache_conn, conversations = _synced_writers(env, tmp_path)
    try:
        assert _autocheckpoint(cache_conn) == 1000
        assert _autocheckpoint(conversations) == 1000
    finally:
        cache_conn.close()
        conversations.close()


def test_g_the_test_seam_leaves_every_writer_at_the_default(
    env, w9, tmp_path, monkeypatch,
):
    monkeypatch.setenv("CCTALLY_TEST_W9_DISABLE", "1")
    _share, cache_conn, conversations = _synced_writers(env, tmp_path)
    try:
        assert _autocheckpoint(cache_conn) == 1000
        assert _autocheckpoint(conversations) == 1000
    finally:
        cache_conn.close()
        conversations.close()


def test_g_every_sync_ends_at_a_boundary(env, w9, tmp_path, monkeypatch):
    wal, _clock = w9
    monkeypatch.delenv("CCTALLY_TEST_W9_DISABLE", raising=False)
    calls: list[str] = []
    real = wal.at_boundary

    def spy(conn, **kwargs):
        calls.append(pathlib.Path(conn.execute(
            "PRAGMA database_list").fetchone()[2]).name)
        return real(conn, **kwargs)

    monkeypatch.setattr(wal, "at_boundary", spy)
    _share, cache_conn, conversations = _synced_writers(env, tmp_path)
    try:
        # sync_cache, sync_codex_cache; the Claude pass; the Codex pass and its
        # stale-source prune.
        assert calls.count("cache.db") >= 2
        assert calls.count("conversations.db") >= 3
    finally:
        cache_conn.close()
        conversations.close()


def _prefilled_reset_wal(wal, db: pathlib.Path, nbytes: int) -> int:
    """A WAL grown to ``nbytes`` and then checkpointed and restarted: its file
    keeps that length while the next writer reuses it from the first frame."""
    filler = _wal_db(db)
    filler.execute("PRAGMA wal_autocheckpoint = 0")
    _write_pages(filler, nbytes)
    assert wal.checkpoint_complete(
        filler.execute("PRAGMA wal_checkpoint(RESTART)").fetchone())
    length = pathlib.Path(f"{db}-wal").stat().st_size
    filler.close()  # not the last connection: the caller already holds one
    return length


def test_g_the_size_trigger_checkpoints_at_16_mib_on_a_reused_wal(w9, tmp_path):
    wal, _clock = w9
    db = tmp_path / "size.db"
    writer = _wal_db(db)
    try:
        length = _prefilled_reset_wal(wal, db, 48 * MIB)
        assert wal.arm(writer)
        policy = wal.policy_for(writer)
        attempts_at: list[int] = []
        appended = 0
        real = wal.run_passive_checkpoint

        def spy(conn):
            attempts_at.append(appended)
            return real(conn)

        wal.run_passive_checkpoint = spy
        try:
            while appended <= 34 * MIB:
                _write_pages(writer, MIB)
                appended += wal.take_frames(writer, reset=False) * policy.frame_bytes
                wal.after_commit(writer)
                assert pathlib.Path(f"{db}-wal").stat().st_size == length
        finally:
            wal.run_passive_checkpoint = real
        # No checkpoint below the trigger; one at each 16 MiB of new frames.
        assert len(attempts_at) == 2, attempts_at
        assert 16 * MIB <= attempts_at[0] < 16 * MIB + 2 * MIB
        assert 32 * MIB <= attempts_at[1] < 32 * MIB + 2 * MIB
        assert policy.completions == 2
    finally:
        writer.close()


def test_g_no_checkpoint_at_a_commit_below_the_size_trigger(w9, tmp_path):
    wal, _clock = w9
    db = tmp_path / "small.db"
    writer = _wal_db(db)
    try:
        assert wal.arm(writer)
        for _ in range(8):
            _write_pages(writer, MIB)  # 8 MiB: past SQLite's 1,000-page default
            wal.after_commit(writer)
        policy = wal.policy_for(writer)
        assert policy.attempts == 0 and policy.pending
        max_frame, n_backfill = _shm_backfill(db)
        assert max_frame > 1000 and n_backfill == 0, "nothing was checkpointed"
    finally:
        writer.close()


def test_g_a_boundary_checkpoints_after_60_seconds_with_the_flag_set(w9, tmp_path):
    wal, clock = w9
    db = tmp_path / "timer.db"
    writer = _wal_db(db)
    try:
        assert wal.arm(writer)
        _write_pages(writer, 64 * 1024)
        wal.after_commit(writer)
        policy = wal.policy_for(writer)
        clock.advance(59)
        wal.at_boundary(writer)
        assert policy.attempts == 0
        clock.advance(1)
        wal.at_boundary(writer)
        assert policy.attempts == 1 and not policy.pending
        max_frame, n_backfill = _shm_backfill(db)
        assert max_frame == n_backfill > 0
        # Q14: the timer no longer waits for this process's own flag, so a
        # boundary 60 s after the last attempt attempts again; with every
        # frame already copied the attempt writes nothing.
        main = _main_file_digest(db)
        clock.advance(300)
        wal.at_boundary(writer)
        assert policy.attempts == 2 and not policy.pending
        assert _main_file_digest(db) == main, "nothing to copy, nothing written"
    finally:
        writer.close()


def test_g_a_boundary_60_seconds_after_the_last_attempt_copies_foreign_frames(
    w9, tmp_path,
):
    """Q14: another process's frames (a hook's, cache-sync's) are copied at
    this process's next due boundary although it committed nothing itself."""
    wal, clock = w9
    db = tmp_path / "foreign.db"
    writer = _wal_db(db)
    foreign = _wal_db(db)  # stands for another process's sync writer
    foreign.execute("PRAGMA wal_autocheckpoint = 0")
    try:
        assert wal.arm(writer)
        policy = wal.policy_for(writer)
        _write_pages(foreign, 256 * 1024)
        clock.advance(59)
        wal.at_boundary(writer)
        assert policy.attempts == 0, "the timer counts from the arm"
        max_frame, n_backfill = _shm_backfill(db)
        assert max_frame > n_backfill, "the foreign frames are retained"
        clock.advance(1)
        wal.at_boundary(writer)
        assert policy.attempts == 1 and not policy.pending, policy.last_result
        max_frame, n_backfill = _shm_backfill(db)
        assert max_frame == n_backfill > 0, "the boundary copied them"
    finally:
        foreign.close()
        writer.close()


def test_g_the_timer_thread_copies_retained_frames_without_a_boundary(
    w9, tmp_path, monkeypatch,
):
    """Q14 (901-SR-033): with the keeper open, the policy module's timer
    thread copies frames no boundary reaches, whoever wrote them."""
    wal, clock = w9
    monkeypatch.setattr(wal, "TIMER_INTERVAL_SECONDS", 0.02, raising=False)
    db = tmp_path / "timer-thread.db"
    writer = _wal_db(db)
    assert wal.arm(writer)
    writer.close()  # the sync connection is gone; nothing reaches a boundary
    foreign = _wal_db(db)
    foreign.execute("PRAGMA wal_autocheckpoint = 0")
    try:
        _write_pages(foreign, 256 * 1024)
        max_frame, n_backfill = _shm_backfill(db)
        assert max_frame > n_backfill
        clock.advance(60)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            max_frame, n_backfill = _shm_backfill(db)
            if max_frame == n_backfill:
                break
            time.sleep(0.02)
        assert max_frame == n_backfill > 0, (
            "no timer thread copied the retained frames")
    finally:
        foreign.close()


def test_g_a_pinned_reader_keeps_the_flag_and_an_idle_boundary_drains_later(
    w9, tmp_path,
):
    wal, clock = w9
    db = tmp_path / "pinned.db"
    writer = _wal_db(db)
    reader = sqlite3.connect(db)
    try:
        assert wal.arm(writer)
        _write_pages(writer, 64 * 1024)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM blobs").fetchone()
        _write_pages(writer, 256 * 1024)  # frames the reader's snapshot predates
        wal.after_commit(writer)
        policy = wal.policy_for(writer)
        clock.advance(60)
        wal.at_boundary(writer)
        assert policy.attempts == 1 and policy.pending, policy.last_result
        busy, log, checkpointed = policy.last_result
        assert busy == 0 and 0 <= checkpointed < log
        clock.advance(30)
        wal.at_boundary(writer)
        assert policy.attempts == 1, "no retry sooner than 60 s"
        reader.rollback()
        clock.advance(30)
        wal.at_boundary(writer)  # idle: no commit since the incomplete attempt
        assert policy.attempts == 2 and not policy.pending
        max_frame, n_backfill = _shm_backfill(db)
        assert max_frame == n_backfill > 0, "drained with both connections open"
    finally:
        reader.close()
        writer.close()


@pytest.mark.parametrize("failure", ("busy", "unavailable-counts", "busy-row"))
def test_g_a_failed_attempt_keeps_the_flag_and_retries_60_seconds_later(
    w9, tmp_path, failure,
):
    wal, clock = w9
    db = tmp_path / "failed.db"
    writer = _wal_db(db)
    try:
        assert wal.arm(writer)
        _write_pages(writer, 64 * 1024)
        wal.after_commit(writer)
        policy = wal.policy_for(writer)
        real = wal.run_passive_checkpoint

        def failing(conn):
            if failure == "busy":
                raise sqlite3.OperationalError("database is locked")
            return (0, -1, -1) if failure == "unavailable-counts" else (1, -1, -1)

        wal.run_passive_checkpoint = failing
        try:
            clock.advance(60)
            wal.at_boundary(writer)
            assert policy.attempts == 1 and policy.pending
            clock.advance(59)
            wal.at_boundary(writer)
            assert policy.attempts == 1
        finally:
            wal.run_passive_checkpoint = real
        clock.advance(1)
        wal.at_boundary(writer)  # idle boundary 60 s after the failed attempt
        assert policy.attempts == 2 and not policy.pending
    finally:
        writer.close()


@pytest.mark.parametrize("failure", ("pinned-reader", "busy"))
def test_g_the_size_trigger_does_not_retry_an_unsuccessful_attempt_within_60_s(
    w9, tmp_path, failure,
):
    """901-RW-002. An incomplete or failed PASSIVE reset the frames counted
    since the attempt, so the next 16 MiB of frames size-triggered another
    attempt at once, though W9 says nothing retries sooner than 60 s."""
    wal, clock = w9
    db = tmp_path / "size-retry.db"
    writer = _wal_db(db)
    reader = sqlite3.connect(db)
    real = wal.run_passive_checkpoint
    try:
        assert wal.arm(writer)
        policy = wal.policy_for(writer)
        _write_pages(writer, 64 * 1024)
        wal.after_commit(writer)
        if failure == "pinned-reader":
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM blobs").fetchone()
        else:
            def failing(conn):
                raise sqlite3.OperationalError("database is locked")

            wal.run_passive_checkpoint = failing
        _write_pages(writer, 17 * MIB)
        wal.after_commit(writer)
        assert policy.attempts == 1 and policy.pending, policy.last_result
        clock.advance(30)
        _write_pages(writer, 17 * MIB)
        wal.after_commit(writer)
        assert policy.attempts == 1, (
            "a threshold-sized append retried the unsuccessful attempt "
            "sooner than 60 s")
        clock.advance(29)
        _write_pages(writer, 64 * 1024)
        wal.after_commit(writer)
        assert policy.attempts == 1, "no retry sooner than 60 s"
        if failure == "pinned-reader":
            reader.rollback()
        else:
            wal.run_passive_checkpoint = real
        clock.advance(1)
        _write_pages(writer, 64 * 1024)
        wal.after_commit(writer)
        assert policy.attempts == 2 and not policy.pending, policy.last_result
        # A completed attempt keeps today's size trigger: the next 16 MiB
        # attempts at once.
        _write_pages(writer, 17 * MIB)
        wal.after_commit(writer)
        assert policy.attempts == 3, "the size trigger stopped after a success"
    finally:
        wal.run_passive_checkpoint = real
        reader.close()
        writer.close()


def test_g_two_writer_processes_do_not_both_checkpoint_at_every_boundary(
    w9, tmp_path,
):
    wal, clock = w9
    db = tmp_path / "two.db"
    first, second = _wal_db(db), _wal_db(db)
    try:
        assert wal.arm(first) and wal.arm(second)
        # One policy per process: two independent instances over one file.
        policies = [wal.WalCheckpointPolicy("a"), wal.WalCheckpointPolicy("b")]
        boundaries = 0
        for step in range(25):  # a boundary every 5 s for two minutes
            for conn, policy in zip((first, second), policies):
                _write_pages(conn, 16 * 1024)
                wal.at_boundary(conn, policy=policy)
                boundaries += 1
            clock.advance(5)
        assert boundaries == 50
        assert [p.attempts for p in policies] == [2, 2]
    finally:
        first.close()
        second.close()


def test_g_the_last_connection_to_close_drains_the_wal(w9, tmp_path):
    """Q14: with the keeper open a sync connection's close is not the store's
    last close, so it neither checkpoints nor resets the WAL; the process's
    final keeper close, when it is the last, drains it."""
    wal, _clock = w9
    db = tmp_path / "close.db"
    wal_path = pathlib.Path(f"{db}-wal")
    writer = _wal_db(db)
    assert wal.arm(writer)
    _write_pages(writer, MIB)
    wal.after_commit(writer)
    assert wal_path.stat().st_size > MIB
    salt = _wal_salt(db)
    main = _main_file_digest(db)
    writer.close()
    assert wal_path.stat().st_size > MIB and _wal_salt(db) == salt, (
        "the sync connection's close reset the WAL")
    max_frame, n_backfill = _shm_backfill(db)
    assert max_frame > n_backfill and _main_file_digest(db) == main, (
        "the sync connection's close checkpointed")
    wal.finalize()
    assert not wal_path.exists() or wal_path.stat().st_size == 0
    check = sqlite3.connect(db)
    try:
        assert check.execute("SELECT COUNT(*) FROM blobs").fetchone()[0] == 1
    finally:
        check.close()


# ── #1176 S2: W9 token admission (spec §5.1, §7.1 test 2) ───────────────────


def test_g_an_attempt_in_flight_refuses_the_shrink_admission(w9, tmp_path):
    """Detects: the end-of-sync shrink starting a second PASSIVE while the
    keeper's own PASSIVE is still running (a double completion)."""
    wal, _clock = w9
    db = tmp_path / "inflight.db"
    writer = _wal_db(db)
    real = wal.run_passive_checkpoint
    try:
        assert wal.arm(writer)
        policy = wal.policy_for(writer)
        _write_pages(writer, 17 * MIB)
        assert wal.record_commit(writer)
        seen: list = []

        def in_flight(conn):
            seen.append(policy.begin_attempt("shrink"))
            return real(conn)

        wal.run_passive_checkpoint = in_flight
        wal.checkpoint_if_size_due(db)  # the keeper's size-kind PASSIVE
        wal.run_passive_checkpoint = real
        assert seen == [None], "the shrink was admitted beside the keeper"
        assert policy.attempts == 1 and policy.completions == 1
        token = policy.begin_attempt("shrink")
        assert token is not None, "nothing in flight: the shrink is admitted"
        policy.release_attempt(token)
    finally:
        wal.run_passive_checkpoint = real
        writer.close()


def test_g_a_stale_size_decision_does_not_start_a_second_attempt(
    w9, tmp_path, monkeypatch,
):
    """Detects: a size-due reading taken before another attempt completed
    still starting a PASSIVE (the due predicate is rechecked at admission)."""
    wal, _clock = w9
    db = tmp_path / "stale.db"
    writer = _wal_db(db)
    try:
        assert wal.arm(writer)
        policy = wal.policy_for(writer)
        _write_pages(writer, 17 * MIB)
        assert wal.record_commit(writer)
        real_due = policy.size_due

        def stale_due():
            due = real_due()
            # Another attempt (the finalizer's, say) completes after the
            # reading and before the caller acts on it.
            assert policy.attempt(writer)
            return due

        monkeypatch.setattr(policy, "size_due", stale_due)
        wal.checkpoint_if_size_due(db)
        assert policy.attempts == 1, "the stale size decision attempted again"
        assert policy.begin_attempt("size") is None
    finally:
        writer.close()


def test_g_settlement_publishes_only_the_newest_grant(w9, tmp_path):
    """Detects: an older attempt's late complete result overwriting a newer
    failure's result and cooldown, and a released newer grant discarding an
    older failure (spec §5.1 finish_attempt / release_attempt)."""
    wal, clock = w9
    db = tmp_path / "settle.db"
    writer = _wal_db(db)
    try:
        assert wal.arm(writer)
        policy = wal.policy_for(writer)
        _write_pages(writer, 17 * MIB)
        assert wal.record_commit(writer)

        # Reversed order: the older ordinary grant settles complete after the
        # newer terminal grant failed.
        older = policy.begin_attempt("size")
        newer = policy.begin_attempt("terminal")
        assert older is not None and newer is not None
        assert older.seq < newer.seq
        assert policy.finish_attempt(newer, None) is False
        assert policy.finish_attempt(older, (0, 5, 5)) is True
        assert policy.completions == 1 and not policy.pending
        assert policy.last_result is None, "the older result was published"
        assert policy.last_attempt_unsuccessful, "the newer failure was lost"
        assert policy.begin_attempt("shrink") is None, "cooldown overwritten"

        # A released newer grant leaves the older failure to publish.
        clock.advance(60)
        older = policy.begin_attempt("shrink")
        assert older is not None
        newer = policy.begin_attempt("terminal")
        policy.release_attempt(newer)
        assert policy.finish_attempt(older, (0, 5, 3)) is False
        assert policy.last_result == (0, 5, 3)
        assert policy.last_attempt_unsuccessful
        assert policy.begin_attempt("shrink") is None, "no failure cooldown"
        clock.advance(60)
        token = policy.begin_attempt("shrink")
        assert token is not None
        policy.release_attempt(token)
    finally:
        writer.close()


def test_g_frames_recorded_during_an_attempt_stay_pending(w9, tmp_path):
    """Detects: a complete PASSIVE clearing the pending flag for frames that
    were committed after it began (lost pending frames)."""
    wal, _clock = w9
    db = tmp_path / "pending.db"
    writer = _wal_db(db)
    real = wal.run_passive_checkpoint
    try:
        assert wal.arm(writer)
        policy = wal.policy_for(writer)
        _write_pages(writer, 64 * 1024)
        assert wal.record_commit(writer)

        def frames_meanwhile(conn):
            row = real(conn)
            policy.record_frames(3)
            return row

        wal.run_passive_checkpoint = frames_meanwhile
        assert policy.attempt(writer) is True
        assert policy.pending, "frames recorded in flight were cleared"
        wal.run_passive_checkpoint = real
        assert policy.attempt(writer) is True
        assert not policy.pending
    finally:
        wal.run_passive_checkpoint = real
        writer.close()


def test_g_an_unexpected_exception_releases_its_admission(w9, tmp_path):
    """Detects: a non-``DatabaseError`` from the PASSIVE stranding the
    admission, so no later ordinary attempt or shrink is ever admitted."""
    wal, _clock = w9
    db = tmp_path / "raise.db"
    writer = _wal_db(db)
    real = wal.run_passive_checkpoint
    try:
        assert wal.arm(writer)
        policy = wal.policy_for(writer)
        _write_pages(writer, 17 * MIB)

        def raising(conn):
            raise RuntimeError("not a database error")

        wal.run_passive_checkpoint = raising
        with pytest.raises(RuntimeError):
            wal.after_commit(writer)
        wal.run_passive_checkpoint = real
        assert policy.attempts == 1 and policy.pending
        _write_pages(writer, 17 * MIB)
        wal.after_commit(writer)
        assert policy.attempts == 2 and policy.completions == 1
        token = policy.begin_attempt("shrink")
        assert token is not None, "the raised attempt's admission is stranded"
        policy.release_attempt(token)
    finally:
        wal.run_passive_checkpoint = real
        writer.close()


@pytest.mark.parametrize("kept", (True, False))
def test_g_both_finalizers_attempt_under_a_recent_failure(w9, tmp_path, kept):
    """Detects: the exit drain skipped because an ordinary attempt failed
    moments before and another connection is still open (the terminal kind
    is always admitted)."""
    wal, _clock = w9
    db = tmp_path / "final.db"
    writer = _wal_db(db)
    real = wal.run_passive_checkpoint
    calls: list = []
    try:
        assert wal.arm(writer)
        policy = wal.policy_for(writer)
        _write_pages(writer, 64 * 1024)
        assert wal.record_commit(writer)
        wal.run_passive_checkpoint = lambda conn: (1, -1, -1)
        assert policy.attempt(writer) is False
        assert policy.last_attempt_unsuccessful
        if not kept:
            wal.release(db)
            assert not wal.kept_stores()

        def counting(conn):
            calls.append(conn is writer)
            return real(conn)

        wal.run_passive_checkpoint = counting
        wal.finalize()
        assert calls == [False], "the finalizer's PASSIVE did not run"
        assert policy.completions == 1 and not policy.pending
    finally:
        wal.run_passive_checkpoint = real
        writer.close()


def test_g_the_shrink_still_truncates_and_a_failed_shrink_waits_60_seconds(
    env, w9, tmp_path, monkeypatch,
):
    wal, clock = w9
    monkeypatch.setenv("CCTALLY_TEST_CACHE_WAL_TRIGGER_BYTES", "0")
    db = tmp_path / "shrink.db"
    writer = _wal_db(db)
    reader = sqlite3.connect(db)
    wal_path = pathlib.Path(f"{db}-wal")
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        _write_pages(writer, MIB)
        env.cache._maybe_truncate_wal(writer, db)
        assert wal_path.stat().st_size == 0, "the shrink truncates"

        _write_pages(writer, MIB)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM blobs").fetchone()
        _write_pages(writer, MIB)
        env.cache._maybe_truncate_wal(writer, db)  # the reader blocks it
        assert wal_path.stat().st_size > 0
        reader.rollback()
        clock.advance(30)
        env.cache._maybe_truncate_wal(writer, db)
        assert wal_path.stat().st_size > 0, "a failed shrink waits 60 s"
        clock.advance(30)
        env.cache._maybe_truncate_wal(writer, db)
        assert wal_path.stat().st_size == 0
    finally:
        reader.close()
        writer.close()


# ── #1176 S2: the automatic shrink helper (spec §5.1, §7.1 test 2) ──────────


class _ShrinkProbe:
    """Records the checkpoint connections the helper opens and the calls it
    makes; ``hooks`` maps a SQL fragment to a callable run before it."""

    def __init__(self, env: Env, wal, monkeypatch) -> None:
        self.opened: list = []
        self.passives: list = []
        self.truncates: list = []
        self.statements: list = []
        self.hooks: dict = {}
        probe = self

        class Hooked(sqlite3.Connection):
            def execute(self, sql, *args):
                probe.statements.append(sql)
                for fragment, hook in probe.hooks.items():
                    if fragment in sql:
                        hook()
                return super().execute(sql, *args)

        def connect(key):
            conn = sqlite3.connect(
                pathlib.Path(key).as_uri() + "?mode=rw", uri=True,
                check_same_thread=False, isolation_level=None,
                factory=Hooked)
            probe.opened.append(conn)
            return conn

        real_passive = wal.run_passive_checkpoint
        real_truncate = env.cache._run_wal_truncate

        def passive(conn):
            probe.passives.append(conn)
            return real_passive(conn)

        def truncate(conn, db_path, *, db_label):
            probe.truncates.append(conn)
            return real_truncate(conn, db_path, db_label=db_label)

        monkeypatch.setattr(wal, "_connect_keeper", connect)
        monkeypatch.setattr(wal, "run_passive_checkpoint", passive)
        monkeypatch.setattr(env.cache, "_run_wal_truncate", truncate)

    def all_closed(self) -> bool:
        for conn in self.opened:
            try:
                conn.execute("SELECT 1")
            except sqlite3.ProgrammingError:
                continue
            return False
        return True


def _shrink_writer(db: pathlib.Path) -> sqlite3.Connection:
    writer = _wal_db(db)
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    _write_pages(writer, MIB)
    return writer


def _caller_settings(conn) -> tuple:
    return tuple(conn.execute(f"PRAGMA {name}").fetchone()[0]
                 for name in ("busy_timeout", "synchronous"))


def _quarantine_fence(db) -> pathlib.Path:
    """A pending-quarantine record: a W9 fence that needs no live owner."""
    marker = pathlib.Path(db).with_name(
        f"{pathlib.Path(db).name}.quarantine-pending.json")
    marker.write_text("{}")
    return marker


@pytest.fixture
def shrink_env(env, w9, monkeypatch):
    monkeypatch.setenv("CCTALLY_TEST_CACHE_WAL_TRIGGER_BYTES", "0")
    return env, w9[0], w9[1]


def test_g_a_pinned_old_snapshot_leaves_the_passive_incomplete(
    shrink_env, tmp_path, monkeypatch,
):
    """Detects: a TRUNCATE after an incomplete backfill, or a shrink retried
    sooner than 60 s."""
    env, wal, clock = shrink_env
    probe = _ShrinkProbe(env, wal, monkeypatch)
    db = tmp_path / "old-snapshot.db"
    writer = _shrink_writer(db)
    reader = sqlite3.connect(db)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM blobs").fetchone()
        _write_pages(writer, MIB)
        result = env.cache._auto_wal_shrink(writer, db, db_label="cache.db")
        assert result.outcome == "passive-incomplete", result
        assert result.truncate is None and probe.truncates == []
        assert probe.all_closed()
        reader.rollback()
        clock.advance(59)
        result = env.cache._auto_wal_shrink(writer, db, db_label="cache.db")
        assert result.outcome == "shrink-cooldown"
        assert len(probe.passives) == 1
        clock.advance(1)
        result = env.cache._auto_wal_shrink(writer, db, db_label="cache.db")
        assert result.outcome == "truncated", result
        assert result.truncate.truncated
    finally:
        reader.close()
        writer.close()


def test_g_a_reader_at_the_tip_makes_the_truncate_busy(
    shrink_env, tmp_path, monkeypatch,
):
    """Detects: a busy TRUNCATE waiting on readers, a double completion, or a
    lost shrink cooldown."""
    env, wal, _clock = shrink_env
    probe = _ShrinkProbe(env, wal, monkeypatch)
    db = tmp_path / "tip.db"
    writer = _shrink_writer(db)
    reader = sqlite3.connect(db)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM blobs").fetchone()
        result = env.cache._auto_wal_shrink(writer, db, db_label="cache.db")
        assert result.outcome == "truncate-busy", result
        assert wal.checkpoint_complete(result.passive_row)
        assert result.truncate is not None and result.truncate.busy
        policy = wal.policy_for_path(db)
        assert policy.attempts == 1 and policy.completions == 1
        assert not policy.shrink_allowed()
        assert probe.all_closed() and len(probe.truncates) == 1
    finally:
        reader.close()
        writer.close()


@pytest.mark.parametrize("step", (
    "close-control", "open", "preparation", "passive", "truncate",
    "post-probe"))
def test_g_a_failure_at_any_step_is_contained(
    shrink_env, tmp_path, monkeypatch, step,
):
    """Detects: a shrink failure escaping into the sync, a checkpoint
    connection left open, a failure that records no cooldown, or a caller
    connection left modified or unusable."""
    env, wal, _clock = shrink_env
    probe = _ShrinkProbe(env, wal, monkeypatch)
    db = tmp_path / f"fail-{step}.db"
    writer = _shrink_writer(db)
    writer.execute("PRAGMA busy_timeout=4321")
    before = _caller_settings(writer)
    import _lib_sqlite_close

    def boom(*_args, **_kwargs):
        raise sqlite3.OperationalError(f"injected {step} failure")

    if step == "close-control":
        def control_fails(*_args, **_kwargs):
            raise RuntimeError("injected close-control failure")

        monkeypatch.setattr(_lib_sqlite_close, "set_no_checkpoint_on_close",
                            control_fails)
    elif step == "open":
        monkeypatch.setattr(wal, "_connect_keeper", boom)
    elif step == "preparation":
        probe.hooks["sqlite_master"] = boom
    elif step == "passive":
        monkeypatch.setattr(wal, "run_passive_checkpoint", boom)
    elif step == "truncate":
        monkeypatch.setattr(env.cache, "_run_wal_truncate", boom)
    else:
        real_state = env.cache._wal_file_size_state
        probes = {"n": 0}

        def unreadable_after(path):
            probes["n"] += 1
            if probes["n"] > 1:
                return ("unknown", None)
            return real_state(path)

        monkeypatch.setattr(env.cache, "_wal_file_size_state",
                            unreadable_after)
    try:
        result = env.cache._auto_wal_shrink(writer, db, db_label="cache.db")
        expected = {"passive": "passive-incomplete",
                    "post-probe": "post-size-unknown"}.get(step, "error")
        assert result.outcome == expected, result
        assert probe.all_closed()
        assert not wal.policy_for_path(db).shrink_allowed(), (
            "the failure recorded no shrink cooldown")
        assert _caller_settings(writer) == before
        _write_pages(writer, 1024)
        assert wal._CLOSE_CONTROL is None
    finally:
        writer.close()


@pytest.mark.parametrize("when", (
    "before-first-read", "preparation", "after-passive", "symlink-alias",
    "replaced"))
def test_g_a_fence_or_a_replacement_stops_the_shrink(
    shrink_env, tmp_path, monkeypatch, when,
):
    """Detects: a checkpoint or a TRUNCATE inside a store a repair, a
    keeper-yield request or a quarantine has fenced, or on a replaced file."""
    env, wal, _clock = shrink_env
    probe = _ShrinkProbe(env, wal, monkeypatch)
    db = tmp_path / "fenced.db"
    writer = _shrink_writer(db)
    target = db
    import _lib_sqlite_close

    real_control = _lib_sqlite_close.set_no_checkpoint_on_close
    if when == "before-first-read":
        def control(conn, disabled, **kwargs):
            real_control(conn, disabled, **kwargs)
            _quarantine_fence(db)

        monkeypatch.setattr(_lib_sqlite_close, "set_no_checkpoint_on_close",
                            control)
    elif when == "preparation":
        probe.hooks["sqlite_master"] = lambda: _quarantine_fence(db)
    elif when == "after-passive":
        real_passive = wal.run_passive_checkpoint

        def passive(conn):
            row = real_passive(conn)
            _quarantine_fence(db)
            return row

        monkeypatch.setattr(wal, "run_passive_checkpoint", passive)
    elif when == "symlink-alias":
        alias_dir = tmp_path / "alias"
        alias_dir.mkdir()
        target = alias_dir / "fenced.db"
        target.symlink_to(db)
        _quarantine_fence(target)
    else:
        old = tmp_path / "old.db"

        def control(conn, disabled, **kwargs):
            real_control(conn, disabled, **kwargs)
            if disabled and not old.exists():
                # The store is replaced by a copy (a new inode) after the
                # helper took its identity and before the first read.
                os.replace(db, old)
                db.write_bytes(old.read_bytes())

        monkeypatch.setattr(_lib_sqlite_close, "set_no_checkpoint_on_close",
                            control)
    try:
        result = env.cache._auto_wal_shrink(writer, target,
                                            db_label="cache.db")
        assert result.outcome == "fenced", result
        if when in ("before-first-read", "replaced"):
            assert probe.statements == [], (
                "the connection was read after the fence or replacement")
        assert probe.truncates == []
        if when == "after-passive":
            assert len(probe.passives) == 1
        else:
            assert probe.passives == [], "a PASSIVE ran inside the fence"
        assert probe.all_closed()
        assert wal.policy_for_path(db).shrink_allowed(), (
            "a fence recorded a shrink cooldown")
    finally:
        writer.close()


def test_g_close_control_support_decides_unsupported_or_error(
    shrink_env, tmp_path, monkeypatch,
):
    """Detects: a runtime without close control treated as a retryable
    failure (or the reverse), a read on a connection whose close could
    checkpoint, or the keeper's process latch changed by the shrink."""
    env, wal, _clock = shrink_env
    probe = _ShrinkProbe(env, wal, monkeypatch)
    import _lib_sqlite_close

    db = tmp_path / "control.db"
    writer = _shrink_writer(db)
    real_control = _lib_sqlite_close.set_no_checkpoint_on_close
    try:
        def unsupported(*_args, **_kwargs):
            raise sqlite3.NotSupportedError("no close control here")

        monkeypatch.setattr(_lib_sqlite_close, "set_no_checkpoint_on_close",
                            unsupported)
        result = env.cache._auto_wal_shrink(writer, db, db_label="cache.db")
        assert result.outcome == "unsupported", result
        assert probe.passives == [] and probe.all_closed()
        assert wal.policy_for_path(db).shrink_allowed()
        assert wal._CLOSE_CONTROL is None

        class _Abort(BaseException):
            pass

        def aborts(conn, disabled, **kwargs):
            # One-shot: the interrupt hits the shrink's own close-control
            # call, not the quiet close's call that follows it.
            if kwargs.get("purpose") == "W9 shrink":
                raise _Abort()
            return real_control(conn, disabled, **kwargs)

        # A BaseException (an interrupt, a query-authority violation)
        # propagates and still closes the connection it interrupted.
        monkeypatch.setattr(_lib_sqlite_close, "set_no_checkpoint_on_close",
                            aborts)
        with pytest.raises(_Abort):
            env.cache._auto_wal_shrink(writer, db, db_label="cache.db")
        assert probe.passives == [] and probe.all_closed()
    finally:
        writer.close()


def test_g_a_relative_data_dir_still_opens_the_checkpoint_connection(
    shrink_env, tmp_path, monkeypatch,
):
    """Detects: a relative configured path that ``_connect_keeper`` (which
    needs an absolute key) cannot open, or a checkpoint connection that
    does not run the stores' ``synchronous=NORMAL``."""
    env, wal, _clock = shrink_env
    probe = _ShrinkProbe(env, wal, monkeypatch)
    monkeypatch.chdir(tmp_path)
    data = pathlib.Path("rel-data")
    data.mkdir()
    monkeypatch.setenv("CCTALLY_DATA_DIR", str(data))
    db = data / "cache.db"
    writer = _shrink_writer(db)
    synchronous: list = []
    real_truncate = env.cache._run_wal_truncate

    def truncate(conn, db_path, *, db_label):
        synchronous.append(
            (conn.execute("PRAGMA synchronous").fetchone()[0],
             os.path.isabs(db_path)))
        return real_truncate(conn, db_path, db_label=db_label)

    monkeypatch.setattr(env.cache, "_run_wal_truncate", truncate)
    try:
        result = env.cache._auto_wal_shrink(writer, db, db_label="cache.db")
        assert result.outcome == "truncated", result
        assert synchronous == [(1, True)]
        assert len(probe.opened) == 1 and probe.all_closed()
    finally:
        writer.close()


def test_g_a_recent_unsuccessful_attempt_defers_the_shrink(
    shrink_env, tmp_path, monkeypatch,
):
    """Detects: the shrink retrying through W9's 60 s failure cooldown
    (901-RW-002 through the race), or a deferral extending a cooldown."""
    env, wal, _clock = shrink_env
    db = tmp_path / "deferred.db"
    writer = _shrink_writer(db)
    real = wal.run_passive_checkpoint
    try:
        policy = wal.policy_for_path(db)
        monkeypatch.setattr(wal, "run_passive_checkpoint",
                            lambda conn: (1, -1, -1))
        assert policy.attempt(writer) is False
        monkeypatch.setattr(wal, "run_passive_checkpoint", real)
        probe = _ShrinkProbe(env, wal, monkeypatch)
        result = env.cache._auto_wal_shrink(writer, db, db_label="cache.db")
        assert result.outcome == "w9-deferred", result
        assert probe.passives == [] and probe.all_closed()
        assert policy.shrink_allowed(), "a deferral set the shrink cooldown"
        assert policy.attempts == 1
    finally:
        writer.close()


def test_g_every_sync_tail_reaches_the_shrink_helper(
    env, w9, tmp_path, monkeypatch,
):
    """Detects: a sync tail left on the old in-lock TRUNCATE path, or a
    conversations tail labelled as cache.db."""
    calls: list = []
    real = env.cache._auto_wal_shrink

    def spy(conn, db_path, *, db_label):
        calls.append((pathlib.Path(db_path).name, db_label))
        return real(conn, db_path, db_label=db_label)

    monkeypatch.setattr(env.cache, "_auto_wal_shrink", spy)
    _share, cache_conn, conversations = _synced_writers(env, tmp_path)
    try:
        # sync_cache, sync_codex_cache; the Claude and Codex conversation
        # passes.
        assert calls.count(("cache.db", "cache.db")) == 2, calls
        assert calls.count(
            ("conversations.db", "conversations.db")) == 2, calls
        assert len(calls) == 4, calls
    finally:
        cache_conn.close()
        conversations.close()


# ── #980 Part D: durable, cancellable finalization (spec §4.4, T-D1/T-D2) ───


class _StepClock:
    """A hand-advanced monotonic clock for the walk and finalization."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _historic_spend_then_identified_window(env: Env, store: CacheStore,
                                           monkeypatch) -> Rollout:
    """Historic spend ingested while the root had no identity (NULL), then
    the root identified; returns the historic rollout. A later rollout with
    weekly evidence lets window adoption attribute the historic spend."""
    historic = env.rollout("d-historic", "conv-d-historic", 2, start=-_DAY)
    _settle(store)
    assert {row[2] for row in _attribution(store)
            if row[0] == str(historic.path)} == {None}
    _identify_codex_roots(env, monkeypatch, {"key": _ACCOUNT_A})
    return historic


def _evidence_rollout(env: Env, name: str) -> Rollout:
    rollout = env.rollout(name, f"conv-{name}", 1, start=0)
    with rollout.path.open("a", encoding="utf-8") as fh:
        fh.write(_lines([_quota_record(rollout.clock, 20.0)]))
    rollout.clock += 1
    return rollout


def test_budgeted_finalization_starts_no_stage_past_the_deadline(
    env, monkeypatch,
):
    """#980 RED: a budgeted (5 s) sync ran its whole finalization whatever
    the clock said. The walk now leaves a reserve, a unit is admitted only
    above the settlement floor, and planning that crosses the deadline stops
    the unit; no finalization helper starts past the deadline, and the work
    stays owed for a later call."""
    store = CacheStore(env, "store")
    try:
        rollouts = [_accounting_rollout(env, f"o{index}", f"conv-o{index}")
                    for index in range(4)]
        _settle(store)
        for rollout in rollouts:
            _append_turn_and_quota(env, rollout, 30.0)
        clock = _StepClock()
        timed = pytest.MonkeyPatch()
        timed.setattr(env.cache, "_walk_clock", clock)
        real_write = env.cache._write_codex_file_batch

        def write(conn, **kwargs):
            result = real_write(conn, **kwargs)
            clock.now += 1.125                  # four files: the walk ends at 4.5
            return result

        timed.setattr(env.cache, "_write_codex_file_batch", write)
        adoption = env.cache._lib_codex_account_adoption
        real_plan = adoption.build_spend_adoption_plan
        planned: list[float] = []

        def expensive_plan(*args, **kwargs):
            planned.append(clock.now)
            plan = real_plan(*args, **kwargs)
            clock.now += 0.6
            return plan

        timed.setattr(adoption, "build_spend_adoption_plan", expensive_plan)
        entered: list[tuple[str, float]] = []
        for name in ("apply_codex_window_spend_adoption",
                     "apply_codex_window_spend_adoption_unit",
                     "reconcile_codex_window_attribution_spend"):
            real = getattr(env.cache, name, None)
            if real is None:
                continue

            def wrapped(*args, _name=name, _real=real, **kwargs):
                entered.append((_name, clock.now))
                return _real(*args, **kwargs)

            timed.setattr(env.cache, name, wrapped)
        try:
            stats = store.sync(budget_seconds=5.0)
        finally:
            timed.undo()
        assert planned, "non-vacuity: the finalization planned adoption"
        late = [(name, at) for name, at in entered if at >= 5.0]
        assert late == [], f"finalization stages started past the deadline: {late}"
        assert clock.now < 5.0 + 0.6 + 1e-9
        assert stats.finalization_deferred and not stats.full_walk_complete
        assert not env.cache.load_codex_finalization_debt(store.conn).empty
        store.sync()
        assert env.cache.load_codex_finalization_debt(store.conn).empty
    finally:
        store.close()


def test_a_failed_adoption_is_revisited_for_its_spans(env, monkeypatch):
    """#980 RED: an adoption that failed was never revisited, because the next
    sync's bounded pass only reached the spans that sync wrote. The failed
    unit's debt stays persisted, so a sync with no new data settles it."""
    store = CacheStore(env, "store")
    try:
        historic = _historic_spend_then_identified_window(
            env, store, monkeypatch)
        _evidence_rollout(env, "d-evidence")
        adoption = env.cache._lib_codex_account_adoption

        def failing_plan(*_args, **_kwargs):
            raise sqlite3.OperationalError("injected adoption failure")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(adoption, "build_spend_adoption_plan", failing_plan)
            store.sync()
        assert {row[2] for row in _attribution(store)
                if row[0] == str(historic.path)} == {None}
        store.sync()                            # no new data
        assert {row[2] for row in _attribution(store)
                if row[0] == str(historic.path)} == {_ACCOUNT_A}
        assert _full_walk_marker(store)
    finally:
        store.close()


@pytest.mark.parametrize("split", [False, True])
def test_w11_loss_keeps_committed_batch_debt(env, monkeypatch, split):
    """A W11 withdrawal of the last batch takes that batch's debt with it
    (it lives in the finalization transaction), while the debt of a batch
    that already committed survives into the rerun finalization.

    #1187: in split mode the tail commits as a prefix with its debt, the
    lost walk-end aborts the sync (returned as today's lost finalization;
    review F9), and the next sync settles both batches' debt (none is
    dropped)."""
    store = CacheStore(env, "store")
    try:
        _settle(store)
        monkeypatch.setattr(env.cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
        monkeypatch.setattr(env.cache, "_CODEX_HOLD_SPLIT_ENABLED", split)
        first = _evidence_rollout(env, "w-first")
        tail = env.rollout("w-tail", "conv-w-tail", 1, start=22 * _DAY)
        seen: list[dict] = []
        real_settle = env.cache._codex_settle_finalization

        def settle(conn, **kwargs):
            debt = env.cache.load_codex_finalization_debt(conn)
            seen.append({root: [item.span for item in entries]
                         for root, entries in debt.items.items()})
            return real_settle(conn, **kwargs)

        monkeypatch.setattr(env.cache, "_codex_settle_finalization", settle)
        store.conn.execute(
            "DELETE FROM cache_meta WHERE key='parse_health_codex'")
        store.conn.commit()
        with pytest.MonkeyPatch.context() as patch:
            losses = _inject_parse_health_transaction_loss(env, patch)
            store.activate()
            stats = env.cache.sync_codex_cache(store.conn)
        assert losses == [True]
        assert stats.files_failed >= 1 and not stats.walk_certified, stats
        first_at = BASE + dt.timedelta(minutes=1)   # the first batch's turns
        tail_at = BASE + dt.timedelta(seconds=22 * _DAY)
        if split:
            assert store.file_row(tail)[1] == tail.path.stat().st_size
            assert seen == [], "the lost walk-end settled nothing"
            store.sync()
            spans = [span for entries in seen[0].values() for span in entries]
            assert any(low <= first_at <= high for low, high in spans), seen
            assert any(low <= tail_at <= high for low, high in spans), seen
            return
        assert store.file_row(tail) is None, "the tail was not withdrawn"
        assert len(seen) >= 2, "non-vacuity: the finalization was rerun"
        rerun = seen[-1]
        spans = [span for entries in rerun.values() for span in entries]
        assert any(low <= first_at <= high for low, high in spans), rerun
        assert not any(high >= tail_at for _low, high in spans), rerun
    finally:
        store.close()


def test_full_walk_complete_withheld_while_debt_remains_walk_certified_unaffected(
    env, monkeypatch,
):
    """A clean walk whose finalization could not be admitted is certified
    (``walk_certified``) but not complete while its debt remains."""
    store = CacheStore(env, "store")
    try:
        rollouts = [_accounting_rollout(env, f"c{index}", f"conv-c{index}")
                    for index in range(4)]
        _settle(store)
        for rollout in rollouts:
            _append_turn_and_quota(env, rollout, 30.0)
        clock = _StepClock()
        real_write = env.cache._write_codex_file_batch

        def write(conn, **kwargs):
            result = real_write(conn, **kwargs)
            clock.now += 1.2                    # the walk ends at 4.8
            return result

        with pytest.MonkeyPatch.context() as timed:
            timed.setattr(env.cache, "_walk_clock", clock)
            timed.setattr(env.cache, "_write_codex_file_batch", write)
            stats = store.sync(budget_seconds=5.0)
        assert stats.files_processed == 4
        assert stats.walk_certified is True
        assert stats.finalization_deferred is True
        assert stats.full_walk_complete is False
        assert stats.full_walk_debt_only is False
        assert not env.cache.load_codex_finalization_debt(store.conn).empty
        assert not _full_walk_marker(store)
        stats = store.sync()
        assert stats.full_walk_complete and _full_walk_marker(store)
    finally:
        store.close()


def _cache_db_path(store: CacheStore) -> pathlib.Path:
    store.activate()
    return pathlib.Path(store.env.ns["_cctally_core"].CACHE_DB_PATH)


def _grow_cache_wal(store: CacheStore) -> None:
    """Push cache.db's ``-wal`` past the REAL truncate trigger (64 MiB)."""
    trigger = store.env.cache.CACHE_WAL_CHECKPOINT_TRIGGER_BYTES
    store.conn.execute("PRAGMA wal_autocheckpoint=0")
    store.conn.execute("CREATE TABLE IF NOT EXISTS d5_pad(b BLOB)")
    store.conn.executemany(
        "INSERT INTO d5_pad VALUES (zeroblob(?))",
        [(1024 * 1024,)] * (trigger // (1024 * 1024) + 8))
    store.conn.commit()
    assert store.env.cache._wal_file_size(_cache_db_path(store)) > trigger


def _owed_store(env: Env, monkeypatch) -> CacheStore:
    """A store whose budgeted sync met both owed-maintenance gates."""
    store = CacheStore(env, "store")
    rollouts = _three_changed_files(env)
    _settle(store)
    assert store.change_log(), "non-vacuity: prunable change-log rows"
    # Past the retained tail: every existing row is at or below the cutoff.
    store.conn.execute(
        "UPDATE cache_meta SET value='60000' "
        "WHERE key='codex_accounting_mutation_seq'")
    store.conn.commit()
    _grow_cache_wal(store)
    for rollout in rollouts:
        _append_turn_and_quota(env, rollout, 30.0)
    return store


def test_budgeted_sync_records_owed_wal_and_prune(env, monkeypatch):
    """#980 T-D2 RED: the budgeted (hook) call ran the WAL TRUNCATE and the
    change-log prune inline. It now records both as owed maintenance and
    requests the executor."""
    store = _owed_store(env, monkeypatch)
    try:
        calls: list[str] = []
        requested: list[str] = []
        real_truncate = env.cache._run_wal_truncate
        real_prune = env.cache._prune_codex_accounting_change_log

        real_shrink = env.cache._auto_wal_shrink

        def truncate(*args, **kwargs):
            calls.append("truncate")
            return real_truncate(*args, **kwargs)

        def shrink(*args, **kwargs):
            calls.append("shrink")
            return real_shrink(*args, **kwargs)

        def prune(*args, **kwargs):
            calls.append("prune")
            return real_prune(*args, **kwargs)

        monkeypatch.setattr(env.cache, "_run_wal_truncate", truncate)
        monkeypatch.setattr(env.cache, "_auto_wal_shrink", shrink)
        monkeypatch.setattr(
            env.cache, "_prune_codex_accounting_change_log", prune)
        monkeypatch.setattr(env.cache, "_request_codex_drain_worker",
                            lambda command: requested.append(command) or "x")
        stats = store.sync(budget_seconds=5.0)
        assert stats.files_processed == 3
        assert calls == [], calls
        assert env.cache.load_codex_owed_maintenance(store.conn) == {
            "wal_truncate": True, "change_log_prune": True}
        assert store.conn.execute(
            "SELECT COUNT(*) FROM codex_accounting_change_log "
            "WHERE mutation_seq <= 10000").fetchone()[0] > 0
        assert env.cache.CODEX_PRUNE_DRAIN_COMMAND in requested
    finally:
        store.close()


def test_executor_runs_owed_units_with_admission_and_clear_on_success(
    env, monkeypatch,
):
    """#980 T-D2: the executor runs each owed unit after its own admission,
    yields to a waiting request between units and clears a flag only on
    success. #1176 S2: a busy checkpoint is deferred, never retried in the
    same invocation, and a later invocation clears it (spec §7.1 test 4)."""
    import _lib_codex_drain_admission as adm

    store = _owed_store(env, monkeypatch)
    try:
        store.sync(budget_seconds=5.0)
        cache = env.cache
        assert cache.load_codex_owed_maintenance(store.conn) == {
            "wal_truncate": True, "change_log_prune": True}
        app_dir = env.ns["_cctally_core"].APP_DIR
        published: list[str] = []

        def request_after_first_unit():
            if not published:
                published.append(adm.publish_waiting_request(
                    app_dir, root_keys=["any"]))

        monkeypatch.setattr(adm, "_after_finish", request_after_first_unit)
        result = cache.run_codex_prune_drain(wait_for_requests=False)
        assert published and result.yielded == 1 and result.owed_units == 1
        assert cache.load_codex_owed_maintenance(store.conn) == {
            "wal_truncate": True, "change_log_prune": False}
        assert store.conn.execute(
            "SELECT COUNT(*) FROM codex_accounting_change_log "
            "WHERE mutation_seq <= 10000").fetchone()[0] == 0
        assert cache._wal_file_size(_cache_db_path(store)) > (
            cache.CACHE_WAL_CHECKPOINT_TRIGGER_BYTES)

        # The waiting request is served; a reader at the WAL tip makes the
        # TRUNCATE busy: the debt stays owed, the unit is not retried in this
        # invocation (no poll sleep) and the exit reports the debt.
        monkeypatch.setattr(adm, "_after_finish", None)
        for request in (app_dir / adm.REQUEST_DIR_NAME).glob("req-*.json"):
            request.unlink()
        outcomes: list[str] = []
        real_shrink = cache._auto_wal_shrink

        def shrink(*args, **kwargs):
            result = real_shrink(*args, **kwargs)
            outcomes.append(result.outcome)
            return result

        monkeypatch.setattr(cache, "_auto_wal_shrink", shrink)
        sleeps: list[float] = []
        monkeypatch.setattr(adm, "_sleep", sleeps.append)
        reader = sqlite3.connect(str(_cache_db_path(store)))
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
        try:
            result = cache.run_codex_prune_drain(wait_for_requests=False)
        finally:
            reader.close()
        assert outcomes == ["truncate-busy"], outcomes
        assert sleeps == [], "the deferred checkpoint was retried"
        assert result.owed_units == 0 and result.yielded == 0
        assert result.work_remaining is True
        assert cache.load_codex_owed_maintenance(store.conn) == {
            "wal_truncate": True, "change_log_prune": False}

        # A later invocation, with the reader gone, drains and clears it.
        result = cache.run_codex_prune_drain(wait_for_requests=False)
        assert outcomes[-1] == "truncated", outcomes
        assert result.owed_units == 1 and result.yielded == 0
        assert cache.load_codex_owed_maintenance(store.conn) == {
            "wal_truncate": False, "change_log_prune": False}
        assert cache._wal_file_size(_cache_db_path(store)) < (
            cache.CACHE_WAL_CHECKPOINT_TRIGGER_BYTES)
    finally:
        store.close()


def test_a_deferred_wal_shrink_stays_blocked_through_the_continuation(
    env, monkeypatch,
):
    """#1176 S2 spec §7.1 test 4. Detects: a polling retry of a deferred
    checkpoint within one invocation, including through the settlement's
    continuation phase, which shares the run's blocked kinds."""
    store = _owed_store(env, monkeypatch)
    try:
        store.sync(budget_seconds=5.0)
        cache = env.cache
        cache._write_codex_quota_settlement_owed("test")
        units: list[str] = []
        phases: list[int] = []
        real_unit = cache._run_codex_executor_unit
        real_phase = cache._run_codex_prune_drain_phase

        def unit(conn, kind):
            units.append(kind)
            return real_unit(conn, kind)

        def phase(*args, **kwargs):
            phases.append(1)
            return real_phase(*args, **kwargs)

        monkeypatch.setattr(cache, "_run_codex_executor_unit", unit)
        monkeypatch.setattr(cache, "_run_codex_prune_drain_phase", phase)
        reader = sqlite3.connect(str(_cache_db_path(store)))
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
        try:
            result = cache.run_codex_prune_drain(
                wait_for_requests=False, settle_projection=True)
        finally:
            reader.close()
        assert len(phases) == 2, "non-vacuity: the continuation phase ran"
        assert units.count("wal_truncate") == 1, units
        assert result.work_remaining is True
        assert cache.load_codex_owed_maintenance(store.conn)["wal_truncate"]
    finally:
        store.close()


@pytest.mark.parametrize("when", ("before", "after"))
def test_an_unreadable_wal_size_keeps_the_wal_debt(env, monkeypatch, when):
    """#1176 S2 spec §7.1 test 4. Detects: shrink debt cleared without a
    drain when the sidecar's size cannot be read before or after the
    TRUNCATE (the old probe read every OSError as an empty WAL)."""
    store = _owed_store(env, monkeypatch)
    try:
        store.sync(budget_seconds=5.0)
        cache = env.cache
        assert cache.load_codex_owed_maintenance(store.conn)["wal_truncate"]
        real_state = cache._wal_file_size_state
        probes = {"n": 0}

        def unreadable(path):
            probes["n"] += 1
            if when == "before" or probes["n"] > 1:
                return ("unknown", None)
            return real_state(path)

        monkeypatch.setattr(cache, "_wal_file_size_state", unreadable)
        ok, _cleared = cache._run_codex_executor_unit(
            store.conn, "wal_truncate")
        assert ok is False
        assert probes["n"] == (1 if when == "before" else 2)
        assert cache.load_codex_owed_maintenance(store.conn)["wal_truncate"]
    finally:
        store.close()


# ── #1106: a competing cache.db writer during Codex ingest ──────────────────
#
# Spec docs/superpowers/specs/2026-12-11-1106-codex-ingest-busy-design.md §7.
# The instrument is function-scoped: a trace callback on the ingest
# connection only, and a real second connection to the same cache.db as the
# competing writer (no flock, no process-wide `sqlite3.connect` patch).

_1106_START = dt.datetime(2026, 7, 1, tzinfo=dt.timezone.utc)
_1106_END = dt.datetime(2026, 8, 1, tzinfo=dt.timezone.utc)


def _sql_head(sql: str) -> str:
    return sql.lstrip().upper()


def _is_dml(sql: str) -> bool:
    return _sql_head(sql).startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))


def _is_read(sql: str) -> bool:
    return _sql_head(sql).startswith(("SELECT", "WITH"))


def _busy_error() -> sqlite3.OperationalError:
    """A busy-coded error carrying SQLite's code, as SQLite raises it."""
    exc = sqlite3.OperationalError("database is locked")
    exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
    exc.sqlite_errorname = "SQLITE_BUSY"
    return exc


@dataclass
class _TracedTransaction:
    opener: "str | None"
    statements: list
    read: bool = False
    wrote: bool = False
    #: Competitor commits that landed after the first read, before the first
    #: write: the stale-snapshot race (#1106 5.2).
    landed_after_read: int = 0
    #: Competitor attempts refused before the first write: the transaction
    #: already held the write lock.
    refused_before_write: int = 0

    def has(self, marker: str) -> bool:
        return any(marker in sql for sql in self.statements)

    @property
    def raced(self) -> bool:
        return self.wrote and self.landed_after_read > 0


class Competitor:
    """#1106 T1 instrument: a competing cache.db writer on a real second
    connection, driven from the ingest connection's trace callback.

    ``race`` attempts one committed ``cache_meta`` upsert before every ingest
    statement (busy timeout 0, a refusal is recorded, never raised).
    ``hold`` takes ``BEGIN IMMEDIATE`` when armed and releases it from a
    timer started at the ingest connection's next write-lock acquisition
    attempt."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        path = [row[2] for row in conn.execute("PRAGMA database_list")
                if row[1] == "main"][0]
        self.raw = sqlite3.connect(path, isolation_level=None, timeout=0,
                                   check_same_thread=False)
        self.raw.execute("PRAGMA busy_timeout = 0")
        self.mode: "str | None" = None
        self.transactions: list[_TracedTransaction] = []
        self._open: "_TracedTransaction | None" = None
        self._previous: "str | None" = None
        self.attempts = 0
        self.landed = 0
        # hold mode
        self.holding = False
        self.hold_seconds = 0.2
        self.attempt_sql: "str | None" = None
        self.attempt_at: "float | None" = None
        self.after_attempt_at: "float | None" = None
        self.released_at: "float | None" = None
        self._timer = None

    # -- the competitor --------------------------------------------------------

    def _commit_once(self) -> bool:
        self.attempts += 1
        try:
            self.raw.execute(
                "INSERT OR REPLACE INTO cache_meta(key, value) "
                "VALUES ('competitor_1106', ?)", (str(self.attempts),))
        except sqlite3.OperationalError:
            return False
        self.landed += 1
        return True

    def hold(self) -> None:
        self.raw.execute("BEGIN IMMEDIATE")
        self.holding = True

    def release(self) -> None:
        if self.holding:
            self.raw.execute("ROLLBACK")
            self.holding = False
            self.released_at = time.monotonic()

    # -- the trace -------------------------------------------------------------

    def _classify(self, txn: _TracedTransaction, sql: "str | None") -> None:
        if sql is None:
            return
        if _is_dml(sql):
            txn.wrote = True
        elif _is_read(sql) and not txn.wrote:
            txn.read = True

    def __call__(self, sql: str) -> None:
        if sql.lstrip().startswith("--"):
            return  # a trigger program of the statement already traced
        open_now = self.conn.in_transaction
        if self._open is not None and not open_now:
            self.transactions.append(self._open)
            self._open = None
        if self._open is None and open_now:
            self._open = _TracedTransaction(self._previous, [])
            if self._previous is not None:
                self._open.statements.append(self._previous)
            self._classify(self._open, self._previous)
        txn = self._open
        if self.mode == "race":
            landed = self._commit_once()
            if txn is not None and not txn.wrote:
                if landed and txn.read:
                    txn.landed_after_read += 1
                if not landed:
                    txn.refused_before_write += 1
        elif self.mode == "hold":
            if self.attempt_at is not None and self.after_attempt_at is None:
                self.after_attempt_at = time.monotonic()
            if (self.holding and self.attempt_at is None and (
                    _sql_head(sql).startswith("BEGIN IMMEDIATE")
                    or _is_dml(sql))):
                import threading
                self.attempt_sql = sql
                self.attempt_at = time.monotonic()
                self._timer = threading.Timer(self.hold_seconds, self.release)
                self._timer.start()
        if txn is not None and txn.statements[-1:] != [sql]:
            txn.statements.append(sql)
            self._classify(txn, sql)
        self._previous = sql

    def __enter__(self) -> "Competitor":
        self.conn.set_trace_callback(self)
        return self

    def __exit__(self, *exc) -> None:
        self.conn.set_trace_callback(None)
        self.mode = None
        if self._open is not None:
            self.transactions.append(self._open)
            self._open = None
        if self._timer is not None:
            self._timer.join()
        self.release()

    def close(self) -> None:
        self.release()
        self.raw.close()

    def with_marker(self, marker: str) -> list[_TracedTransaction]:
        return [txn for txn in self.transactions if txn.has(marker)]


def _1106_rollouts(env: Env, count: int) -> list[Rollout]:
    return [_accounting_rollout(env, f"r{index}", f"conv-r{index}")
            for index in range(count)]


def _entry_rows(store: CacheStore) -> dict[str, list]:
    """Accounting rows per source path, on their semantic columns."""
    out: dict[str, list] = {}
    for row in store.conn.execute(
            "SELECT source_path, line_offset, timestamp_utc, model, "
            "input_tokens, output_tokens, total_tokens "
            "FROM codex_session_entries ORDER BY source_path, line_offset"):
        out.setdefault(row[0], []).append(row)
    return out


def _debt_value(conn: sqlite3.Connection) -> "str | None":
    row = conn.execute("SELECT value FROM cache_meta WHERE key = ?",
                       ("codex_finalization_debt",)).fetchone()
    return None if row is None else str(row[0])


@pytest.mark.parametrize("store_state", ["cold", "delta"])
def test_1106_t1a_a_racing_writer_never_breaks_the_batch_transaction(
        env, store_state):
    """#1106 T1(a). Detects: a competing cache.db writer makes Codex totals
    fail or come out partial, because the W11 batch transaction opened with a
    deferred BEGIN read the barrier first and could not upgrade its stale
    snapshot (`SQLITE_BUSY_SNAPSHOT`), which the per-file arm turned into a
    skipped file and the carried finalization into an untyped error."""
    store = CacheStore(env, "store")
    reference = CacheStore(env, "reference")
    competitor = Competitor(store.conn)
    try:
        rollouts = _1106_rollouts(env, 4)
        if store_state == "delta":
            store.sync()
            reference.sync()
            for rollout in rollouts:
                _append_turn_and_quota(env, rollout, 20.0)
        store.activate()
        error = None
        stats = None
        with competitor:
            competitor.mode = "race"
            try:
                stats = env.cache.sync_codex_cache(store.conn)
            except sqlite3.Error as exc:
                error = exc
        reference.sync()
        batches = competitor.with_marker("codex_w11_file")
        assert batches, "no W11 batch transaction was traced"
        raced = [txn for txn in batches if txn.raced]
        assert not raced, (
            "a competitor commit landed inside the batch transaction after "
            f"its first read and before its first write (opened by "
            f"{raced[0].opener!r}), so its write met a stale snapshot")
        assert error is None, f"the sync raised {error!r}"
        assert stats.files_failed == 0, stats
        assert competitor.landed, "the competitor never committed"
        assert any(txn.refused_before_write for txn in batches), (
            "no competitor attempt was refused between the batch's "
            "BEGIN IMMEDIATE and its first write")
        assert_same(store.accounting(), reference.accounting())
    finally:
        competitor.close()
        store.close()
        reference.close()


def test_1106_t1b_a_held_writer_is_waited_for_within_the_busy_timeout(env):
    """#1106 T1(b). Detects: a writer that holds cache.db for a moment makes
    Codex ingest fail at once instead of waiting within the busy timeout (a
    deferred transaction's upgrade never invokes the busy handler)."""
    store = CacheStore(env, "store")
    reference = CacheStore(env, "reference")
    competitor = Competitor(store.conn)
    try:
        rollouts = _1106_rollouts(env, 2)
        store.sync()
        reference.sync()
        for rollout in rollouts:
            _append_turn_and_quota(env, rollout, 30.0)
        store.conn.execute("PRAGMA busy_timeout = 5000")

        def arm(_path):
            if not competitor.holding and competitor.attempt_at is None:
                competitor.hold()

        store.activate()
        error = None
        stats = None
        with competitor:
            competitor.mode = "hold"
            try:
                stats = env.cache.sync_codex_cache(
                    store.conn, _on_file_prepared=arm)
            except sqlite3.Error as exc:
                error = exc
        reference.sync()
        assert competitor.attempt_at is not None, (
            "the held writer never met a write-lock acquisition")
        assert error is None, f"the sync raised {error!r}"
        assert stats.files_failed == 0, stats
        assert _sql_head(competitor.attempt_sql).startswith(
            "BEGIN IMMEDIATE"), competitor.attempt_sql
        assert competitor.released_at is not None
        assert competitor.after_attempt_at >= competitor.released_at, (
            "the acquisition returned before the writer released its lock")
        assert_same(store.accounting(), reference.accounting())
    finally:
        competitor.close()
        store.close()
        reference.close()


def test_1106_t1c_a_fresh_finalization_transaction_takes_the_lock_first(
        env, monkeypatch, capsys):
    """#1106 T1(c). Detects: a finalization step that opens its own
    transaction with a deferred BEGIN reads first (the `full` expansion reads
    its ranges, then writes the debt record) and loses that write to a
    competing commit, leaving the seeded debt unsettled — a failure the W11
    opener alone does not fix."""
    store = CacheStore(env, "store")
    competitor = Competitor(store.conn)
    try:
        rollouts = _1106_rollouts(env, 2)
        _settle(store)
        env.cache.add_codex_finalization_debt(store.conn, full=True)
        store.conn.commit()
        assert env.cache.load_codex_finalization_debt(store.conn).full
        expansions = []
        real_ranges = env.cache._codex_debt_root_ranges

        def ranges(*args, **kwargs):
            expansions.append(1)
            return real_ranges(*args, **kwargs)

        monkeypatch.setattr(env.cache, "_codex_debt_root_ranges", ranges)
        capsys.readouterr()
        store.activate()
        error = None
        stats = None
        with competitor:
            competitor.mode = "race"
            try:
                stats = env.cache.sync_codex_cache(
                    store.conn, only_paths={str(rollouts[0].path)})
            except sqlite3.Error as exc:
                error = exc
        steps = competitor.with_marker("codex_finalization_stage")
        raced = [txn for txn in steps if txn.raced]
        assert not raced, (
            "a competitor commit landed inside a finalization transaction "
            f"after its first read and before its first write (opened by "
            f"{raced[0].opener!r})")
        err = capsys.readouterr().err
        assert error is None, f"the sync raised {error!r}"
        assert expansions, "the expansion stage was never reached"
        assert not stats.maintenance_failed, err
        assert "database is locked" not in err, err
        assert env.cache.load_codex_finalization_debt(store.conn).empty
    finally:
        competitor.close()
        store.close()


def _busy_cache_policy(monkeypatch, busy_ms: int) -> None:
    """Every cache.db connection opened from here on waits at most
    ``busy_ms`` for a lock (the store policy itself stays 15000)."""
    store_mod = sys.modules["_cctally_store"]
    real = store_mod.apply_connection_policy

    def policy(conn, store, **kwargs):
        real(conn, store, **kwargs)
        if store == "cache":
            conn.execute(f"PRAGMA busy_timeout = {int(busy_ms)}")

    monkeypatch.setattr(store_mod, "apply_connection_policy", policy)


def _activity_tickets(app_dir: pathlib.Path) -> list[dict]:
    import _lib_ingest_frontier as frontier

    marker = frontier.activity_marker_path(app_dir)
    if not marker.exists():
        return []
    return [json.loads(line) for line in marker.read_text().splitlines()
            if line.strip()]


_1106_TOTALS_BUSY = (
    "Codex totals are unavailable because cache.db stayed busy; try again.")
_1106_DAILY = ["codex-daily", "--since", "20260701", "--until", "20260731",
               "--json"]


@pytest.mark.parametrize("surface", ["store", "cli"])
def test_1106_t2_an_exhausted_wait_refuses_typed_and_keeps_whole_batches(
        env, monkeypatch, capsys, surface):
    """#1106 T2 (store level, and `codex-daily` through `main`).
    Detects: an exhausted wait for cache.db's write lock between W11 batches
    escapes untyped or as a skipped file with a `db error` line, prints
    partial totals, or leaves rows that disagree with their cursors; that
    `codex-daily` exits 1 (`Error: database is locked`) or prints totals
    instead of exiting 3 with the busy sentence; and that the batch committed
    before it, with its finalization debt, is lost or the next run does not
    converge."""
    import _cctally_core as core

    store = CacheStore(env, "store")
    reference = CacheStore(env, "reference")
    competitor = Competitor(store.conn)
    try:
        first, second = _1106_rollouts(env, 2)
        _settle(store, reference)
        before_second = store.file_row(second)
        for rollout in (first, second):
            _append_turn_and_quota(env, rollout, 40.0)
        reference.sync()
        expected = _entry_rows(reference)
        monkeypatch.setattr(env.cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
        _busy_cache_policy(monkeypatch, 300)
        observed = {}

        def trace(*event):
            if event[0] != "commit" or competitor.holding or observed:
                return
            # Batch 1 is committed: read it through another connection
            # before the competing writer takes the lock.
            reader = sqlite3.connect(
                f"file:{core.CACHE_DB_PATH}?mode=ro", uri=True)
            try:
                observed["paths"] = list(event[1])
                observed["debt"] = _debt_value(reader)
                observed["rows"] = reader.execute(
                    "SELECT COUNT(*) FROM codex_session_entries "
                    "WHERE source_path = ?", (str(first.path),)).fetchone()[0]
            finally:
                reader.close()
            competitor.hold()

        monkeypatch.setattr(env.cache, "_CODEX_W11_TRACE", trace)
        store.activate()
        app_dir = pathlib.Path(core.APP_DIR)
        tickets_before = len(_activity_tickets(app_dir))
        capsys.readouterr()
        if surface == "store":
            with pytest.raises(sqlite3.OperationalError) as info:
                env.cache.get_codex_entries(_1106_START, _1106_END)
            err = capsys.readouterr().err
            assert type(info.value).__name__ == "CodexCacheBusy", (
                f"untyped refusal {type(info.value).__name__}: {info.value}")
            assert info.value.store == "cache" and info.value.reason == "busy"
        else:
            code = env.ns["main"](_1106_DAILY)
            captured = capsys.readouterr()
            err = captured.err
            assert (code, err.splitlines()[-1:], captured.out) == (
                3, [_1106_TOTALS_BUSY], ""), err
        assert observed.get("paths") == [str(first.path)], observed
        assert "db error on" not in err, err
        # Batch 1 committed whole: its rows equal the source, and agree with
        # its cursor; its finalization debt is durable.
        rows = _entry_rows(store)
        assert rows.get(str(first.path)) == expected[str(first.path)]
        assert observed["rows"] == len(expected[str(first.path)])
        assert store.file_row(first)[1] == first.path.stat().st_size
        assert observed["debt"] is not None
        assert _debt_value(store.conn) == observed["debt"]
        # The blocked file: cursor unchanged, no row past it, and the rows
        # below it exactly the source prefix.
        assert store.file_row(second) == before_second
        cursor = before_second[1]
        assert rows.get(str(second.path)) == [
            row for row in expected[str(second.path)] if row[1] < cursor]
        # The withdrawal could not commit while the writer held the lock, so
        # the planner was told to walk the whole tree.
        if _full_walk_marker(store):
            tickets = _activity_tickets(app_dir)[tickets_before:]
            assert {"provider": "codex", "path": ""} in [
                {k: t[k] for k in ("provider", "path")} for t in tickets]

        competitor.release()
        monkeypatch.setattr(env.cache, "_CODEX_W11_TRACE", None)
        if surface == "store":
            entries = env.cache.get_codex_entries(_1106_START, _1106_END)
            assert len(entries) == sum(len(v) for v in expected.values())
        else:
            # The next `codex-daily` prints the complete totals: the same
            # output as over the store that never met the writer.
            assert env.ns["main"](_1106_DAILY) == 0
            converged = capsys.readouterr().out
            reference.activate()
            assert env.ns["main"](_1106_DAILY) == 0
            assert converged == capsys.readouterr().out
            store.activate()
        assert _entry_rows(store) == expected
        assert env.cache.load_codex_finalization_debt(store.conn).empty
        assert _full_walk_marker(store)
    finally:
        competitor.close()
        store.close()
        reference.close()


@pytest.mark.parametrize("split", [False, True])
def test_1106_t8_a_typed_refusal_rolls_back_the_carried_batch(env, split):
    """#1106 T8. Detects: a busy in a late finalization stage commits the W11
    batch carried in the finalization transaction (half-finalized, its
    publication never run), instead of rolling the store back to its last
    commit; earlier commits must stay and the next clean run converge.

    #1187: the one-file cap forces split mode, which carries no batch into
    the finalization: the second file commits as a prefix, the walk-end,
    the settlement and the prune commit, and the busy rolls back only the
    verdict's transaction."""
    store = CacheStore(env, "store")
    reference = CacheStore(env, "reference")
    try:
        first, second = _1106_rollouts(env, 2)
        _settle(store, reference)
        before_second = store.file_row(second)
        rows_before = _entry_rows(store)
        for rollout in (first, second):
            _append_turn_and_quota(env, rollout, 60.0)
        committed = {}

        def trace(*event):
            if event[0] == "commit" and not committed:
                committed["debt"] = _debt_value(store.conn)

        def late_stage(*args, **kwargs):
            raise _busy_error()

        store.activate()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(env.cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
            patch.setattr(env.cache, "_CODEX_HOLD_SPLIT_ENABLED", split)
            patch.setattr(env.cache, "_CODEX_W11_TRACE", trace)
            patch.setattr(env.cache, "_record_codex_container_status",
                          late_stage)
            with pytest.raises(sqlite3.OperationalError) as info:
                env.cache.sync_codex_cache(store.conn)
        assert committed, "batch 1 never committed before the refusal"
        assert type(info.value).__name__ == "CodexCacheBusy", info.value
        if split:
            # Both files committed as prefixes; the walk-end committed with
            # the census and the settlement committed its steps (the debt is
            # settled); the verdict (completion) rolled back.
            for rollout in (first, second):
                assert store.file_row(rollout)[1] == (
                    rollout.path.stat().st_size)
            assert not _full_walk_marker(store)
            assert env.cache.load_codex_finalization_debt(store.conn).empty
        else:
            rows = _entry_rows(store)
            # The carried batch (the second file) left nothing behind.
            assert store.file_row(second) == before_second, (
                "the carried batch's cursor was committed")
            assert rows.get(str(second.path)) == rows_before.get(
                str(second.path)), "the carried batch's rows were committed"
            assert _debt_value(store.conn) == committed["debt"], (
                "the carried batch's finalization debt was committed")
            # Batch 1 stays at its committed offset.
            assert store.file_row(first)[1] == first.path.stat().st_size

        store.sync()
        reference.sync()
        assert_same(store.accounting(), reference.accounting())
        assert env.cache.load_codex_finalization_debt(store.conn).empty
        assert _full_walk_marker(store)
    finally:
        store.close()
        reference.close()


@pytest.mark.parametrize("row", [
    "prewalk_settlement", "postwalk_settlement", "parse_health",
    "owed_maintenance"])
def test_1106_t9_a_busy_in_mandatory_finalization_refuses_after_one_wait(
        env, monkeypatch, row):
    """#1106 T9. Detects: an exhausted lock wait in mandatory finalization —
    the pre-walk or post-walk settlement, the parse-health stage, the owed
    maintenance record — swallowed into a maintenance flag (then a second
    full wait at the next stage), or into a deferral without its durable
    record, instead of refusing typed after the one wait."""
    import _lib_ingest_frontier as frontier

    store = CacheStore(env, "store")
    competitor = Competitor(store.conn)
    try:
        rollouts = _1106_rollouts(env, 2)
        _settle(store)
        kwargs: dict = {}
        if row == "prewalk_settlement":
            # Inherited debt, settled before the budgeted walk.
            env.cache.add_codex_finalization_debt(store.conn, full=True)
            store.conn.commit()
            kwargs = dict(budget_seconds=2.0, quota_reconcile="defer")
            target = "_codex_settle_finalization"
        elif row == "postwalk_settlement":
            # Unchanged inputs and present parse-health metadata: the core
            # model stage is the first write transaction.
            kwargs = dict(only_paths={str(rollouts[0].path)})
            target = "_codex_settle_finalization"
        elif row == "parse_health":
            store.conn.execute("DELETE FROM cache_meta WHERE key = ?",
                               ("parse_health_codex",))
            store.conn.commit()
            kwargs = dict(only_paths={str(rollouts[0].path)})
            target = "_update_parse_health_meta"
        else:
            def probe_deadline(*args, **kw):
                raise env.cache._CodexInventoryProbeDeadline()

            monkeypatch.setattr(env.cache, "_plan_ordinary_codex_prune",
                                probe_deadline)
            kwargs = dict(budget_seconds=2.0, quota_reconcile="defer")
            target = "record_codex_owed_maintenance"
        if "budget_seconds" not in kwargs:
            store.conn.execute("PRAGMA busy_timeout = 100")

        depth = {"value": 0}
        real = getattr(env.cache, target)

        def at_site(*args, **kw):
            depth["value"] += 1
            try:
                return real(*args, **kw)
            finally:
                depth["value"] -= 1

        monkeypatch.setattr(env.cache, target, at_site)
        attempts: list = []

        def trace(sql):
            if sql.lstrip().startswith("--"):
                return
            if not (_sql_head(sql).startswith("BEGIN IMMEDIATE")
                    or _is_dml(sql)):
                return
            if frontier.CODEX_FULL_WALK_COMPLETE_KEY in sql:
                return  # the marker withdrawal, counted apart
            attempts.append((sql.strip()[:70], depth["value"] > 0))

        store.activate()
        competitor.hold()
        store.conn.set_trace_callback(trace)
        try:
            with pytest.raises(sqlite3.OperationalError) as info:
                stats = env.cache.sync_codex_cache(store.conn, **kwargs)
                pytest.fail(
                    "the busy did not refuse: maintenance_failed="
                    f"{stats.maintenance_failed}, deferred_reason="
                    f"{stats.deferred_reason!r}, attempts={attempts}")
        finally:
            store.conn.set_trace_callback(None)
            competitor.release()
        assert len(attempts) == 1, (
            f"{len(attempts)} refused write-lock acquisitions: {attempts}")
        assert attempts[0][1], f"the refused acquisition was not at {target}"
        assert type(info.value).__name__ == "CodexCacheBusy", info.value
    finally:
        competitor.close()
        store.close()


# ── #1195: Claude reports under an exhausted cache.db busy wait ─────────────
#
# Spec docs/superpowers/specs/2026-12-13-1195-claude-report-busy-design.md §7.
# The instrument: every cache.db connection `_cctally_store` opens is a
# `_SpyConnection` (a `connect` scoped to that module, never process-wide),
# whose statements `_StatementSpy` records with the busy timeout in force,
# the elapsed time and whether a classified busy stopped it. The competing
# writer is a real second connection holding `BEGIN IMMEDIATE`, either for
# the whole call (`whole_call`) or released by the spy at the first busy
# (`release_at_first_busy`). Claude transcripts live in one shared
# `CLAUDE_CONFIG_DIR`, so a never-blocked reference store reads the same
# source paths.

import re as _re  # noqa: E402

_1195_SENTENCE = (
    "Claude totals are unavailable because cache.db stayed busy; try again.")
#: A Claude report refused by a cache.db busy (spec §6.9): exit 3, the
#: sentence as the last stderr line, nothing on stdout. Every CLI row here
#: asserts through `_1195_assert_refused`, the one place that outcome is
#: named.
_1195_REFUSAL = (3, _1195_SENTENCE)
_1195_DAILY = ["daily", "--since", "20260701", "--until", "20260731",
               "--json"]
_1195_BUSY_MS = 300
#: A statement that did not wait for a lock returns well inside this.
_1195_NO_WAIT_S = 0.05
_1195_TIMEOUT_RE = _re.compile(r"\s*PRAGMA\s+busy_timeout\s*=\s*(\d+)", _re.I)
_1195_MODES = ("whole_call", "release_at_first_busy")


def _1195_assert_refused(code: int, out: str, err: str) -> None:
    """A Claude report refused by a cache.db busy: never totals."""
    assert (code, "could not begin a batch" in err, out) == (
        _1195_REFUSAL[0], False, ""), err
    assert err.splitlines()[-1:] == [_1195_REFUSAL[1]], err


@dataclass
class _Statement:
    sql: str
    timeout_ms: int
    elapsed: float
    busy: bool


class _StatementSpy:
    """Per statement of every spied cache.db connection: the busy timeout in
    force, the elapsed time and whether a classified busy stopped it."""

    def __init__(self) -> None:
        self.statements: list[_Statement] = []
        #: Index of the refusing statement: the first one a busy stopped, or
        #: the last one before an injected refusal (`mark`).
        self.refusal: "int | None" = None
        self.on_busy = None
        #: Called with the paths whose cursor a transaction wrote, at its
        #: COMMIT.
        self.on_commit = None
        #: Called with ``(conn, sql)`` before a statement runs; raises to
        #: inject an error where contention cannot reach the statement.
        self.before = None

    def run(self, conn, fn, sql, args):
        import _cctally_db

        timeout = getattr(conn, "_spy_timeout", 5000)
        started = time.monotonic()
        try:
            if self.before is not None:
                self.before(conn, sql)
            result = fn(conn, sql, *args)
        except sqlite3.Error as exc:
            busy = _cctally_db._is_sqlite_busy_error(exc)
            self.statements.append(_Statement(
                sql, timeout, time.monotonic() - started, busy))
            if sql in ("COMMIT", "ROLLBACK"):
                conn._spy_written = []
            if busy and self.refusal is None:
                self.refusal = len(self.statements) - 1
                if self.on_busy is not None:
                    self.on_busy()
            raise
        self.statements.append(_Statement(
            sql, timeout, time.monotonic() - started, False))
        match = _1195_TIMEOUT_RE.match(sql)
        if match:
            conn._spy_timeout = int(match.group(1))
        # The walk's cursor advance (not the lazy session-metadata upsert,
        # which writes a zero cursor ahead of the walk).
        if "INSERT INTO session_files" in sql and "prefix_sha256" in sql:
            conn._spy_written = getattr(conn, "_spy_written", []) + [
                args[0][0]]
        elif sql in ("COMMIT", "ROLLBACK"):
            written = getattr(conn, "_spy_written", [])
            conn._spy_written = []
            if sql == "COMMIT" and written and self.on_commit is not None:
                self.on_commit(written)
        return result

    def mark(self) -> None:
        """An injected refusal: every later statement is after it."""
        if self.refusal is None:
            self.refusal = len(self.statements) - 1

    def refusing(self) -> _Statement:
        assert self.refusal is not None and self.refusal >= 0, (
            "no statement met a busy")
        return self.statements[self.refusal]

    def after_refusal(self) -> list[_Statement]:
        assert self.refusal is not None, "no refusal was recorded"
        return self.statements[self.refusal + 1:]

    def assert_nothing_waits_after_refusal(self) -> None:
        # A rollback and the busy-timeout pragmas take no lock; the
        # cleanup's own order puts them before the zero timeout (6.3 steps
        # 1 and 3), so only their elapsed time counts.
        # A statement at a zero busy timeout cannot wait for a lock (SQLite
        # returns SQLITE_BUSY at once), so its elapsed time is I/O alone: a
        # COMMIT's fsync on a loaded runner took 0.17 s under `-n 4`
        # (run 5862cd884c7fd779) without waiting for anything.
        lock_free = ("ROLLBACK", "PRAGMA BUSY_TIMEOUT")
        late = [s for s in self.after_refusal()
                if s.timeout_ms != 0 and (
                    s.elapsed >= _1195_NO_WAIT_S
                    or not _sql_head(s.sql).startswith(lock_free))]
        assert not late, (
            "statements after the refusing busy waited or ran with a "
            f"nonzero busy timeout: {late}")


class _SpyConnection(sqlite3.Connection):
    """A cache.db connection whose statements a `_StatementSpy` records."""

    def execute(self, sql, *args):
        return self._spy.run(self, sqlite3.Connection.execute, sql, args)

    def executemany(self, sql, *args):
        return self._spy.run(self, sqlite3.Connection.executemany, sql, args)

    def commit(self):
        if not self.in_transaction:
            return sqlite3.Connection.commit(self)
        return self._spy.run(
            self, lambda conn, _sql: sqlite3.Connection.commit(conn),
            "COMMIT", ())

    def rollback(self):
        if not self.in_transaction:
            return sqlite3.Connection.rollback(self)
        return self._spy.run(
            self, lambda conn, _sql: sqlite3.Connection.rollback(conn),
            "ROLLBACK", ())


def _1195_spy_cache_connections(monkeypatch, spy: _StatementSpy) -> None:
    """Open every later cache.db connection of `_cctally_store` as a spied
    one (the module's own `sqlite3.connect`, nothing process-wide)."""
    store_mod = sys.modules["_cctally_store"]
    real_connect = sqlite3.connect

    def connect(database, *args, **kwargs):
        if (os.path.basename(os.fspath(database)) != "cache.db"
                or "factory" in kwargs):
            return real_connect(database, *args, **kwargs)
        conn = real_connect(database, *args, factory=_SpyConnection, **kwargs)
        conn._spy = spy
        return conn

    proxy = types.ModuleType("sqlite3")
    proxy.__dict__.update(vars(sqlite3))
    proxy.connect = connect
    monkeypatch.setattr(store_mod, "sqlite3", proxy)


class _CacheWriter:
    """The competing cache.db writer: a real second connection."""

    def __init__(self, path) -> None:
        self.raw = sqlite3.connect(os.fspath(path), isolation_level=None,
                                   timeout=0, check_same_thread=False)
        self.holding = False

    def hold(self) -> None:
        if not self.holding:
            self.raw.execute("BEGIN IMMEDIATE")
            self.holding = True

    def release(self) -> None:
        if self.holding:
            self.raw.execute("ROLLBACK")
            self.holding = False

    def close(self) -> None:
        self.release()
        self.raw.close()


class _ClaudeWorld:
    """Claude transcripts in one shared ``CLAUDE_CONFIG_DIR``, read by
    independent stores (each its own HOME and data directory)."""

    def __init__(self, env: Env) -> None:
        self.env = env
        self.config = env.tmp / "claude-config"
        self.projects = self.config / "projects" / "-synthetic-1195"
        self.projects.mkdir(parents=True)
        self.lines: dict[str, int] = {}

    def activate(self, name: str):
        import _cctally_core as core

        redirect_paths(self.env.ns, self.env.mp, self.env.tmp / name)
        self.env.mp.setenv("CLAUDE_CONFIG_DIR", str(self.config))
        return core

    def path(self, session: str) -> pathlib.Path:
        return self.projects / f"{session}.jsonl"

    def write(self, session: str, count: int) -> pathlib.Path:
        path = self.path(session)
        start = self.lines.get(session, 0)
        with path.open("a", encoding="utf-8") as fh:
            for number in range(start, start + count):
                fh.write(_claude_line(session, number + 1,
                                      f"{session} line {number}"))
        self.lines[session] = start + count
        return path

    def open(self, name: str) -> sqlite3.Connection:
        self.activate(name)
        return self.env.ns["open_cache_db"]()

    def sync(self, name: str, **kwargs):
        conn = self.open(name)
        try:
            return self.env.cache.sync_cache(conn, **kwargs)
        finally:
            conn.close()

    def db(self, name: str) -> pathlib.Path:
        return (self.env.tmp / name / ".local" / "share" / "cctally"
                / "cache.db")

    def accounting(self, name: str) -> dict:
        """The deterministic accounting fields, through a fresh read-only
        connection: rows, cursors and attribution decisions."""
        conn = sqlite3.connect(f"file:{self.db(name)}?mode=ro", uri=True)
        try:
            return {
                "entries": conn.execute(
                    "SELECT source_path, line_offset, timestamp_utc, model, "
                    "msg_id, req_id, input_tokens, output_tokens, "
                    "cache_create_tokens, cache_read_tokens, "
                    "cache_create_1h_tokens, cost_usd_raw, speed, account_key "
                    "FROM session_entries ORDER BY source_path, line_offset"
                ).fetchall(),
                "cursors": conn.execute(
                    "SELECT path, size_bytes, last_byte_offset "
                    "FROM session_files ORDER BY path").fetchall(),
                "decisions": conn.execute(
                    "SELECT decision_key, form, msg_id, req_id, account_key, "
                    "basis, reason, rule FROM claude_cost_decisions "
                    "ORDER BY decision_key").fetchall(),
            }
        finally:
            conn.close()

    def marker(self, name: str, key: str = "claude_ingest_walk_complete"):
        conn = sqlite3.connect(f"file:{self.db(name)}?mode=ro", uri=True)
        try:
            return conn.execute("SELECT value FROM cache_meta WHERE key = ?",
                                (key,)).fetchone()
        finally:
            conn.close()


def _1195_flock_free(core) -> bool:
    import fcntl

    with open(core.CACHE_LOCK_PATH, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        fcntl.flock(fh, fcntl.LOCK_UN)
        return True


def _1195_rescans(core) -> list[dict]:
    """The `claude` rescan records of the store's discovery ledger."""
    return [t for t in _activity_tickets(pathlib.Path(core.APP_DIR))
            if t.get("provider") == "claude" and t.get("kind") == "rescan"]


@pytest.fixture
def claude_world(env, monkeypatch):
    monkeypatch.setattr(env.cache, "CLAUDE_ACCOUNTING_BATCH_FILES", 1)
    return _ClaudeWorld(env)


# -- Task 1: the typed busy, its cause search and the report-owned scope ----


def test_1195_claude_cache_busy_keeps_sqlite_identity(env):
    """Detects: a typed Claude busy that loses SQLite's text, code or name,
    its chain to the original, its `OperationalError` identity (so existing
    `sqlite3.Error` handlers and log lines change) or the classifier's
    recognition; and an already-typed busy re-wrapped."""
    import _cctally_db

    cache = env.cache
    original = _busy_error()
    with pytest.raises(cache.ClaudeCacheBusy) as info:
        cache._raise_claude_cache_busy(original)
    busy = info.value
    assert (str(busy), busy.sqlite_errorcode, busy.sqlite_errorname) == (
        "database is locked", sqlite3.SQLITE_BUSY, "SQLITE_BUSY")
    assert busy.__cause__ is original
    assert (busy.store, busy.reason) == ("cache", "busy")
    assert isinstance(busy, sqlite3.OperationalError)
    assert _cctally_db._is_sqlite_busy_error(busy)
    assert cache.ClaudeCacheBusy.from_sqlite(busy) is busy
    with pytest.raises(cache.ClaudeCacheBusy) as again:
        cache._raise_claude_cache_busy(busy)
    assert again.value is busy
    assert cache.CACHE_BUSY_ERRORS == (cache.CodexCacheBusy,
                                       cache.ClaudeCacheBusy)
    assert str(cache.ClaudeTotalsBusy()) == _1195_SENTENCE
    for name in ("ClaudeCacheBusy", "ClaudeTotalsBusy",
                 "CLAUDE_TOTALS_BUSY_MESSAGE", "CACHE_BUSY_ERRORS",
                 "find_cache_busy_cause", "report_owned_scope",
                 "is_report_owned", "claude_totals_boundary"):
        assert env.ns[name] is getattr(cache, name), name


def test_1195_find_cache_busy_cause_follows_explicit_cause_only(env):
    """Detects: a busy wrapped by the correction-recovery retry
    (`CorrectionRecoveryError` raised `from` it) going unrecognized, so a
    report exits 1; a busy found through an implicit `__context__` (an
    unrelated failure raised while handling one), which would turn other
    errors into busy refusals; and a cause cycle that never terminates."""
    import _cctally_journal

    cache = env.cache
    busy = cache.ClaudeCacheBusy.from_sqlite(_busy_error())
    try:
        raise _cctally_journal.CorrectionRecoveryError("retry failed") from busy
    except Exception as exc:
        wrapped = exc
    assert cache.find_cache_busy_cause(wrapped) is busy
    codex = cache.CodexCacheBusy.from_sqlite(_busy_error())
    assert cache.find_cache_busy_cause(codex) is codex
    try:
        try:
            raise busy
        except Exception:
            raise ValueError("unrelated")
    except ValueError as exc:
        implicit = exc
    assert implicit.__context__ is busy
    assert cache.find_cache_busy_cause(implicit) is None
    first, second = RuntimeError("a"), RuntimeError("b")
    first.__cause__, second.__cause__ = second, first
    assert cache.find_cache_busy_cause(first) is None
    assert cache.find_cache_busy_cause(_busy_error()) is None


def test_1195_report_owned_scope_nests_and_resets(env):
    """Detects: a report-owned mark that leaks past its scope (an exception
    exit included), or a nested scope whose exit clears the outer one, so a
    later `record-usage` in the same process re-raises a busy, or a report's
    own cycle swallows one."""
    cache = env.cache
    assert cache.is_report_owned() is False
    with cache.report_owned_scope():
        with cache.report_owned_scope():
            assert cache.is_report_owned() is True
        assert cache.is_report_owned() is True
    assert cache.is_report_owned() is False
    with pytest.raises(KeyError):
        with cache.report_owned_scope():
            raise KeyError("boom")
    assert cache.is_report_owned() is False
    with pytest.raises(cache.ClaudeTotalsBusy) as info:
        with cache.claude_totals_boundary():
            assert cache.is_report_owned() is True
            raise cache.ClaudeCacheBusy.from_sqlite(_busy_error())
    assert isinstance(info.value.__cause__, cache.ClaudeCacheBusy)
    assert cache.is_report_owned() is False
    with pytest.raises(sqlite3.OperationalError) as other:
        with cache.claude_totals_boundary():
            raise sqlite3.OperationalError("no such table: x")
    assert type(other.value) is sqlite3.OperationalError
    assert cache.is_report_owned() is False


# -- T2: a busy at a mid-walk batch refuses instead of skipping the file ----


def _1195_hold_after_first_batch(spy, writer, record: dict) -> None:
    def on_commit(paths):
        if not record.get("committed"):
            record["committed"] = list(paths)
            writer.hold()
    spy.on_commit = on_commit
    spy.on_busy = writer.release


@pytest.mark.parametrize("store_state", ["cold", "delta"])
def test_1195_t2_a_mid_walk_busy_refuses_and_keeps_whole_batches(
        env, claude_world, monkeypatch, capsys, store_state):
    """#1195 T2 (A2). Detects: an exhausted wait for cache.db's write lock at
    a Claude batch's `BEGIN IMMEDIATE` isolated as a bad file (`could not
    begin a batch`), so `daily` exits 0 with totals that silently miss that
    file's new lines; a refusal that loses the batch committed before it, or
    leaves the blocked file's rows and cursor moved; and a next run that
    does not converge with a store that never met the writer."""
    world = claude_world
    world.write("s1", 2)
    world.write("s2", 2)
    if store_state == "delta":
        world.sync("store")
        world.write("s1", 2)
        world.write("s2", 2)
    world.sync("reference")
    expected = world.accounting("reference")
    before = world.accounting("store") if store_state == "delta" else None
    core = world.activate("store")
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    conn = env.ns["open_cache_db"]()
    conn.close()
    writer = _CacheWriter(core.CACHE_DB_PATH)
    record: dict = {}
    try:
        _1195_hold_after_first_batch(spy, writer, record)
        capsys.readouterr()
        code = env.ns["main"](_1195_DAILY)
        captured = capsys.readouterr()
        _1195_assert_refused(code, captured.out, captured.err)
        refusing = spy.refusing()
        assert refusing.sql == "BEGIN IMMEDIATE", refusing
        assert refusing.elapsed >= _1195_BUSY_MS / 1000 * 0.8, refusing
        first = record["committed"]
        assert len(first) == 1, record
        blocked = ({str(world.path("s1")), str(world.path("s2"))}
                   - set(first)).pop()
        actual = world.accounting("store")
        # Batch 1 committed whole: its rows equal the reference's, and its
        # cursor the file's size.
        for table, column in (("entries", 0), ("cursors", 0)):
            assert [r for r in actual[table] if r[column] == first[0]] == [
                r for r in expected[table] if r[column] == first[0]], table
        # The blocked file: rows and cursor exactly as before the call.
        prior = before or {"entries": [], "cursors": []}
        for table in ("entries", "cursors"):
            assert [r for r in actual[table] if r[0] == blocked] == [
                r for r in prior[table] if r[0] == blocked], table
        spy.on_commit = spy.on_busy = None
        assert env.ns["main"](_1195_DAILY) == 0
        converged = capsys.readouterr().out
        assert world.accounting("store") == expected
        world.activate("reference")
        assert env.ns["main"](_1195_DAILY) == 0
        assert converged == capsys.readouterr().out
    finally:
        writer.close()


# -- T3b: a busy at the owed marker withdrawal refuses ----------------------


def _1195_replace_after_freeze(monkeypatch, path: pathlib.Path) -> list:
    """Replace ``path`` once, after the sync froze its sources (inside the
    attribution replay that precedes the walk), so the walk skips it as
    replaced: unclean for a non-busy reason, with no population change."""
    import _cctally_claude_attribution as attribution

    real = attribution.rehydrate_claude_attribution
    fired: list = []

    def wrapper(conn, **kwargs):
        if not fired:
            fired.append(True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(path.read_text(encoding="utf-8"),
                           encoding="utf-8")
            os.replace(tmp, path)
        return real(conn, **kwargs)

    monkeypatch.setattr(attribution, "rehydrate_claude_attribution", wrapper)
    return fired


def _1195_hold_before_cleanup(monkeypatch, env, writer) -> None:
    """The writer takes the lock after the call's last pre-cleanup step."""
    real = env.cache._maybe_truncate_wal

    def then_hold(*args, **kwargs):
        real(*args, **kwargs)
        writer.hold()

    monkeypatch.setattr(env.cache, "_maybe_truncate_wal", then_hold)


@pytest.mark.parametrize("surface", ["store", "cli"])
def test_1195_t3b_a_busy_owed_withdrawal_refuses(
        env, claude_world, monkeypatch, capsys, surface):
    """#1195 T3b (A4). Detects: an unclean full walk whose owed withdrawal of
    the walk-complete marker meets an exhausted wait swallowing it, so the
    call returns (and `daily` prints totals) with the marker still vouching
    for a walk that did not finish; and a statement that waits after that
    refusing busy."""
    world = claude_world
    world.write("s1", 2)
    world.write("s2", 2)
    world.sync("store")
    assert world.marker("store") is not None
    world.write("s1", 1)
    core = world.activate("store")
    fired = _1195_replace_after_freeze(monkeypatch, world.path("s1"))
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    writer = _CacheWriter(core.CACHE_DB_PATH)
    try:
        _1195_hold_before_cleanup(monkeypatch, env, writer)
        capsys.readouterr()
        if surface == "store":
            conn = env.ns["open_cache_db"]()
            try:
                with pytest.raises(sqlite3.OperationalError) as info:
                    stats = env.cache.sync_cache(conn)
                    pytest.fail(f"the busy did not refuse: {stats}")
                assert type(info.value).__name__ == "ClaudeCacheBusy", (
                    info.value)
                assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]
                           ) == _1195_BUSY_MS
            finally:
                conn.close()
        else:
            code = env.ns["main"](_1195_DAILY)
            captured = capsys.readouterr()
            _1195_assert_refused(code, captured.out, captured.err)
        assert fired, "the source was never replaced"
        refusing = spy.refusing()
        assert "cache_meta" in refusing.sql or refusing.sql.startswith(
            "INSERT"), refusing
        assert refusing.elapsed >= _1195_BUSY_MS / 1000 * 0.8, refusing
        spy.assert_nothing_waits_after_refusal()
        assert _1195_flock_free(core)
        writer.release()
        # The marker could not be withdrawn: the durable trigger is the
        # ledger's accounting-only rescan record.
        assert [r.get("reason") for r in _1195_rescans(core)] == [
            "interrupted"]
    finally:
        writer.close()


@pytest.mark.parametrize("surface", ["store", "cli"])
def test_1195_t3b_a_ledger_failure_after_a_busy_owed_withdrawal_keeps_the_refusal(
        env, claude_world, monkeypatch, capsys, surface):
    """#1195 T3b (A4, 6.3 step 4). Detects: an otherwise returning walk whose
    owed withdrawal met a busy, and whose `interrupted` ledger append then
    fails with something other than an I/O error (a `ValueError` from
    `write_registry`), letting that error replace the pending busy: the
    store call raises the wrong error and a Claude report exits 1 with a
    traceback instead of 3 with the busy sentence. The failure is logged
    and the busy still refuses, exactly as on the zero-timeout cleanup."""
    world = claude_world
    world.write("s1", 2)
    world.write("s2", 2)
    world.sync("store")
    world.write("s1", 1)
    core = world.activate("store")
    fired = _1195_replace_after_freeze(monkeypatch, world.path("s1"))
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    frontier = env.cache._ingest_frontier
    real_write = frontier.write_registry
    failed: list = []

    def write_registry(app_dir, *, records=(), **kwargs):
        if any(r.get("kind") == "rescan" and r.get("reason") == "interrupted"
               for r in records):
            failed.append(True)
            raise ValueError("an injected ledger failure")
        return real_write(app_dir, records=records, **kwargs)

    monkeypatch.setattr(frontier, "write_registry", write_registry)
    writer = _CacheWriter(core.CACHE_DB_PATH)
    try:
        _1195_hold_before_cleanup(monkeypatch, env, writer)
        capsys.readouterr()
        if surface == "store":
            conn = env.ns["open_cache_db"]()
            try:
                with pytest.raises(sqlite3.OperationalError) as info:
                    stats = env.cache.sync_cache(conn)
                    pytest.fail(f"the busy did not refuse: {stats}")
                assert type(info.value).__name__ == "ClaudeCacheBusy", (
                    info.value)
            finally:
                conn.close()
            err = capsys.readouterr().err
        else:
            code = env.ns["main"](_1195_DAILY)
            captured = capsys.readouterr()
            _1195_assert_refused(code, captured.out, captured.err)
            err = captured.err
        assert fired and failed, (fired, failed)
        assert ("[cache] cleanup failed after a busy store: "
                "an injected ledger failure") in err, err
        assert _1195_flock_free(core)
    finally:
        writer.close()


# -- T3 store rows: nothing waits after the refusing busy -------------------


def _1195_two_batch_world(world) -> dict:
    """A warm store whose two transcripts each gained unapplied lines (two
    batches at one file per batch), and the never-blocked reference's
    deterministic accounting fields."""
    world.write("s1", 2)
    world.write("s2", 2)
    world.sync("store")
    assert world.marker("store") is not None
    world.write("s1", 2)
    world.write("s2", 2)
    world.sync("reference")
    return world.accounting("reference")


def _1195_refused_sync(env, conn):
    with pytest.raises(env.cache.ClaudeCacheBusy) as info:
        stats = env.cache.sync_cache(conn)
        pytest.fail(f"the busy did not refuse: {stats}")
    busy = info.value
    assert (busy.store, busy.reason) == ("cache", "busy")
    assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == (
        _1195_BUSY_MS)
    return busy


@pytest.mark.parametrize("entry", ["untyped", "typed"])
@pytest.mark.parametrize("mode", _1195_MODES)
def test_1195_t3_a_mid_walk_refusal_waits_for_nothing_afterwards(
        env, claude_world, monkeypatch, mode, entry):
    """#1195 T3 store rows (A3, A4). Detects: a statement of the refused
    call that waits for cache.db's lock after the refusing busy (the marker
    withdrawal or any cleanup at the 15 s timeout: the report hangs again
    after it has already decided to refuse); a busy timeout left at 0 on
    the returned connection; a leaked writer flock; an already-typed busy
    that skips that cleanup; a whole-call hold that leaves the walk-complete
    marker with no `interrupted` ledger record (the next accounting plan
    trusts a walk that did not finish), or a released lock whose zero-timeout
    withdrawal is not used; and a next sync that does not converge."""
    world = claude_world
    expected = _1195_two_batch_world(world)
    core = world.activate("store")
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    writer = _CacheWriter(core.CACHE_DB_PATH)
    state: dict = {}

    def on_commit(paths):
        if "first" not in state:
            state["first"] = list(paths)
            writer.hold()

    def before(conn, sql):
        if (entry == "typed" and "first" in state and "typed" not in state
                and sql == "BEGIN IMMEDIATE"):
            state["typed"] = env.cache.ClaudeCacheBusy.from_sqlite(
                _busy_error())
            raise state["typed"]

    spy.on_commit, spy.before = on_commit, before
    if mode == "release_at_first_busy":
        spy.on_busy = writer.release
    try:
        conn = env.ns["open_cache_db"]()
        try:
            busy = _1195_refused_sync(env, conn)
        finally:
            conn.close()
        refusing = spy.refusing()
        assert refusing.sql == "BEGIN IMMEDIATE", refusing
        if entry == "typed":
            assert busy is state["typed"]
        else:
            assert refusing.elapsed >= _1195_BUSY_MS / 1000 * 0.8, refusing
            assert busy.__cause__ is not None
        spy.assert_nothing_waits_after_refusal()
        assert _1195_flock_free(core)
        writer.release()
        reasons = [r.get("reason") for r in _1195_rescans(core)]
        if mode == "whole_call":
            assert (world.marker("store") is not None, reasons) == (
                True, ["interrupted"])
        else:
            assert (world.marker("store"), reasons) == (None, [])
        spy.on_commit = spy.before = spy.on_busy = None
        world.sync("store")
        assert world.accounting("store") == expected
    finally:
        writer.close()


# -- T6 store rows: each walk handler's busy twin beside its other errors ---


def _1195_error(kind: str) -> sqlite3.Error:
    """A SQLite error of ``kind`` as SQLite raises it (code and name)."""
    if kind == "busy":
        return _busy_error()
    if kind == "codeless":
        return sqlite3.OperationalError("database is locked")
    if kind == "corrupt":
        exc = sqlite3.DatabaseError("database disk image is malformed")
        exc.sqlite_errorcode, exc.sqlite_errorname = 11, "SQLITE_CORRUPT"
        return exc
    message, code, name = {
        "busy_snapshot": ("database is locked", 517, "SQLITE_BUSY_SNAPSHOT"),
        "locked": ("database table is locked", 6, "SQLITE_LOCKED"),
        "ioerr": ("disk I/O error", 10, "SQLITE_IOERR"),
    }[kind]
    exc = sqlite3.OperationalError(message)
    exc.sqlite_errorcode, exc.sqlite_errorname = code, name
    return exc


def _1195_handler_injector(site: str, kind: str, state: dict):
    """A spy ``before`` hook that raises ``kind`` once at ``site``'s statement
    of the second batch (after batch 1's cursor commit)."""

    def before(conn, sql):
        if "hit" in state:
            return
        head = _sql_head(sql)
        if site == "commit":
            if sql == "COMMIT" and getattr(conn, "_spy_written", []):
                state["hit"] = sql
                raise _1195_error(kind)
            return
        if site == "restore":
            # A non-busy COMMIT failure loses batch 1 (`_batch_lost`); the
            # restore of its journaled decisions opens its own transaction.
            if sql == "COMMIT" and getattr(conn, "_spy_written", []):
                state["lost"] = True
                raise _1195_error("ioerr")
            if state.get("lost") and sql == "BEGIN IMMEDIATE":
                state["hit"] = sql
                raise _1195_error(kind)
            return
        if "first" not in state:
            return
        if site == "begin" and sql == "BEGIN IMMEDIATE":
            state["hit"] = sql
            raise _1195_error(kind)
        if sql == "BEGIN IMMEDIATE":
            state["begun"] = True
        elif state.get("begun") and site == "write" and _is_dml(sql):
            state["hit"] = sql
            raise _1195_error(kind)
        elif state.get("begun") and site == "rollback_file":
            if _is_dml(sql) and "raised" not in state:
                state["raised"] = True
                raise RuntimeError("a non-database failure in the file")
            if "raised" in state and head.startswith("ROLLBACK TO"):
                state["hit"] = sql
                raise _1195_error(kind)

    return before


#: (site, kind, outcome): "refuses" raises ClaudeCacheBusy; "isolates" keeps
#: today's per-file or per-batch handling (the stderr fragment); "recovers"
#: raises the corruption to the recovery plan; "original" propagates the
#: non-database failure in flight.
_1195_HANDLER_ROWS = [
    ("begin", "busy_snapshot", "refuses", None),
    ("begin", "locked", "isolates", "could not begin a batch"),
    ("begin", "codeless", "isolates", "could not begin a batch"),
    ("begin", "ioerr", "isolates", "could not begin a batch"),
    ("write", "busy", "refuses", None),
    ("write", "ioerr", "isolates", "db error on"),
    ("write", "corrupt", "recovers", None),
    ("commit", "busy", "refuses", None),
    ("commit", "ioerr", "isolates", "batch commit failed"),
    ("restore", "busy", "refuses", None),
    ("restore", "ioerr", "isolates", "could not restore journaled decisions"),
    ("rollback_file", "busy", "original", "cleanup met a busy store"),
    ("rollback_file", "ioerr", "original", None),
]


@pytest.mark.parametrize("site,kind,outcome,fragment", _1195_HANDLER_ROWS)
def test_1195_t6_walk_handlers_refuse_a_busy_and_keep_other_errors(
        env, claude_world, monkeypatch, capsys, site, kind, outcome,
        fragment):
    """#1195 T6 store rows (A8, §6.4). Detects: a walk handler that logs,
    counts, restores or commits past a classified busy (SQLITE_BUSY or an
    extended BUSY code such as BUSY_SNAPSHOT), so the call returns totals
    missing a file; a handler that now also refuses SQLITE_LOCKED, a codeless
    locked error or another error (they keep today's isolation), or that
    routes corruption away from the recovery plan; and, inside the walk, a
    non-database failure whose rollback meets a busy that replaces the
    original exception or skips the zero-timeout cleanup (`busy_seen`)."""
    world = claude_world
    _1195_two_batch_world(world)
    core = world.activate("store")
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    state: dict = {}

    def on_commit(paths):
        state.setdefault("first", list(paths))

    spy.on_commit = on_commit
    spy.before = _1195_handler_injector(site, kind, state)
    capsys.readouterr()
    conn = env.ns["open_cache_db"]()
    try:
        if outcome == "refuses":
            busy = _1195_refused_sync(env, conn)
            assert busy.sqlite_errorcode == _1195_error(kind).sqlite_errorcode
            assert busy.__cause__ is not None
            spy.assert_nothing_waits_after_refusal()
        elif outcome == "recovers":
            with pytest.raises(sqlite3.DatabaseError) as info:
                env.cache.sync_cache(conn)
            assert not isinstance(info.value, env.cache.ClaudeCacheBusy)
            assert info.value.sqlite_errorcode == 11
        elif outcome == "original":
            with pytest.raises(RuntimeError, match="non-database failure"):
                env.cache.sync_cache(conn)
            if kind == "busy":
                spy.assert_nothing_waits_after_refusal()
            else:
                assert all(s.timeout_ms != 0 for s in spy.statements), (
                    "a zero-timeout cleanup without a busy")
        else:
            env.cache.sync_cache(conn)
        assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == (
            _1195_BUSY_MS)
    finally:
        conn.close()
    assert "hit" in state, f"the {site} statement never ran"
    err = capsys.readouterr().err
    if fragment is not None:
        assert fragment in err, err
    if outcome == "refuses":
        assert "could not begin a batch" not in err, err
    assert _1195_flock_free(core)


#: Spy frames between an injected statement and the code that issued it.
_1195_SPY_FRAMES = frozenset({"before", "run", "execute", "executemany",
                              "commit", "rollback", "<lambda>"})


def _1195_issuers(depth: int = 8) -> list[str]:
    """The function names that issued the statement being run, innermost
    first, skipping the spy's own frames."""
    names: list[str] = []
    frame = sys._getframe(1)
    while frame is not None and len(names) < depth:
        if frame.f_code.co_name not in _1195_SPY_FRAMES or names:
            names.append(frame.f_code.co_name)
        frame = frame.f_back
    return names


def _1195_title_fts_pending(world) -> None:
    from _fts5_gate import require_fts5

    require_fts5()
    raw = sqlite3.connect(os.fspath(world.db("store")))
    try:
        raw.execute(
            "INSERT OR REPLACE INTO cache_meta(key, value) "
            "VALUES('conversation_title_fts_backfill_pending', '1')")
        raw.commit()
    finally:
        raw.close()


def _1195_store_meta(world, values: dict) -> None:
    raw = sqlite3.connect(os.fspath(world.db("store")))
    try:
        for key, value in values.items():
            raw.execute("INSERT OR REPLACE INTO cache_meta(key, value) "
                        "VALUES(?, ?)", (key, value))
        raw.commit()
    finally:
        raw.close()


def _1195_pricing_newer(world) -> None:
    """A store whose rollup was priced by a NEWER snapshot than this
    process's: both refusal paths (the pricing-change arm and the recompute's
    own authorization) latch the record and arm the backfill flag."""
    _1195_store_meta(world, {"conversation_sessions_pricing_fp": "9999-12-31"})


def _1195_pricing_refusal_open(world) -> None:
    """An open refusal episode on a converged store with the backfill flag
    pending: the flag branch's recompute succeeds and settles the latch."""
    import _cctally_cache

    _1195_store_meta(world, {
        "conversation_sessions_pricing_write_refused": json.dumps({
            "process_snapshot_date": "2020-01-01",
            "store_snapshot_date": _cctally_cache.PRICING_SNAPSHOT_DATE,
            "first_refused_at_utc": "2026-07-19T00:00:00Z",
            "active": True}),
        "conversation_sessions_backfill_pending": "1",
    })


#: (site, issuers, sql fragment, sync kwargs, prep). ``issuers`` are the
#: statement's direct issuer followed by any enclosing function that must be
#: on the stack: they key the injection to the site's own statement, because
#: several sites run the same SQL.
_1195_SITE_ROWS = [
    ("incarnation", ("_ensure_store_incarnation_id",), "FROM cache_meta",
     {}, None),
    ("migration_001", ("sync_cache",), "001_dedup_highest_wins", {}, None),
    ("feed_readiness", ("accounting_feed_armed",
                        "accounting_provider_readiness"), "", {}, None),
    ("generation", ("_ensure_claude_accounting_generation",), "", {}, None),
    ("attribution_schema", ("claude_attribution_schema_present",),
     "sqlite_master", {}, None),
    ("attribution_cursor", ("_meta_json", "_stored_cursor"), "", {}, None),
    ("message_backfill_flag", ("sync_cache",),
     "key='conversation_backfill_pending'", {}, None),
    ("ai_titles_flag", ("sync_cache",), "key='ai_titles_backfill_pending'",
     {}, None),
    ("reingest_flags", ("sync_cache",), "'conversation_reingest_pending'",
     {}, None),
    ("title_fts", ("conversation_fts_command", "_consume_title_fts"),
     "INSERT INTO conversation_title_fts", {}, _1195_title_fts_pending),
    ("source_evidence", ("_session_file_rows", "_claude_source_evidence"),
     "", {}, None),
    ("pricing_fingerprint", ("_read_pricing_fingerprint_observation",
                             "_arm_rollup_backfill_on_pricing_change"),
     "", {}, None),
    ("sessions_backfill_flag", ("_conversation_sessions_backfill_pending",),
     "", {}, None),
    ("targeted_global_work", ("_targeted_has_pending_global_work",), "",
     {"only_paths": "s1"}, None),
    ("rebuild_split_flag", ("sync_cache",),
     "conversation_search_split_pending", {"rebuild": True}, None),
    # #1195 6.5 pricing refusal latch: its read and write, the backfill arm
    # on both refusal paths, and the settle of an open episode.
    ("pricing_refusal_read", ("_record_pricing_write_refusal",
                              "_arm_rollup_backfill_on_pricing_change"),
     "FROM cache_meta", {}, _1195_pricing_newer),
    ("pricing_refusal_write", ("_set_cache_meta",
                               "_record_pricing_write_refusal"),
     "INSERT INTO cache_meta", {}, _1195_pricing_newer),
    ("rollup_arm_on_pricing_change", (
        "_arm_rollup_backfill_pending",
        "_arm_rollup_backfill_on_pricing_change"),
     "conversation_sessions_backfill_pending", {}, _1195_pricing_newer),
    ("rollup_arm_on_pricing_change_write", (
        "_set_cache_meta", "_arm_rollup_backfill_pending",
        "_arm_rollup_backfill_on_pricing_change"),
     "INSERT INTO cache_meta", {}, _1195_pricing_newer),
    ("rollup_arm_on_recompute_refusal", (
        "_arm_rollup_backfill_pending", "_recompute_conversation_sessions"),
     "conversation_sessions_backfill_pending", {}, _1195_pricing_newer),
    ("pricing_refusal_clear_read", ("_clear_pricing_write_refusal",),
     "FROM cache_meta", {},
     _1195_pricing_refusal_open),
    ("pricing_refusal_clear_write", ("_set_cache_meta",
                                     "_clear_pricing_write_refusal"),
     "INSERT INTO cache_meta", {}, _1195_pricing_refusal_open),
]


@pytest.mark.parametrize("kind", ["busy", "locked"])
@pytest.mark.parametrize("site,issuers,fragment,kwargs,prep",
                         _1195_SITE_ROWS, ids=[r[0] for r in _1195_SITE_ROWS])
def test_1195_t6_compatibility_probes_refuse_a_busy_and_keep_other_errors(
        env, claude_world, monkeypatch, site, issuers, fragment, kwargs,
        prep, kind):
    """#1195 T6 site rows (A8, §6.5). Detects: a compatibility probe inside
    the Claude accounting sync that reads an exhausted busy wait as an
    absent table, flag, schema, cursor or disarmed store, so the call goes
    on to return totals (or to plan and settle) from a read that never
    happened; and a probe that now also refuses an ordinary error
    (SQLITE_LOCKED here), which keeps today's degrade. The busy is injected
    at the site's own statement, identified by the functions that issued it,
    because a reader never waits on another connection's write lock in WAL."""
    world = claude_world
    world.write("s1", 2)
    world.sync("store")
    world.write("s1", 2)
    if prep is not None:
        prep(world)
    core = world.activate("store")
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    state: dict = {}

    def before(conn, sql):
        if "armed" not in state or "hit" in state or fragment not in sql:
            return
        names = _1195_issuers()
        if names[0] != issuers[0] or not set(issuers[1:]) <= set(names):
            return
        state["hit"] = sql
        raise _1195_error(kind)

    spy.before = before
    sync_kwargs = dict(kwargs)
    if sync_kwargs.get("only_paths") == "s1":
        sync_kwargs["only_paths"] = {str(world.path("s1"))}
    conn = env.ns["open_cache_db"]()
    try:
        state["armed"] = True
        if kind == "busy":
            with pytest.raises(env.cache.ClaudeCacheBusy) as info:
                stats = env.cache.sync_cache(conn, **sync_kwargs)
                pytest.fail(f"the {site} busy did not refuse: {stats}")
            assert info.value.sqlite_errorcode == 5
            assert info.value.__cause__ is not None
            spy.assert_nothing_waits_after_refusal()
        else:
            env.cache.sync_cache(conn, **sync_kwargs)
        assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == (
            _1195_BUSY_MS)
    finally:
        conn.close()
    assert "hit" in state, f"the {site} statement never ran"
    assert _1195_flock_free(core)


# -- T5: non-report callers keep their contracts under a mid-walk busy -------


def _1195_held_world(world, monkeypatch, *, warm: bool = True):
    """A store whose two transcripts each have unapplied lines, a spy, and a
    competing writer that takes the lock after the walk's first batch."""
    if warm:
        world.write("s1", 2)
        world.write("s2", 2)
        world.sync("store")
    world.write("s1", 2)
    world.write("s2", 2)
    core = world.activate("store")
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    writer = _CacheWriter(core.CACHE_DB_PATH)
    record: dict = {}
    _1195_hold_after_first_batch(spy, writer, record)
    return core, spy, writer, record


def _1195_assert_mid_walk_refusal(spy, record) -> None:
    assert record.get("committed"), "the walk never committed a batch"
    refusing = spy.refusing()
    assert refusing.sql == "BEGIN IMMEDIATE", refusing


def test_1195_t5_cache_sync_keeps_its_failure_line(
        env, claude_world, monkeypatch, capsys):
    """#1195 T5 (A7). Detects: `cache-sync --source claude` that exits 0
    after a mid-walk busy (totals missing a file, as before), or that loses
    its existing `[cache-sync] failed:` line and exit 1."""
    core, spy, writer, record = _1195_held_world(claude_world, monkeypatch)
    try:
        capsys.readouterr()
        code = env.ns["main"](["cache-sync", "--source", "claude"])
        captured = capsys.readouterr()
    finally:
        writer.close()
    _1195_assert_mid_walk_refusal(spy, record)
    assert code == 1, (code, captured)
    assert "[cache-sync] failed: database is locked" in captured.err, (
        captured.err)
    assert _1195_flock_free(core)


@pytest.mark.parametrize("mode,oauth,expected", [
    ("background", "ok", 0),
    ("explain", "ok", 5),
    ("explain", "skipped-no-token", 2),
])
def test_1195_t5_hook_tick_keeps_its_failure_path(
        env, claude_world, monkeypatch, capsys, mode, oauth, expected):
    """#1195 T5 (A7). Detects: a Claude Code hook tick that crashes or exits
    nonzero on a mid-walk busy, prints to the hook's stdout, or skips its
    OAuth refresh; and an `--explain` run whose sync failure (rc 5) no
    longer yields to an OAuth outcome's own exit code."""
    import io
    import _cctally_record

    core, spy, writer, record = _1195_held_world(claude_world, monkeypatch)
    calls: list = []

    def refresh(**kwargs):
        calls.append(kwargs)
        return oauth, None

    monkeypatch.setattr(_cctally_record, "_hook_tick_oauth_refresh", refresh)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(
        io.BytesIO(b"{}"), encoding="utf-8"))
    argv = ["hook-tick", "--foreground", "--throttle-seconds", "0"]
    if mode == "explain":
        argv.append("--explain")
    try:
        capsys.readouterr()
        code = env.ns["main"](argv)
        captured = capsys.readouterr()
    finally:
        writer.close()
    _1195_assert_mid_walk_refusal(spy, record)
    assert code == expected, (code, captured)
    assert len(calls) == 1, calls
    if mode == "background":
        assert captured.out == "", captured.out
    else:
        assert "sync_cache failed: database is locked" in captured.err, (
            captured.err)
    assert _1195_flock_free(core)


def test_1195_t5_dashboard_tick_keeps_its_failure_path(
        env, claude_world, monkeypatch):
    """#1195 T5 (A7, R1). Detects: a dashboard tick whose Claude sync meets
    a mid-walk busy and then runs that tick's Codex pass or the read-model
    owner projection, advances `last_sync_at` past a failed sync, or drops
    the `database is locked` error; and a later tick, once the lock is
    free, that does not run both again."""
    import _cctally_core
    import _cctally_read_model_owner

    world = claude_world
    world.write("s1", 2)
    world.write("s2", 2)
    world.activate("store")
    ref = env.ns["_SnapshotRef"](env.ns["_empty_dashboard_snapshot"]())
    locked = env.ns["_make_run_sync_now_locked"](
        ref=ref, hub=env.ns["SSEHub"](), pinned_now=None,
        display_tz_pref_override=None)
    planned: list = []
    projected: list = []
    frontier_mod = sys.modules["_lib_ingest_frontier"]
    real_plan = frontier_mod.DashboardIngestFrontier.plan_provider
    real_discovery_plan = env.cache.discovery_plan
    real_owner_tick = _cctally_read_model_owner.owner_tick

    def plan_provider(self, provider, *args, **kwargs):
        planned.append(provider)
        return real_plan(self, provider, *args, **kwargs)

    def discovery_plan(owner, provider, *args, **kwargs):
        planned.append(provider)
        return real_discovery_plan(owner, provider, *args, **kwargs)

    def owner_tick(*args, **kwargs):
        projected.append(True)
        return real_owner_tick(*args, **kwargs)

    monkeypatch.setattr(frontier_mod.DashboardIngestFrontier,
                        "plan_provider", plan_provider)
    monkeypatch.setattr(env.cache, "discovery_plan", discovery_plan)
    monkeypatch.setattr(_cctally_read_model_owner, "owner_tick", owner_tick)

    def tick():
        planned.clear()
        projected.clear()
        with _cctally_core.establish_authority("process"):
            locked(skip_sync=False)
        return ref.get()

    prior = tick()
    assert prior.last_sync_at is not None and not prior.last_sync_error, (
        prior.last_sync_error)
    assert "codex" in planned and projected
    core, spy, writer, record = _1195_held_world(world, monkeypatch,
                                                 warm=False)
    try:
        failed = tick()
    finally:
        writer.close()
    _1195_assert_mid_walk_refusal(spy, record)
    assert "database is locked" in (failed.last_sync_error or ""), (
        failed.last_sync_error)
    assert failed.last_sync_at == prior.last_sync_at
    assert "codex" not in planned, planned
    assert projected == []
    spy.on_commit = spy.on_busy = None
    later = tick()
    assert not later.last_sync_error, later.last_sync_error
    assert "codex" in planned and projected
    assert later.last_sync_at is not None
    assert later.last_sync_at != prior.last_sync_at


def test_1195_t5_setup_warns_and_continues(
        env, claude_world, monkeypatch, capsys):
    """#1195 T5 (A7). Detects: `setup` whose bootstrap Claude sync meets a
    mid-walk busy and either aborts the install or reports the cache as
    synced; it keeps its existing warning and finishes. Settings and
    symlinks land under the test's own HOME."""
    import _cctally_core

    core, spy, writer, record = _1195_held_world(claude_world, monkeypatch)
    home = pathlib.Path(os.environ["HOME"])
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(_cctally_core, "CLAUDE_SETTINGS_PATH", settings)
    monkeypatch.setitem(env.ns, "_resolve_oauth_token", lambda *a, **k: None)
    try:
        capsys.readouterr()
        code = env.ns["main"](["setup", "--force-dev"])
        captured = capsys.readouterr()
    finally:
        writer.close()
    _1195_assert_mid_walk_refusal(spy, record)
    text = captured.out + captured.err
    assert "sync_cache during bootstrap failed: database is locked" in text, (
        text)
    assert "Synced session cache" not in text, text
    assert code == 0, (code, text)
    assert _1195_flock_free(core)


# -- T7: record-usage keeps a refused observation for replay ----------------


def _1195_usage_obs(at_seconds: int, five: float) -> dict:
    import _lib_journal as J

    at = _ts(at_seconds)
    return J.make_obs(at=at, src="record-usage", provider="claude", payload={
        "captured_at": at, "source": "statusline", "weekly_percent": 7.0,
        "resets_at": int((BASE + dt.timedelta(days=5)).timestamp()),
        "five_hour_percent": five,
        "five_hour_resets_at": (BASE + dt.timedelta(hours=4)).isoformat(
            timespec="seconds")})


def _1195_stats_state(core) -> tuple:
    conn = sqlite3.connect(f"file:{core.DB_PATH}?mode=ro", uri=True)
    try:
        return (conn.execute("SELECT segment, offset FROM journal_cursor "
                             "WHERE id = 1").fetchone(),
                conn.execute("SELECT * FROM weekly_usage_snapshots "
                             "ORDER BY id").fetchall())
    finally:
        conn.close()


def _1195_journal_obs_ids(core) -> list:
    ids = []
    for segment in sorted(core.JOURNAL_DIR.glob("*.jsonl")):
        for line in segment.read_text().splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if record.get("t") == "obs":
                ids.append(record.get("id"))
    return ids


def test_1195_t7_an_aborted_stats_cycle_keeps_the_observation_for_replay(
        env, claude_world, monkeypatch):
    """#1195 T7 (A10). A mid-walk busy inside record-usage's passed-connection
    five-hour derivation. Detects: a cycle that commits the observation's
    snapshot (or moves the stats cursor) without its five-hour totals, a
    refused observation that is lost instead of replayed, and a replay that
    applies it twice or appends a replacement observation."""
    import _cctally_journal as jr

    world = claude_world
    world.write("s1", 2)
    world.write("s2", 2)
    world.sync("store")
    core = world.activate("store")
    jr.append_record(_1195_usage_obs(60, 3.0))
    jr.run_stats_ingest(mode="authoritative")
    world.write("s1", 2)
    world.write("s2", 2)
    refused = _1195_usage_obs(120, 4.0)
    jr.append_record(refused)
    before = _1195_stats_state(core)
    ids_before = _1195_journal_obs_ids(core)
    # Two minutes into the window, so no close is owed and only the derivation
    # under test syncs the cache (#876 spec 4.4).
    monkeypatch.setenv("CCTALLY_AS_OF", _ts(180))
    cctally = sys.modules["cctally"]
    real = cctally.maybe_update_five_hour_block
    raised: list = []

    def derivation(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        except BaseException as exc:
            raised.append(exc)
            raise

    monkeypatch.setattr(cctally, "maybe_update_five_hour_block", derivation)
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    writer = _CacheWriter(core.CACHE_DB_PATH)
    try:
        _1195_hold_after_first_batch(spy, writer, {})
        result = jr.run_stats_ingest(mode="opportunistic")
    finally:
        writer.close()
    assert [type(e).__name__ for e in raised] == ["ClaudeCacheBusy"], raised
    assert type(result.error).__name__ == "ClaudeCacheBusy", result
    assert spy.refusing().sql == "BEGIN IMMEDIATE"
    assert _1195_stats_state(core) == before
    assert refused["id"] in _1195_journal_obs_ids(core)
    spy.on_commit = spy.on_busy = None
    jr.run_stats_ingest(mode="authoritative")
    cursor, rows = _1195_stats_state(core)
    assert cursor != before[0]
    assert len(rows) == len(before[1]) + 1, rows
    assert _1195_journal_obs_ids(core) == ids_before


# -- T1: every Claude report refuses a whole-call busy (Task 5) --------------

#: Inside the seeded subscription week (BASE - 2 d .. BASE + 5 d).
_1195_AS_OF = "2026-07-21T00:00:00Z"
_1195_WINDOW = ["-s", "2026-07-19T00:00:00Z", "-e", "2026-07-21T00:00:00Z"]
_1195_CODEX_SENTENCE = (
    "Codex totals are unavailable because cache.db stayed busy; try again.")


def _1195_seed_usage(core) -> None:
    """One recorded weekly reading for the week that resets at BASE + 5 d,
    ingested before any competitor (its milestone cost sync warms the
    store)."""
    import _cctally_journal as jr

    jr.append_record(_1195_usage_obs(60, 3.0))
    jr.run_stats_ingest(mode="authoritative")


def _1195_seed_reset_week(core) -> None:
    """The seeded week split by a same-window mid-week reset at BASE, so
    `report`'s trend view live-computes the post-reset segment's cost from
    session_entries (`build_trend_view`)."""
    _1195_seed_usage(core)
    conn = sqlite3.connect(core.DB_PATH)
    try:
        end = conn.execute(
            "SELECT week_end_at FROM weekly_usage_snapshots "
            "ORDER BY id DESC LIMIT 1").fetchone()[0]
        conn.execute(
            "INSERT INTO week_reset_events (detected_at_utc, old_week_end_at,"
            " new_week_end_at, effective_reset_at_utc) VALUES (?, ?, ?, ?)",
            # The in-place credit shape: old end == effective moment.
            (BASE.isoformat(), BASE.isoformat(), end, BASE.isoformat()))
        conn.commit()
    finally:
        conn.close()


def _1195_main_ok(env, argv) -> None:
    assert env.ns["main"](argv) == 0, argv


#: Seeds by name: what each T1 row needs before the competitor holds.
_1195_SEEDS = {
    "none": lambda env, core: None,
    "usage": lambda env, core: _1195_seed_usage(core),
    "reset": lambda env, core: _1195_seed_reset_week(core),
    # The configured project leg runs first (Claude decides the sentence);
    # the Codex and global Claude legs come after it.
    "projects": lambda env, core: (
        _1195_seed_usage(core),
        _1195_main_ok(env, ["config", "set", "budget.projects",
                            json.dumps({"/synthetic/g10/claude": 10})]),
        _1195_main_ok(env, ["budget", "set", "50"]),
        _1195_main_ok(env, ["budget", "set", "20", "--vendor", "codex",
                            "--period", "calendar-month"])),
    "global": lambda env, core: (
        _1195_seed_usage(core),
        _1195_main_ok(env, ["budget", "set", "50"])),
}

#: (id, argv builder over the scratch output path, seed, multi-leg).
_1195_T1_ROWS = [
    ("monthly", lambda out: ["monthly", "--since", "20260701", "--until",
                             "20260731", "--json"], "none", False),
    ("weekly", lambda out: ["weekly", "--json"], "none", False),
    ("session-account", lambda out: ["session", "--account", "unattributed",
                                     "--json"], "none", False),
    ("blocks", lambda out: ["blocks", "--json"], "none", False),
    ("claude-daily", lambda out: ["claude", "daily", "--since", "20260701",
                                  "--until", "20260731", "--json"],
     "none", False),
    ("daily-instances", lambda out: ["daily", "--instances", "--since",
                                     "20260701", "--until", "20260731",
                                     "--json"], "none", False),
    ("cache-report-session", lambda out: ["cache-report", "--by-session",
                                          "--json"], "none", False),
    ("project-all", lambda out: ["project", "--source", "all", "--json"],
     "none", True),
    ("diff-sync-all", lambda out: ["diff", "--a", "this-week", "--b",
                                   "last-week", "--sync", "--source", "all",
                                   "--json"], "none", True),
    ("range-cost-all", lambda out: ["range-cost", "--source", "all",
                                    *_1195_WINDOW, "--json"], "none", True),
    ("cache-report-all", lambda out: ["cache-report", "--source", "all",
                                      "--json"], "none", True),
    ("forecast", lambda out: ["forecast", "--json"], "usage", False),
    ("report-reset-week", lambda out: ["report", "--json"], "reset", False),
    ("report-sync-current", lambda out: ["report", "--sync-current",
                                         "--json"], "usage", False),
    ("report-sync-current-all", lambda out: ["report", "--sync-current",
                                             "--source", "all", "--json"],
     "usage", True),
    ("budget-projects", lambda out: ["budget", "--json"], "projects", True),
    ("budget-global", lambda out: ["budget"], "global", False),
    ("sync-week", lambda out: ["sync-week"], "usage", False),
    ("range-cost-output", lambda out: ["range-cost", *_1195_WINDOW,
                                       "--format", "md", "--output",
                                       str(out)], "none", False),
]


def _1195_leg_spy(monkeypatch) -> list:
    """Record every later provider leg a multi-leg report starts: the Codex
    entry read, the Antigravity leg and the budget vendor builders."""
    import _cctally_forecast
    import _cctally_source_analytics as analytics

    legs: list = []

    def wrap(module, name):
        real = getattr(module, name)

        def leg(*args, **kwargs):
            legs.append(name if name != "_build_vendor_budget_inputs"
                        else f"{name}:{kwargs.get('vendor')}")
            return real(*args, **kwargs)
        monkeypatch.setattr(module, name, leg)

    for name in ("_source_entries", "_attach_antigravity_leg",
                 "_antigravity_report_result"):
        wrap(analytics, name)
    wrap(_cctally_forecast, "_build_vendor_budget_inputs")
    return legs


def _1195_whole_call_store(env, world, monkeypatch, seed: str):
    """A warm store seeded as the row needs, with unapplied lines in both
    transcripts, a statement spy and a competing writer (not yet held)."""
    world.write("s1", 2)
    world.write("s2", 2)
    world.sync("store")
    core = world.activate("store")
    monkeypatch.setenv("CCTALLY_AS_OF", _1195_AS_OF)
    _1195_SEEDS[seed](env, core)
    world.write("s1", 2)
    world.write("s2", 2)
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    return core, spy, _CacheWriter(core.CACHE_DB_PATH)


@pytest.mark.parametrize("store_state", ["cold", "delta"])
def test_1195_t1_daily_refuses_a_whole_call_busy(
        env, claude_world, monkeypatch, capsys, store_state):
    """#1195 T1 (A1). Detects: `daily` whose sync meets cache.db held by
    another writer for the whole call and exits 1 with the untyped
    `Error: database is locked` (or prints totals) instead of exit 3 with
    the Claude sentence and nothing on stdout, on a cold (schema-only) and
    on an incremental store."""
    world = claude_world
    world.write("s1", 2)
    world.write("s2", 2)
    if store_state == "delta":
        world.sync("store")
        world.write("s1", 2)
        world.write("s2", 2)
    core = world.activate("store")
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    env.ns["open_cache_db"]().close()
    writer = _CacheWriter(core.CACHE_DB_PATH)
    writer.hold()
    try:
        capsys.readouterr()
        code = env.ns["main"](_1195_DAILY)
        captured = capsys.readouterr()
    finally:
        writer.close()
    _1195_assert_refused(code, captured.out, captured.err)
    assert spy.refusing().elapsed >= _1195_BUSY_MS / 1000 * 0.8
    assert _1195_flock_free(core)


@pytest.mark.parametrize("row", _1195_T1_ROWS, ids=[r[0] for r in _1195_T1_ROWS])
def test_1195_t1_every_claude_report_boundary_refuses_a_whole_call_busy(
        env, claude_world, monkeypatch, capsys, tmp_path, row):
    """#1195 T1 (A1, A6). One row per §6.9 boundary. Detects: a Claude report
    whose sync meets a whole-call busy and exits 1 with `Error: database is
    locked`, prints totals or writes its `--output` file, instead of exit 3
    with the Claude sentence as the last stderr line and nothing on stdout;
    and a multi-leg report that runs a later provider leg (Codex, Antigravity
    or another budget vendor) after the Claude refusal."""
    name, argv, seed, multi_leg = row
    out = tmp_path / "share" / "range-cost.md"
    core, spy, writer = _1195_whole_call_store(env, claude_world, monkeypatch,
                                               seed)
    legs = _1195_leg_spy(monkeypatch)
    writer.hold()
    try:
        capsys.readouterr()
        code = env.ns["main"](argv(out))
        captured = capsys.readouterr()
    finally:
        writer.close()
    _1195_assert_refused(code, captured.out, captured.err)
    assert spy.refusing().elapsed >= _1195_BUSY_MS / 1000 * 0.8
    if multi_leg:
        assert legs == [], legs
    assert not out.exists()
    assert _1195_flock_free(core)


def test_1195_t1_budget_keeps_the_codex_sentence_when_codex_comes_first(
        env, claude_world, monkeypatch, capsys):
    """#1195 T1 preservation control (A6, A9). `budget` with a global Claude
    budget and a Codex budget evaluates Codex spend before the global Claude
    spend. Detects: a Claude boundary that re-types or pre-empts the Codex
    refusal, so the first typed busy no longer decides the sentence."""
    env.rollout("c1", "conv-1195", 2)
    core, spy, writer = _1195_whole_call_store(env, claude_world, monkeypatch,
                                               "global")
    _1195_main_ok(env, ["budget", "set", "20", "--vendor", "codex",
                        "--period", "calendar-month"])
    legs = _1195_leg_spy(monkeypatch)
    writer.hold()
    try:
        capsys.readouterr()
        code = env.ns["main"](["budget"])
        captured = capsys.readouterr()
    finally:
        writer.close()
    assert (code, captured.out) == (3, ""), captured.err
    assert captured.err.splitlines()[-1:] == [_1195_CODEX_SENTENCE]
    assert legs == ["_build_vendor_budget_inputs:codex"], legs


# -- T1d: a debug loader never swallows the refusal (Task 5) ------------------


_1195_T1D_ROWS = [
    ("five-hour-blocks", ["five-hour-blocks", "--debug"]),
    ("cache-report", ["cache-report", "--debug"]),
    ("diff-sync", ["diff", "--a", "this-week", "--b", "last-week", "--sync",
                   "--debug"]),
]


@pytest.mark.parametrize("name,argv", _1195_T1D_ROWS,
                         ids=[r[0] for r in _1195_T1D_ROWS])
def test_1195_t1d_debug_loaders_refuse_instead_of_swallowing(
        env, claude_world, monkeypatch, capsys, name, argv):
    """#1195 T1d (A1). Release-at-first-busy, the first busy met inside the
    `--debug` loader. Detects: a debug loader that turns the typed busy into
    `report unavailable` (its own SQLite catch), so the main path syncs after
    the release and prints totals with exit 0."""
    import _cctally_diff

    core, spy, writer = _1195_whole_call_store(env, claude_world, monkeypatch,
                                               "usage")
    monkeypatch.setitem(env.ns, "_DEBUG_REPORT_EMITTED", False)
    loader_runs: list = []

    def watched(inner):
        def loader(*args, **kwargs):
            before = spy.refusal is None
            try:
                return inner(*args, **kwargs)
            finally:
                loader_runs.append((before, spy.refusal is not None))
        return loader

    real_emit = env.ns["_emit_debug_samples_if_set"]

    def emit(args, entries_or_loader, **kwargs):
        if callable(entries_or_loader):
            entries_or_loader = watched(entries_or_loader)
        return real_emit(args, entries_or_loader, **kwargs)

    monkeypatch.setitem(env.ns, "_emit_debug_samples_if_set", emit)
    monkeypatch.setattr(_cctally_diff, "_emit_diff_debug_samples",
                        watched(_cctally_diff._emit_diff_debug_samples))
    spy.on_busy = writer.release
    writer.hold()
    try:
        capsys.readouterr()
        code = env.ns["main"](argv)
        captured = capsys.readouterr()
    finally:
        writer.close()
    assert loader_runs and loader_runs[0] == (True, True), loader_runs
    _1195_assert_refused(code, captured.out, captured.err)
    assert _1195_flock_free(core)


# -- T3 report-owned rows: a replayed milestone cost sync refuses (Task 6) ---


def _1195_weekly_obs(at_seconds: int, weekly: float) -> dict:
    """A Claude weekly reading for the week that resets at BASE + 5 d, with
    no five-hour fields (so its only Claude sync is the milestone cost
    sync)."""
    import _lib_journal as J

    at = _ts(at_seconds)
    return J.make_obs(at=at, src="record-usage", provider="claude", payload={
        "captured_at": at, "source": "statusline", "weekly_percent": weekly,
        "resets_at": int((BASE + dt.timedelta(days=5)).timestamp())})


def _1195_milestone_spy(monkeypatch, spy) -> list:
    """Per call of the milestone cost sync (`maybe_record_milestone`'s
    `cmd_sync_week`): whether no busy had refused before it, whether one had
    after it, and the exception it raised (None on success)."""
    import _cctally_record

    calls: list = []
    real = _cctally_record.cmd_sync_week

    def cost_sync(*args, **kwargs):
        before = spy.refusal is None
        try:
            result = real(*args, **kwargs)
        except BaseException as exc:
            calls.append((before, spy.refusal is not None, type(exc).__name__))
            raise
        calls.append((before, spy.refusal is not None, None))
        return result

    monkeypatch.setattr(_cctally_record, "cmd_sync_week", cost_sync)
    return calls


@pytest.mark.parametrize("mode", _1195_MODES)
@pytest.mark.parametrize("argv", [["sync-week"],
                                  ["report", "--sync-current", "--json"]],
                         ids=["sync-week", "report-sync-current"])
def test_1195_t3_a_report_owned_cycle_refuses_at_the_milestone_cost_sync(
        env, claude_world, monkeypatch, capsys, mode, argv):
    """#1195 T3 report-owned rows (A3, R-c). A pending Claude observation that
    crosses a weekly milestone precedes the report's own `sync_week`
    operation in the same authoritative cycle. Detects: the milestone cost
    sync's catch-all swallowing the cache busy inside a report-owned cycle,
    so the report waits a second time at the operation's own sync (whole
    call) or prints totals after the competitor releases; and a report-owned
    mark that leaks, so a later unmarked (record-usage) cycle in the same
    process re-raises instead of swallowing as before."""
    import _cctally_journal as jr

    world = claude_world
    world.write("s1", 2)
    world.write("s2", 2)
    world.sync("store")
    core = world.activate("store")
    monkeypatch.setenv("CCTALLY_AS_OF", _1195_AS_OF)
    jr.append_record(_1195_weekly_obs(60, 7.0))
    jr.run_stats_ingest(mode="authoritative")
    jr.append_record(_1195_weekly_obs(120, 9.0))   # pending: crosses 8%, 9%
    world.write("s1", 2)
    world.write("s2", 2)
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    milestone = _1195_milestone_spy(monkeypatch, spy)
    writer = _CacheWriter(core.CACHE_DB_PATH)
    if mode == "release_at_first_busy":
        spy.on_busy = writer.release
    writer.hold()
    try:
        capsys.readouterr()
        code = env.ns["main"](argv)
        captured = capsys.readouterr()
    finally:
        writer.release()
    try:
        _1195_assert_refused(code, captured.out, captured.err)
        assert milestone[:1] == [(True, True, "ClaudeCacheBusy")], milestone
        assert spy.refusing().elapsed >= _1195_BUSY_MS / 1000 * 0.8
        spy.assert_nothing_waits_after_refusal()
        assert _1195_flock_free(core)
        # The same process, unmarked (the record-usage path): the milestone
        # cost sync swallows the busy exactly as before.
        assert env.cache.is_report_owned() is False
        milestone.clear()
        spy.on_busy = None
        writer.hold()
        jr.run_stats_ingest(mode="opportunistic")
        err = capsys.readouterr().err
        assert [call[2] for call in milestone[:1]] == ["ClaudeCacheBusy"], (
            milestone)
        assert "[milestone] cost sync failed: database is locked" in err, err
    finally:
        writer.close()


# -- T10 (Claude routes): a busy inside the correction-recovery retry --------


@pytest.mark.parametrize("retry", ["claude-busy", "unrelated"])
@pytest.mark.parametrize("argv", [["sync-week"],
                                  ["report", "--sync-current", "--json"]],
                         ids=["sync-week", "report-sync-current"])
def test_1195_t10_a_claude_report_refuses_a_busy_in_the_recovery_retry(
        env, claude_world, monkeypatch, capsys, argv, retry):
    """#1195 T10 (A1), the Claude routes. The report's own authoritative
    cycle meets a recovery-eligible correction signal; the single
    correction-recovery retry replays the report's `sync_week` operation,
    whose Claude sync meets a competitor holding cache.db, and wraps the
    busy as `CorrectionRecoveryError`. Detects: the Claude boundary missing
    the typed busy in the explicit cause chain (exit 1 with the recovery
    guidance instead of the busy sentence), and an unrelated retry failure
    being re-typed as a busy."""
    import _cctally_journal as jr
    from test_codex_quota_cli import _t8_hold_at_replay, _t10_retry_seam

    world = claude_world
    world.write("s1", 2)
    world.write("s2", 2)
    world.sync("store")
    core = world.activate("store")
    monkeypatch.setenv("CCTALLY_AS_OF", _1195_AS_OF)
    _1195_seed_usage(core)
    world.write("s1", 2)
    world.write("s2", 2)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    writer = _CacheWriter(core.CACHE_DB_PATH)
    replays = _t8_hold_at_replay(monkeypatch, env.ns, writer)
    seen = _t10_retry_seam(
        monkeypatch, jr,
        None if retry == "claude-busy"
        else sqlite3.OperationalError("disk I/O error"))
    capsys.readouterr()
    try:
        code = env.ns["main"](argv)
        captured = capsys.readouterr()
    finally:
        writer.close()
    last = captured.err.strip().splitlines()[-1]
    if retry == "claude-busy":
        assert (code, captured.out, last) == (3, "", _1195_SENTENCE), (
            captured.err)
        assert replays == ["ClaudeCacheBusy"], replays
    else:
        assert (code, captured.out) == (1, ""), (code, captured.err)
        assert last.startswith("Error: ") and (
            "single correction-recovery retry failed: disk I/O error"
            in last), last
        assert replays == []
    assert seen["recovered"] == 1, seen
    assert seen["attempts"].count("authoritative") == 2, seen
    wrapped = [exc for exc in seen["raised"]
               if isinstance(exc, jr.CorrectionRecoveryError)]
    assert len(wrapped) == 1, seen["raised"]
    busy = env.cache.find_cache_busy_cause(wrapped[0])
    assert (type(busy).__name__ if busy is not None else None) == (
        "ClaudeCacheBusy" if retry == "claude-busy" else None)
    assert _1195_flock_free(core)


# ── #1187 S2 D8 (A6): outside the bulk context the applier is today's ───────


def _s2_journal_quota_obs(env: Env, offset: int) -> None:
    """Journal one Codex quota observation the stats cursor has not consumed,
    so the flow's next ingest cycle hands its cache leg a quota family."""
    import _cctally_journal as journal
    import _lib_journal
    journal.append_record(_lib_journal.make_obs(
        at="2026-07-28T10:00:00Z", src="codex-quota", provider="codex",
        account=None,
        payload={
            "kind": "quota_window_snapshot", "source": "codex",
            "source_root_key": "root-s2", "source_path": "/codex/s2.jsonl",
            "line_offset": offset, "captured_at_utc": "2026-07-28T10:00:00Z",
            "observed_slot": "primary",
            "logical_limit_key": '{"limitId":"native-primary"}',
            "limit_id": "native-primary", "limit_name": "Primary",
            "window_minutes": 300, "used_percent": 42.0,
            "resets_at_utc": "2026-07-28T15:00:00+00:00", "plan_type": "pro",
            "individual_limit_json": None, "reached_type": None,
            "observed_model": MODEL,
        }))


class _S2ApplierSpy:
    """Wraps the ingest cycle's cache leg: records the bulk-context state at
    each call (``None`` where the module has no context), the Codex families
    it carried, every statement its own connection issued, and the
    candidate's applier record after it returned."""

    def __init__(self, journal) -> None:
        self.journal = journal
        self.real = journal._cache_applier
        self.calls: list[tuple] = []
        self.statements: list[str] = []

    def __call__(self, decoded, **kwargs):
        jr = self.journal
        context = getattr(jr, "CODEX_APPLIER_PLANNED", None)
        state = None if context is None else context.get()
        carried = sum(
            1 for rec, _seg, _off in decoded
            if jr._is_codex_quota_obs(rec) or jr._is_codex_file_account_op(rec)
            or jr._is_codex_window_attribution_record(rec))
        real_sqlite3 = jr.sqlite3
        statements = self.statements

        class Tracing(types.ModuleType):
            def __getattr__(self, name):
                return getattr(real_sqlite3, name)

            def connect(self, *args, **kw):
                conn = real_sqlite3.connect(*args, **kw)
                conn.set_trace_callback(statements.append)
                return conn

        jr.sqlite3 = Tracing("sqlite3")
        try:
            return self.real(decoded, **kwargs)
        finally:
            jr.sqlite3 = real_sqlite3
            self.calls.append((state, carried, getattr(
                jr, "LAST_CODEX_APPLIER_RECORD", None)))


def _s2_codex_hook(env: Env, store: CacheStore) -> None:
    store.activate()
    env.mp.setitem(env.ns, "_hook_tick_read_stdin_event", lambda: {
        "event": "Stop", "session_id": "s2-tick", "transcript_path": "",
        "cwd": ""})
    import argparse
    assert env.ns["cmd_hook_tick"](argparse.Namespace(
        explain=False, foreground=True, no_oauth=True, throttle_seconds=None,
        event=None, mock_oauth_response=None, source="codex")) == 0


def _s2_hook_tick(env: Env, store: CacheStore, rollout: Rollout) -> None:
    """A Codex hook tick over new rollout bytes."""
    _append_turn_and_quota(env, rollout, 30.0)
    _s2_codex_hook(env, store)


def _s2_idle_tick(env: Env, store: CacheStore, rollout: Rollout) -> None:
    """A Codex hook tick with no new rollout bytes; its budget leg's ingest
    cycle still hands the cache leg a pending journaled observation."""
    store.activate()
    _s2_journal_quota_obs(env, 10)
    _s2_codex_hook(env, store)


def _s2_budgeted_sync(env: Env, store: CacheStore, rollout: Rollout) -> None:
    _append_turn_and_quota(env, rollout, 30.0)
    store.sync(budget_seconds=1e6)


def _s2_targeted_sync(env: Env, store: CacheStore, rollout: Rollout) -> None:
    """A targeted sync never reconciles (its walk defers the projection), so
    it must not reach the cache leg at all."""
    _append_turn_and_quota(env, rollout, 30.0)
    store.sync(only_paths={str(rollout.path)})
    assert store.file_row(rollout)[1] == rollout.path.stat().st_size


def _s2_reconcile(env: Env, store: CacheStore, rollout: Rollout) -> None:
    """A plain projection reconcile over a sync whose reconcile was
    deferred, so the projection is stale and its ingest cycle runs."""
    _append_turn_and_quota(env, rollout, 30.0)
    store.sync(quota_reconcile="defer")
    store.activate()
    sys.modules["_cctally_quota"].reconcile_codex_quota_projection()


_S2_FLOWS = {
    "hook_tick": _s2_hook_tick,
    "idle_tick": _s2_idle_tick,
    "budgeted_sync": _s2_budgeted_sync,
    "targeted_sync": _s2_targeted_sync,
    "reconcile": _s2_reconcile,
}


@pytest.mark.parametrize("flow", sorted(_S2_FLOWS))
def test_s2_shared_unchanged(env, flow):
    """#1187 S2 D8 (A6; spec §6.2, §8 T-unchanged). Detects: the planned
    applier's bulk context leaking into an ordinary writer — a Codex hook
    tick, an idle dashboard tick, a budgeted or targeted sync, or a plain
    projection reconcile — which would change those paths' transactions
    (an extra read snapshot) and stored state outside the measured bulk pass.
    Every cache-leg call these flows make must run outside the context,
    issue no `BEGIN DEFERRED`, and leave no applier record. Witness: every
    flow but the targeted sync (which defers its reconcile) reached the cache
    leg with a Codex family at least once."""
    import _cctally_journal as journal

    store = CacheStore(env, "store")
    try:
        rollout = _accounting_rollout(env, "s2", "conv-s2")
        _settle(store)
        spy = _S2ApplierSpy(journal)
        env.mp.setattr(journal, "QUOTA_APPLIER", spy)
        _S2_FLOWS[flow](env, store, rollout)
    finally:
        store.close()
    reached = any(carried for _state, carried, _record in spy.calls)
    assert reached is (flow != "targeted_sync"), (
        "the flow's cache-leg witness", spy.calls)
    assert all(state in (False, None) for state, _c, _r in spy.calls), (
        spy.calls)
    assert all(record is None for _s, _c, record in spy.calls), spy.calls
    assert not [s for s in spy.statements
                if " ".join(s.split()).upper().startswith("BEGIN DEFERRED")]
