"""#313 P3: conversation-transcript retention prune kernel (Tasks 8-9).

Covers base-table eligibility (F6), threads-kept for Codex (F5), cost-row
preservation, NULL-identity fallback (F12), the maintenance-flock + throttle
orchestration (F7), and from-zero-replay force prune (F9).
"""
from __future__ import annotations

import datetime as dt
import importlib
import sqlite3
import sys
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parent.parent / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

from conftest import load_script, redirect_paths  # noqa: E402

import _cctally_db as _db  # noqa: E402
import _lib_codex_conversation_query as _cxq  # noqa: E402
from conftest import as_process_owner  # noqa: E402

UTC = dt.timezone.utc

_CORPUS = Path(__file__).resolve().parent / "fixtures" / "codex-parity" / "v1" / "rollouts"


@pytest.fixture(autouse=True)
def _fresh_write_io():
    """#1136 §13.9: a deletion starts only while the process's exclusion ring
    has room, on the real monotonic clock, so one test's marks must not
    exhaust the next test's ring (each visit here would otherwise stop
    before its first group once 15 earlier marks are under 305 s old)."""
    importlib.import_module("_lib_write_io").reset_for_tests()
    yield


def _env(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_cache_db"]()
    retention = importlib.import_module("_lib_conversation_retention")
    return ns, conn, retention


#: #990 (spec D1): the planner helper's real-time floor for the tests whose
#: subject is a chunk's outcome, never the helper's own failure or deadline.
_PLANNER_FLOOR_SECONDS = 30.0


def _floor_planner_budget(monkeypatch, retention) -> None:
    """Give every planner helper of this test 30 s of its own deadline, and
    31 s of subprocess timeout with the 1.0 s start-up slack, instead of a
    direct chunk's 1.5 s default, so a multi-second host stall cannot turn
    the chunk under test into a ``helper_timeout`` refusal (#990). The
    product constants are unchanged, and a passing run never waits on the
    floor: a helper returns in about 0.05 s."""
    monkeypatch.setattr(retention, "_PLANNER_MIN_DEADLINE_SECONDS",
                        _PLANNER_FLOOR_SECONDS)


_OFFSET = [0]


def _seed_msg(conn, session_id, ts, *, source_path="seed.jsonl",
              entry_type="human", text="hello world"):
    _OFFSET[0] += 1
    conn.execute(
        "INSERT INTO conversation_messages "
        "(session_id, uuid, source_path, byte_offset, timestamp_utc, entry_type, text) "
        "VALUES (?,?,?,?,?,?,?)",
        (session_id, f"u-{_OFFSET[0]}", source_path, _OFFSET[0], ts, entry_type, text),
    )
    return _OFFSET[0]


def _claude_line(uuid: str, ts: str, session_id: str = "aged") -> str:
    import json
    return json.dumps({
        "type": "user", "uuid": uuid, "sessionId": session_id,
        "timestamp": ts, "message": {"role": "user", "content": "hello world"},
    }) + "\n"


def _opt_into_retention(ns, days: int = 90) -> None:
    """#965: operational prunes resolve 0 under the test default, so a test
    whose subject is deletion configures its window explicitly (spec 4.5)."""
    ns["save_config"]({"conversation": {"retention_days": days}})


def _fts_count(conn):
    return conn.execute("SELECT count(*) FROM conversation_fts").fetchone()[0]


def _cutoff():
    # Retention boundary: messages strictly before this are prunable.
    return dt.datetime(2026, 1, 18, 0, 0, 0, tzinfo=UTC)


OLD = "2025-08-01T12:00:00.000Z"     # well before the cutoff
OLDER = "2025-07-01T09:00:00.000Z"
FRESH = "2026-07-01T08:00:00.000Z"   # well after the cutoff


def test_old_session_fully_pruned(tmp_path, monkeypatch):
    ns, conn, retention = _env(tmp_path, monkeypatch)
    mid = _seed_msg(conn, "old", OLD)
    _seed_msg(conn, "old", OLDER)
    _seed_msg(conn, "fresh", FRESH)
    conn.execute(
        "INSERT INTO conversation_ai_titles(session_id, ai_title, byte_offset) "
        "VALUES ('old', 'Old title', 1)")
    conn.execute(
        "INSERT INTO conversation_file_touches(message_id, session_id, file_path, tool) "
        "VALUES (?, 'old', '/x.py', 'Edit')", (mid,))
    conn.execute(
        "INSERT INTO conversation_sessions(session_id, msg_count, started_utc, last_activity_utc) "
        "VALUES ('old', 2, ?, ?)", (OLDER, OLD))
    conn.execute(
        "INSERT INTO conversation_sessions(session_id, msg_count, started_utc, last_activity_utc) "
        "VALUES ('fresh', 1, ?, ?)", (FRESH, FRESH))
    conn.commit()
    fts_before = _fts_count(conn)

    stats = retention.prune_conversation_transcripts(conn, cutoff_utc=_cutoff())
    conn.commit()

    assert stats.claude_sessions == 1
    assert stats.claude_messages == 2
    # old session gone everywhere; fresh untouched
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_messages WHERE session_id='old'").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_messages WHERE session_id='fresh'").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_ai_titles WHERE session_id='old'").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_file_touches WHERE session_id='old'").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_sessions WHERE session_id='old'").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_sessions WHERE session_id='fresh'").fetchone()[0] == 1
    # FTS index shrank by exactly the two pruned messages.
    assert _fts_count(conn) == fts_before - 2


def test_stale_rollup_does_not_prune_active_session(tmp_path, monkeypatch):
    """F6: eligibility is decided from the base table, never the rollup. A
    session with a fresh message is kept whole even if its rollup row is
    stale-old."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_msg(conn, "active", OLD)     # an old message ...
    _seed_msg(conn, "active", FRESH)   # ... and a genuinely recent one
    # Stale rollup claims the session last active long ago (would wrongly mark
    # it prunable if the rollup decided eligibility).
    conn.execute(
        "INSERT INTO conversation_sessions(session_id, msg_count, started_utc, last_activity_utc) "
        "VALUES ('active', 2, ?, ?)", (OLD, OLD))
    conn.commit()

    stats = retention.prune_conversation_transcripts(conn, cutoff_utc=_cutoff())
    conn.commit()

    assert stats.claude_sessions == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_messages WHERE session_id='active'").fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_sessions WHERE session_id='active'").fetchone()[0] == 1


def test_all_null_timestamp_session_never_pruned(tmp_path, monkeypatch):
    """F12: a session whose messages are entirely NULL-timestamped is treated
    conservatively and never pruned in isolation."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_msg(conn, "nullts", None)
    _seed_msg(conn, "nullts", None)
    conn.commit()
    retention.prune_conversation_transcripts(conn, cutoff_utc=_cutoff())
    conn.commit()
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_messages WHERE session_id='nullts'").fetchone()[0] == 2


def test_cost_rows_preserved(tmp_path, monkeypatch):
    """Pruning transcripts must never touch cost/usage rows."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_msg(conn, "old", OLD)
    conn.execute(
        "INSERT INTO session_entries "
        "(source_path, line_offset, timestamp_utc, model, output_tokens) "
        "VALUES ('/x.jsonl', 1, ?, 'claude-test', 42)", (OLD,))
    conn.commit()
    before = conn.execute("SELECT COUNT(*) FROM session_entries").fetchone()[0]
    retention.prune_conversation_transcripts(conn, cutoff_utc=_cutoff())
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM session_entries").fetchone()[0] == before == 1


def test_fresh_cache_uses_incremental_auto_vacuum(tmp_path, monkeypatch):
    """A freshly created cache.db must be in INCREMENTAL auto_vacuum mode (2) so
    the retention prune can return freed pages to the OS with an incremental
    vacuum instead of requiring a full ``db vacuum``."""
    _, conn, _ = _env(tmp_path, monkeypatch)
    assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2


def test_codex_events_pruned_threads_retained(tmp_path, monkeypatch):
    """F5: prune only codex_conversation_events; keep codex_conversation_threads
    (and codex_session_entries) so source_analytics's range still resolves."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    conn.execute(
        "INSERT INTO codex_conversation_threads "
        "(conversation_key, source_root_key, native_thread_id, root_thread_id, "
        " source_path, cwd, git_json) "
        "VALUES ('conv-old', 'root-a', 'nt', 'rt', '/c.jsonl', '/proj', '{\"b\":\"main\"}')")
    conn.execute(
        "INSERT INTO codex_conversation_events "
        "(source_path, line_offset, source_root_key, conversation_key, timestamp_utc, payload_json) "
        "VALUES ('/c.jsonl', 1, 'root-a', 'conv-old', ?, '{}')", (OLD,))
    conn.execute(
        "INSERT INTO codex_conversation_events "
        "(source_path, line_offset, source_root_key, conversation_key, timestamp_utc, payload_json) "
        "VALUES ('/c.jsonl', 2, 'root-a', 'conv-fresh', ?, '{}')", (FRESH,))
    conn.execute(
        "INSERT INTO codex_session_entries "
        "(source_path, line_offset, timestamp_utc, session_id, model, input_tokens, "
        " cached_input_tokens, output_tokens, reasoning_output_tokens, total_tokens, "
        " source_root_key, conversation_key) "
        "VALUES ('/c.jsonl', 3, ?, 's', 'gpt-5', 10, 0, 5, 0, 15, 'root-a', 'conv-old')", (OLD,))
    conn.commit()

    stats = retention.prune_conversation_transcripts(conn, cutoff_utc=_cutoff())
    conn.commit()

    assert stats.codex_conversations == 1
    assert stats.codex_events == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_conversation_events WHERE conversation_key='conv-old'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_conversation_events WHERE conversation_key='conv-fresh'"
    ).fetchone()[0] == 1
    # threads + cost entries retained (F5)
    assert conn.execute("SELECT COUNT(*) FROM codex_conversation_threads").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM codex_session_entries").fetchone()[0] == 1
    # the source_analytics join still resolves cwd/git for the pruned range
    joined = conn.execute(
        "SELECT threads.cwd, threads.git_json FROM codex_session_entries AS entries "
        "LEFT JOIN codex_conversation_threads AS threads "
        "  ON threads.conversation_key = entries.conversation_key "
        " AND threads.source_root_key = entries.source_root_key"
    ).fetchone()
    assert joined == ("/proj", '{"b":"main"}')


def test_null_session_grouped_by_source_path(tmp_path, monkeypatch):
    """F12: NULL session_id rows group by source_path so they're bounded."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_msg(conn, None, OLD, source_path="/malformed-old.jsonl")
    _seed_msg(conn, None, OLD, source_path="/malformed-old.jsonl")
    _seed_msg(conn, None, FRESH, source_path="/malformed-fresh.jsonl")
    conn.commit()
    retention.prune_conversation_transcripts(conn, cutoff_utc=_cutoff())
    conn.commit()
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_messages WHERE source_path='/malformed-old.jsonl'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_messages WHERE source_path='/malformed-fresh.jsonl'"
    ).fetchone()[0] == 1


NOW = dt.datetime(2026, 7, 17, 12, 0, 0, tzinfo=UTC)


def test_orchestrator_throttles_and_force_bypasses(tmp_path, monkeypatch):
    """F7 throttle + F9 force. First prune stamps; a second within 24h is
    throttled; force=True (from-zero replay) bypasses and re-trims."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_msg(conn, "old1", OLD)
    conn.commit()

    r1 = retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW, retention_days=180)
    assert r1 is not None and r1.claude_sessions == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_messages WHERE session_id='old1'").fetchone()[0] == 0

    # Simulate a from-zero replay restoring old rows.
    _seed_msg(conn, "old2", OLD)
    conn.commit()
    r2 = retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW + dt.timedelta(hours=1), retention_days=180)
    assert r2 is None  # throttled within 24h
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_messages WHERE session_id='old2'").fetchone()[0] == 1

    r3 = retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW + dt.timedelta(hours=1), retention_days=180, force=True)
    assert r3 is not None and r3.claude_sessions == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_messages WHERE session_id='old2'").fetchone()[0] == 0


def test_orchestrator_runs_again_after_24h(tmp_path, monkeypatch):
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_msg(conn, "old1", OLD)
    conn.commit()
    retention._maybe_prune_conversation_retention(conn, now_utc=NOW, retention_days=180)
    _seed_msg(conn, "old2", OLD)
    conn.commit()
    r = retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW + dt.timedelta(hours=25), retention_days=180)
    assert r is not None
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_messages WHERE session_id='old2'").fetchone()[0] == 0


class _CommitCountingConnection:
    """Proxy that records transaction boundaries and can fail before commit."""

    def __init__(self, conn, *, fail_on_commit=None):
        self._conn = conn
        self.commit_calls = 0
        self.fail_on_commit = fail_on_commit

    def commit(self):
        self.commit_calls += 1
        if self.commit_calls == self.fail_on_commit:
            raise RuntimeError("synthetic intermediate commit failure")
        return self._conn.commit()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_orchestrator_commits_each_pruned_conversation_separately(
    tmp_path, monkeypatch
):
    """#315 + #901: one commit per whole conversation on the visit's own
    deletion connection, then the stamp. Every flock stays held."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    for session_id in ("claude-a", "claude-b", "claude-c"):
        _seed_msg(conn, session_id, OLD)
    for index, conversation_key in enumerate(("codex-a", "codex-b"), start=1):
        _seed_codex_event(
            conn, conversation_key, OLD,
            source_path=f"/{conversation_key}.jsonl", line_offset=index)
    conn.commit()
    opened = []
    real_open = retention._open_deletion_connection

    def counting_open(path):
        proxy = _CommitCountingConnection(real_open(path))
        opened.append(proxy)
        return proxy

    monkeypatch.setattr(retention, "_open_deletion_connection", counting_open)
    stats = retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW, retention_days=180, force=True)

    assert stats is not None and stats.complete
    assert stats.claude_sessions == 3
    assert stats.codex_conversations == 2
    # #1136: each group commits T1 and then its settlement T2.
    assert [proxy.commit_calls for proxy in opened] == [11]  # 5 x 2 + stamp
    assert conn.execute(
        "SELECT COUNT(*) FROM cache_meta "
        "WHERE key='conversation_retention_last_prune_at'"
    ).fetchone()[0] == 1
    conn.close()


def test_intermediate_commit_failure_keeps_completed_groups_and_retries_rest(
    tmp_path, monkeypatch
):
    """#315 partial-progress contract, on the per-visit deletion connection:
    a completed conversation stays pruned AND charged, the active one rolls
    back whole, and no stamp suppresses the retry."""
    import pytest

    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_msg(conn, "a-first", OLD, text="FirstUnique")
    _seed_msg(conn, "b-second", OLD, text="SecondUnique")
    conn.commit()
    real_open = retention._open_deletion_connection
    monkeypatch.setattr(
        retention, "_open_deletion_connection",
        lambda path: _CommitCountingConnection(real_open(path),
                                               fail_on_commit=2))

    with pytest.raises(RuntimeError, match="synthetic intermediate commit failure"):
        retention._maybe_prune_conversation_retention(
            conn, now_utc=NOW, retention_days=180, force=True)
    monkeypatch.setattr(retention, "_open_deletion_connection", real_open)

    remaining = {row[0] for row in conn.execute(
        "SELECT DISTINCT session_id FROM conversation_messages")}
    assert remaining == {"b-second"}
    assert conn.execute(
        "SELECT COUNT(*) FROM cache_meta "
        "WHERE key='conversation_retention_last_prune_at'"
    ).fetchone()[0] == 0
    conn.execute("INSERT INTO conversation_fts(conversation_fts) VALUES('integrity-check')")
    conn.commit()

    retry = retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW, retention_days=180, force=True)

    assert retry is not None and retry.claude_sessions == 1 and retry.complete
    assert conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM cache_meta "
        "WHERE key='conversation_retention_last_prune_at'"
    ).fetchone()[0] == 1
    conn.execute("INSERT INTO conversation_fts(conversation_fts) VALUES('integrity-check')")
    conn.close()


def test_orchestrator_disabled_when_retention_zero(tmp_path, monkeypatch):
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_msg(conn, "old1", OLD)
    conn.commit()
    r = retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW, retention_days=0)
    assert r is None
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_messages WHERE session_id='old1'").fetchone()[0] == 1


def test_orchestrator_skips_when_maintenance_flock_contended(tmp_path, monkeypatch):
    """F7: a dedicated non-blocking maintenance flock serializes prune attempts
    across processes; a contended flock skips cleanly without stamping."""
    import fcntl
    import _cctally_core
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_msg(conn, "old1", OLD)
    conn.commit()
    held = open(_cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH, "w")
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        r = retention._maybe_prune_conversation_retention(
            conn, now_utc=NOW, retention_days=180)
        assert r is None
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE session_id='old1'").fetchone()[0] == 1
        # No throttle stamp written, so the next uncontended cycle retries.
        assert conn.execute(
            "SELECT COUNT(*) FROM cache_meta WHERE key='conversation_retention_last_prune_at'"
        ).fetchone()[0] == 0
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()


class _MaintenanceFlockProbingConnection:
    """Proxy that samples the maintenance flock from separate fds mid-pass.

    ``commit()`` fires once per pruned group, deep inside the pass with every
    flock the orchestrator took still held — so these samples describe exactly
    what a concurrent process sees while a prune is running.
    """

    def __init__(self, conn):
        self._conn = conn
        self.shared = []
        self.exclusive = []

    def _sample(self, mode):
        import fcntl
        import _cctally_core
        fh = open(_cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH, "r")
        try:
            fcntl.flock(fh, mode | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            return False
        else:
            fcntl.flock(fh, fcntl.LOCK_UN)
            return True
        finally:
            fh.close()

    def commit(self):
        import fcntl
        self.shared.append(self._sample(fcntl.LOCK_SH))
        self.exclusive.append(self._sample(fcntl.LOCK_EX))
        return self._conn.commit()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_prune_pass_does_not_starve_shared_maintenance_readers(
    tmp_path, monkeypatch
):
    """A running visit stays invisible to the fail-CLOSED panel readers: it
    claims the maintenance flock exclusively, then holds it SHARED, which a
    reader tolerates and a rival `LOCK_EX | LOCK_NB` claim still does not.
    Sampled at every commit of the visit's deletion connection."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    for session_id in ("old1", "old2", "old3"):
        _seed_msg(conn, session_id, OLD)
    conn.commit()
    # The schema and seed can put the WAL just below SQLite's automatic
    # checkpoint. Charge this visit only for its own writes, so the first
    # deletion cannot exhaust the visit budget checkpointing setup pages.
    assert tuple(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()) == (0, 0, 0)
    probes = []
    real_open = retention._open_deletion_connection

    def probing_open(path):
        proxy = _MaintenanceFlockProbingConnection(real_open(path))
        probes.append(proxy)
        return proxy

    monkeypatch.setattr(retention, "_open_deletion_connection", probing_open)
    stats = retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW, retention_days=180, force=True)

    assert stats is not None and stats.claude_sessions == 3
    [probed] = probes
    assert len(probed.shared) >= 3
    assert all(probed.shared), probed.shared
    assert not any(probed.exclusive), probed.exclusive


def test_rebuild_replay_triggers_force_prune_but_noop_sync_does_not(tmp_path, monkeypatch):
    """F9 wiring: a from-zero replay (rebuild) invokes the UNTHROTTLED prune
    (force=True) with the configured window and really deletes; a plain no-op
    sync does not prune at all."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _opt_into_retention(ns)
    cache_mod = importlib.import_module("_cctally_cache")
    retention = importlib.import_module("_lib_conversation_retention")
    project = tmp_path / ".claude" / "projects" / "-Users-u-proj"
    project.mkdir(parents=True, exist_ok=True)
    (project / "aged.jsonl").write_text(
        _claude_line("m-old-1", OLD) + _claude_line("m-old-2", OLDER))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex"))

    calls = []
    real = retention._maybe_prune_conversation_retention

    def spy(conn, *, now_utc, retention_days, force=False, **kwargs):
        calls.append((force, retention_days))
        return real(conn, now_utc=now_utc, retention_days=retention_days,
                    force=force, **kwargs)

    monkeypatch.setattr(retention, "_maybe_prune_conversation_retention", spy)

    conn = ns["open_conversations_db"]()
    try:
        cache_mod.sync_claude_conversations(conn, rebuild=True)
        assert calls == [(True, 90)], "Claude rebuild must force-prune with the configured window"
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE session_id='aged'"
        ).fetchone()[0] == 0, "the forced prune must actually delete the aged transcript"
        calls.clear()
        cache_mod.sync_claude_conversations(conn)
        assert calls == [], "a Claude no-op sync must not prune"
        calls.clear()
        cache_mod.sync_codex_conversations(conn, rebuild=True)
        assert calls == [(True, 90)], "Codex rebuild must force-prune"
        calls.clear()
        cache_mod.sync_codex_conversations(conn)
        assert calls == [], "a Codex no-op sync must not prune"
    finally:
        conn.close()


def test_truncation_replay_force_prunes_aged_transcripts_unthrottled(tmp_path, monkeypatch):
    """#313 P3 (F9), truncation branch: the force-prune gate is
    ``did_from_zero_replay = rebuild or files_reset_truncated > 0``. A
    truncation/requalification re-ingest replays from offset 0 and RESTORES
    >retention-day conversation_messages the throttled prune already trimmed, so
    it must ALSO fire the UNTHROTTLED prune — not only ``--rebuild``. The
    existing F9 test exercises only the ``rebuild`` branch; this drives a REAL
    Claude truncation reingest and asserts the restored aged rows are gone AFTER
    the sync even with a FRESH throttle stamp (which a plain throttled prune
    would honor by skipping)."""
    import json
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _opt_into_retention(ns)
    cache_mod = importlib.import_module("_cctally_cache")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex"))

    projects = tmp_path / ".claude" / "projects" / "-Users-u-proj"
    projects.mkdir(parents=True, exist_ok=True)
    jsonl = projects / "aged.jsonl"

    def _user_line(uuid, ts):
        return json.dumps({
            "type": "user", "uuid": uuid, "sessionId": "aged",
            "timestamp": ts, "message": {"role": "user", "content": "hello world"},
        }) + "\n"

    # v1: two aged (well-before-cutoff) user messages — headroom to shrink.
    jsonl.write_text(_user_line("m-old-1", OLD) + _user_line("m-old-2", OLDER))

    conn = ns["open_conversations_db"](attach_cache=False)
    try:
        cache_mod.sync_claude_conversations(conn)
        # Precondition: the aged session ingested into conversation_messages and
        # the ordinary (non-replay) sync did NOT prune it.
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE session_id='aged'"
        ).fetchone()[0] == 2, "aged transcript rows must ingest on the first sync"

        # A FRESH throttle stamp: a *throttled* prune would skip this cycle. Only
        # the UNTHROTTLED force-prune after a from-zero replay may still trim.
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES "
            "('conversation_retention_last_prune_at', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (dt.datetime.now(UTC).isoformat(),),
        )
        conn.commit()

        # v2: rewrite the file SMALLER (one aged line) → next sync detects
        # truncation → escalation wipes + re-ingests conversation_messages from
        # offset 0 (RESTORING the aged row) → files_reset_truncated increments.
        jsonl.write_text(_user_line("m-old-1", OLD))
        stats = cache_mod.sync_claude_conversations(conn)
        assert stats.files_reset_truncated >= 1, (
            "rewriting the file smaller must trip the truncation escalation"
        )

        # The from-zero replay restored the aged row; the UNTHROTTLED prune must
        # have removed it despite the fresh throttle stamp.
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE session_id='aged'"
        ).fetchone()[0] == 0, (
            "a truncation replay must trigger the UNTHROTTLED retention prune "
            "(F9) — the restored >retention-day rows must be gone even with a "
            "fresh throttle stamp"
        )
    finally:
        conn.close()


def test_cutoff_far_in_past_prunes_nothing(tmp_path, monkeypatch):
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_msg(conn, "s1", OLD)
    _seed_msg(conn, "s1", FRESH)
    conn.commit()
    stats = retention.prune_conversation_transcripts(
        conn, cutoff_utc=dt.datetime(2020, 1, 1, tzinfo=UTC))
    conn.commit()
    assert stats.claude_sessions == 0
    assert stats.claude_messages == 0
    assert conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0] == 2


# ── #294 S6: pruning also removes the Codex normalized derived rows ────────────
#
# S6 added three derived tables (codex_conversation_messages / _rollups /
# _file_touches) + an external-content FTS index over the messages, all derived
# from codex_conversation_events. #313's retention prune predates S6 and only
# deleted the physical events — leaving the derived rows orphaned (stale browse
# rows, stale search hits). The Codex prune leg must now delete the derived rows
# in the SAME transaction as the events, at whole-conversation granularity
# (§3.2 "or-delete"; §3.4 partial-delete rides the per-row FTS triggers, never
# the full-clear 'delete-all').


def _seed_codex_event(conn, ck, ts, *, source_path, line_offset, root_key="root-a"):
    conn.execute(
        "INSERT INTO codex_conversation_events "
        "(source_path, line_offset, source_root_key, conversation_key, timestamp_utc, "
        " payload_json) VALUES (?,?,?,?,?,'{}')",
        (source_path, line_offset, root_key, ck, ts),
    )


def _seed_codex_msg(conn, ck, ts, *, source_path, line_offset, text,
                    kind="assistant", record_family="response_item", root_key="root-a"):
    conn.execute(
        "INSERT INTO codex_conversation_messages "
        "(conversation_key, source_root_key, source_path, line_offset, timestamp_utc, "
        " turn_id, call_id, kind, event_type, record_family, model, text, "
        " content_digest, content_len, detail_json, search_tool, search_thinking) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ck, root_key, source_path, line_offset, ts, "turn-a", None, kind, None,
         record_family, "gpt-x", text, "d" * 32, len(text.encode("utf-8")), None, "", ""),
    )
    return conn.execute(
        "SELECT id FROM codex_conversation_messages "
        "WHERE source_path=? AND line_offset=?", (source_path, line_offset)).fetchone()[0]


def _seed_codex_rollup(conn, ck, ts, *, title, item_count=1, root_key="root-a"):
    conn.execute(
        "INSERT INTO codex_conversation_rollups "
        "(conversation_key, source_root_key, parent_thread_id, item_count, started_utc, "
        " last_activity_utc, project_key, project_label, models_json, title) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (ck, root_key, None, item_count, ts, ts, "project:x", "Proj", '["gpt-x"]', title),
    )


def _seed_codex_touch(conn, ck, message_id, *, source_path, file_path="/f.py",
                      tool="apply_patch"):
    conn.execute(
        "INSERT INTO codex_conversation_file_touches "
        "(message_id, conversation_key, source_path, file_path, tool) VALUES (?,?,?,?,?)",
        (message_id, ck, source_path, file_path, tool),
    )


def test_codex_prune_removes_all_normalized_derived_rows(tmp_path, monkeypatch):
    """A pruned Codex conversation leaves ZERO rows in all three derived tables
    (messages, file_touches, rollups) plus the FTS index — not just the events."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_codex_event(conn, "conv-a", OLD, source_path="/a.jsonl", line_offset=1)
    mid = _seed_codex_msg(conn, "conv-a", OLD, source_path="/a.jsonl", line_offset=1,
                          text="MirrorAlpha aged content")
    _seed_codex_rollup(conn, "conv-a", OLD, title="Aged A")
    _seed_codex_touch(conn, "conv-a", mid, source_path="/a.jsonl")
    conn.commit()

    stats = retention.prune_conversation_transcripts(conn, cutoff_utc=_cutoff())
    conn.commit()

    # Reported counts stay physical-conversation/physical-event — no double-count.
    assert stats.codex_conversations == 1
    assert stats.codex_events == 1
    for table in ("codex_conversation_events", "codex_conversation_messages",
                  "codex_conversation_file_touches", "codex_conversation_rollups"):
        assert conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE conversation_key='conv-a'"
        ).fetchone()[0] == 0, table
    # FTS postings for the pruned conversation are gone (per-row AD trigger).
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_conversation_fts "
        "WHERE codex_conversation_fts MATCH 'MirrorAlpha'").fetchone()[0] == 0


def test_codex_prune_leaves_survivor_searchable_fts_and_like(tmp_path, monkeypatch):
    """Partial-delete policy (§3.4): pruning neighbor A must NOT disturb survivor
    B's postings — B stays searchable in both FTS and LIKE modes."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_codex_event(conn, "conv-a", OLD, source_path="/a.jsonl", line_offset=1)
    _seed_codex_msg(conn, "conv-a", OLD, source_path="/a.jsonl", line_offset=1,
                    text="MirrorAlpha aged content", kind="assistant")
    _seed_codex_rollup(conn, "conv-a", OLD, title="Aged A")
    _seed_codex_event(conn, "conv-b", FRESH, source_path="/b.jsonl", line_offset=1)
    _seed_codex_msg(conn, "conv-b", FRESH, source_path="/b.jsonl", line_offset=1,
                    text="SurvivorBravo fresh content", kind="user")
    _seed_codex_rollup(conn, "conv-b", FRESH, title="Fresh B")
    conn.commit()

    retention.prune_conversation_transcripts(conn, cutoff_utc=_cutoff())
    conn.commit()

    assert conn.execute(
        "SELECT COUNT(*) FROM codex_conversation_messages WHERE conversation_key='conv-b'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_conversation_messages WHERE conversation_key='conv-a'"
    ).fetchone()[0] == 0
    # Raw FTS index: survivor matches, pruned leaves no residue.
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_conversation_fts "
        "WHERE codex_conversation_fts MATCH 'SurvivorBravo'").fetchone()[0] > 0
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_conversation_fts "
        "WHERE codex_conversation_fts MATCH 'MirrorAlpha'").fetchone()[0] == 0
    # Raw LIKE over the base table: survivor matches, pruned absent.
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_conversation_messages WHERE text LIKE '%SurvivorBravo%'"
    ).fetchone()[0] > 0
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_conversation_messages WHERE text LIKE '%MirrorAlpha%'"
    ).fetchone()[0] == 0
    # Search kernel, FTS mode: only the survivor.
    res_fts = _cxq.search_codex_conversations(conn, "SurvivorBravo", effective_speed="standard")
    assert res_fts["mode"] == "fts"
    assert {h["conversation_key"] for h in res_fts["hits"]} == {"conv-b"}
    assert _cxq.search_codex_conversations(
        conn, "MirrorAlpha", effective_speed="standard")["hits"] == []
    # Search kernel, LIKE mode (marker forces the LIKE path): only the survivor.
    conn.execute(
        "INSERT INTO cache_meta(key, value) VALUES('codex_fts_unavailable','1') "
        "ON CONFLICT(key) DO UPDATE SET value='1'")
    res_like = _cxq.search_codex_conversations(conn, "SurvivorBravo", effective_speed="standard")
    assert res_like["mode"] == "like"
    assert {h["conversation_key"] for h in res_like["hits"]} == {"conv-b"}
    assert _cxq.search_codex_conversations(
        conn, "MirrorAlpha", effective_speed="standard")["hits"] == []


def test_codex_prune_removes_from_browse_list_fast_path_and_live_fallback(tmp_path, monkeypatch):
    """The pruned conversation's rollup is gone and list_codex_conversations no
    longer returns it via the stored-rollup fast path OR the live recompute
    fallback (the fallback must not resurrect it from surviving-but-empty state)."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_codex_event(conn, "conv-a", OLD, source_path="/a.jsonl", line_offset=1)
    _seed_codex_msg(conn, "conv-a", OLD, source_path="/a.jsonl", line_offset=1,
                    text="AgedAlpha", kind="user")
    _seed_codex_rollup(conn, "conv-a", OLD, title="Aged A")
    _seed_codex_event(conn, "conv-b", FRESH, source_path="/b.jsonl", line_offset=1)
    _seed_codex_msg(conn, "conv-b", FRESH, source_path="/b.jsonl", line_offset=1,
                    text="FreshBravo", kind="user")
    _seed_codex_rollup(conn, "conv-b", FRESH, title="Fresh B")
    conn.commit()
    pre = _cxq.list_codex_conversations(conn, effective_speed="standard")
    assert {r["conversation_key"] for r in pre["rows"]} == {"conv-a", "conv-b"}

    retention.prune_conversation_transcripts(conn, cutoff_utc=_cutoff())
    conn.commit()

    assert conn.execute(
        "SELECT COUNT(*) FROM codex_conversation_rollups WHERE conversation_key='conv-a'"
    ).fetchone()[0] == 0
    # Fast path (B keeps its stored rollup): only the survivor lists.
    post = _cxq.list_codex_conversations(conn, effective_speed="standard")
    assert {r["conversation_key"] for r in post["rows"]} == {"conv-b"}
    # Live fallback: drop B's rollup so it must live-recompute; the pruned A must
    # NOT resurrect (its messages are gone, so the browse driver never sees it).
    conn.execute("DELETE FROM codex_conversation_rollups WHERE conversation_key='conv-b'")
    conn.commit()
    live = _cxq.list_codex_conversations(conn, effective_speed="standard")
    assert {r["conversation_key"] for r in live["rows"]} == {"conv-b"}


def test_codex_forced_replay_prune_removes_rederived_derived_rows(tmp_path, monkeypatch):
    """F9 end-to-end for the S6 derived tables: a rebuild re-ingests aged events
    AND re-derives their normalized rows; the forced UNTHROTTLED prune must then
    remove the events AND every re-derived derived row, even with a fresh throttle
    stamp (a throttled prune would skip)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    _opt_into_retention(ns)
    cache_mod = importlib.import_module("_cctally_cache")
    provider_root = tmp_path / "provider"
    rollout = provider_root / "sessions" / "2024" / "01" / "10" / "rollout-aged.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    # Age every timestamp in the corpus scenario to well before the 180-day cutoff.
    aged = (_CORPUS / "modern-full.jsonl").read_text().replace("2026-07-14", "2024-01-10")
    rollout.write_text(aged)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))

    conn = ns["open_conversations_db"]()
    try:
        cache_mod.sync_codex_conversations(conn)
        # Precondition: aged rows ingested + normalized; an ordinary sync did not prune.
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_messages").fetchone()[0] > 0
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_events").fetchone()[0] > 0
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_rollups").fetchone()[0] == 1

        # A FRESH throttle stamp: only the UNTHROTTLED force-prune may still trim.
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES "
            "('conversation_retention_last_prune_at', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (dt.datetime.now(UTC).isoformat(),))
        conn.commit()

        # Rebuild = from-zero replay: clears + re-ingests + re-derives, then the
        # forced prune (F9) fires after the flock releases.
        cache_mod.sync_codex_conversations(conn, rebuild=True)

        for table in ("codex_conversation_events", "codex_conversation_messages",
                      "codex_conversation_file_touches", "codex_conversation_rollups"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    finally:
        conn.close()


def test_migration_025_replay_after_prune_does_not_resurrect(tmp_path, monkeypatch):
    """Migration 025 replay (full-clear + re-derive from events) after a prune
    cannot resurrect a pruned conversation: its physical events are gone, so
    replay has nothing to re-derive for it. Non-vacuity is proven first — a
    pre-prune replay DOES reconstruct the conversation from its events."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    cache_mod = importlib.import_module("_cctally_cache")
    provider_root = tmp_path / "provider"
    rollout = provider_root / "sessions" / "2024" / "01" / "10" / "rollout-aged.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    aged = (_CORPUS / "modern-full.jsonl").read_text().replace("2026-07-14", "2024-01-10")
    rollout.write_text(aged)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    retention = importlib.import_module("_lib_conversation_retention")

    conn = ns["open_conversations_db"]()
    try:
        cache_mod.sync_codex_conversations(conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_messages").fetchone()[0] > 0

        # Non-vacuity: 025's clear+replay reconstructs the conversation from its
        # still-present events (proves replay actually re-derives from events).
        _db._codex_conversation_fts_full_clear(conn)
        cache_mod._replay_codex_normalization(conn)
        conn.commit()
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_messages").fetchone()[0] > 0
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_rollups").fetchone()[0] == 1

        # Prune the aged conversation (events + derived rows gone).
        retention.prune_conversation_transcripts(conn, cutoff_utc=_cutoff())
        conn.commit()
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_events").fetchone()[0] == 0

        # A subsequent 025 replay must NOT resurrect it — no events to re-derive.
        _db._codex_conversation_fts_full_clear(conn)
        cache_mod._replay_codex_normalization(conn)
        conn.commit()
        for table in ("codex_conversation_messages", "codex_conversation_rollups",
                      "codex_conversation_file_touches"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    finally:
        conn.close()


# --- #780: the lock race, and bounded reclaim -------------------------------


def _readonly_env(tmp_path, monkeypatch):
    """A real conversations.db with a real WAL, plus its cache.db attachment."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    cache = ns["open_cache_db"]()
    cache.close()
    conn = ns["open_conversations_db"]()
    return ns, conn


def _fill_and_free_pages(conn, rows=2000):
    """Write enough rows to grow the file, then delete them, so the freelist is
    large enough for a chunked reclaim to be observable. Deliberately small: a
    multi-GiB fixture proves nothing this does not."""
    for index in range(rows):
        conn.execute(
            "INSERT OR IGNORE INTO conversation_messages "
            "(session_id,uuid,source_path,byte_offset,timestamp_utc,entry_type,"
            " text,blocks_json) VALUES(?,?,?,?,?,?,?,'[]')",
            (f"s{index}", f"u{index}", "/f.jsonl", index,
             "2020-01-01T00:00:00Z", "assistant", "x" * 500),
        )
    conn.commit()
    conn.execute("DELETE FROM conversation_messages")
    conn.commit()
    return int(conn.execute("PRAGMA freelist_count").fetchone()[0])


def test_the_reader_that_loses_the_write_lock_is_named_by_instrumentation(
        tmp_path, monkeypatch):
    """The deterministic reproduction (#780, spec §4d), on a #901 reclaim
    chunk: the chunk already holds the real write lock (its own BEGIN
    IMMEDIATE), so the seam only signals and waits while a second thread runs
    the old full opener. The failing statement is RECORDED, never predicted."""
    import threading

    ns, conn = _readonly_env(tmp_path, monkeypatch)
    store_mod = ns["_cctally_cache"]._cctally_store
    retention = importlib.import_module("_lib_conversation_retention")
    _floor_planner_budget(monkeypatch, retention)
    freed = _fill_and_free_pages(conn)
    assert freed > 0, "the fixture must really have a freelist to reclaim"
    db_path = retention._resolve_main_db_path(conn)
    conn.close()

    holding = threading.Event()
    release = threading.Event()
    observed = {"statements": [], "failed_on": None, "error": None}
    real_chunk = retention._run_incremental_vacuum_chunk

    def locking_chunk(chunk_conn, pages):
        holding.set()
        release.wait(10)
        return real_chunk(chunk_conn, pages)

    def read_under_the_lock():
        holding.wait(10)
        previous = store_mod._TRACE_HOOK
        store_mod._TRACE_HOOK = observed["statements"].append
        writer = None
        try:
            writer = ns["open_conversations_db"]()
            # #901 Q14: the full opener writes nothing on a current schema, so
            # it no longer needs the write lock (its `PRAGMA auto_vacuum` was
            # the statement that used to lose). The reader takes the lock
            # with a deliberately write-requiring statement instead, with no
            # busy wait, so it loses while the chunk holds the lock.
            writer.execute("PRAGMA busy_timeout=0")
            writer.execute(
                "INSERT INTO cache_meta(key, value) VALUES ('g780-probe', '1') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        except sqlite3.OperationalError as exc:
            observed["error"] = str(exc)
            observed["failed_on"] = (
                observed["statements"][-1] if observed["statements"] else None)
        except Exception as exc:  # noqa: BLE001
            observed["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            store_mod._TRACE_HOOK = previous
            if writer is not None:
                writer.close()
            release.set()

    monkeypatch.setattr(retention, "_run_incremental_vacuum_chunk",
                        locking_chunk)
    reader = threading.Thread(target=as_process_owner(read_under_the_lock),
                              daemon=True)
    reader.start()
    reclaim = retention.open_reclaim_connection(db_path)
    retention.normalize_reclaim_record(reclaim, NOW)
    try:
        retention.reclaim_chunk(reclaim, now_utc=NOW, pages=16)
    finally:
        release.set()
        reader.join(20)
        reclaim.close()

    assert holding.is_set(), "the chunk seam must really have held the lock"
    assert observed["statements"], (
        "the reader opener must have executed at least one statement under "
        f"the held write lock; error was {observed['error']!r}"
    )
    if observed["failed_on"] is not None:
        assert "flock" not in str(observed["failed_on"]).lower()
    assert "PRAGMA auto_vacuum=INCREMENTAL" not in observed["statements"], (
        "a current-schema open reissued the write-capable auto_vacuum pragma")
    assert str(observed["failed_on"]).startswith(
        "INSERT INTO cache_meta(key, value) VALUES ('g780-probe'"), (
        f"the instrumentation reported {observed['failed_on']!r} — record the "
        "new loser here rather than keeping a stale one"
    )
    assert "locked" in (observed["error"] or "")


def test_a_current_schema_open_writes_nothing(tmp_path, monkeypatch):
    """#901 Q14: opening a store whose schema is current writes no page.

    A pinned reader keeps every frame in the WAL, so the WAL's growth across
    one more open-and-close of each full writable opener is what it wrote;
    `PRAGMA auto_vacuum` rewrote page 1 on every conversations.db open."""
    ns, conn = _readonly_env(tmp_path, monkeypatch)
    conn.close()
    store_mod = ns["_cctally_cache"]._cctally_store
    core = sys.modules["_cctally_core"]
    paths = {
        "conversations.db": Path(core.CONVERSATIONS_DB_PATH),
        "cache.db": Path(core.CACHE_DB_PATH),
    }
    pinned = []
    for path in paths.values():
        reader = sqlite3.connect(path)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        pinned.append(reader)
    statements: list[str] = []
    previous = store_mod._TRACE_HOOK
    try:
        before = {name: _wal_bytes(path) for name, path in paths.items()}
        store_mod._TRACE_HOOK = statements.append
        try:
            for opener in ("open_conversations_db", "open_cache_db"):
                ns[opener]().close()
        finally:
            store_mod._TRACE_HOOK = previous
        after = {name: _wal_bytes(path) for name, path in paths.items()}
    finally:
        for reader in pinned:
            reader.rollback()
            reader.close()
    assert after == before, (after, before)
    assert not any(s.startswith("PRAGMA auto_vacuum=") for s in statements), (
        statements)


def _wal_bytes(path: Path) -> int:
    wal = Path(f"{path}-wal")
    return wal.stat().st_size if wal.exists() else 0


def test_the_readonly_opener_does_not_execute_the_two_write_pragmas(
        tmp_path, monkeypatch):
    """The GREEN half: whatever the old opener loses on, the new one cannot,
    because it never issues either write-capable pragma.

    The store module has to come off the loaded namespace, exactly as the
    sibling RED case above says. `load_script()` calls
    `_script_loader._drop_stale_siblings()`, which evicts every `_cctally_*`
    entry from `sys.modules`, so a bare `import _cctally_store` taken before
    `_readonly_env` binds an instance the reloaded `cctally` no longer uses.
    Arming the hook on that instance records nothing, and the two pragma
    assertions then pass against an empty string — verified by running this
    case with the stale import and the `assert seen` below, which failed with
    `assert []`."""
    ns, conn = _readonly_env(tmp_path, monkeypatch)
    conn.close()
    cache_mod = ns["_cctally_cache"]
    store_mod = cache_mod._cctally_store
    seen = []
    previous = store_mod._TRACE_HOOK
    store_mod._TRACE_HOOK = seen.append
    try:
        reader = cache_mod.open_conversations_db_readonly()
    finally:
        store_mod._TRACE_HOOK = previous
    try:
        assert seen, (
            "the trace hook recorded nothing, so the two assertions below "
            "would pass against an empty string and certify nothing")
        lowered = " ".join(seen).lower()
        assert "auto_vacuum=" not in lowered.replace(" ", "")
        assert "journal_mode=" not in lowered.replace(" ", "")
        # Both query paths still serve.
        reader.execute(
            "SELECT COUNT(*) FROM conversation_messages "
            "WHERE text LIKE ?", ("%needle%",)).fetchone()
        try:
            reader.execute(
                "SELECT COUNT(*) FROM conversation_fts "
                "WHERE conversation_fts MATCH ?", ("needle",)).fetchone()
        except sqlite3.OperationalError:
            pass  # fts5 unavailable on this build; the LIKE path above covers it
    finally:
        reader.close()


def test_the_backlog_ceiling_refuses_a_new_rebuild(tmp_path, monkeypatch):
    """#780 + #901: judged on the OBSERVED freelist; a stale record alone
    refuses nothing."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    conv = ns["open_conversations_db"]()
    try:
        monkeypatch.setattr(retention, "observed_reclaim_backlog_bytes",
                            lambda c: retention.RECLAIM_CEILING_BYTES)
        stats = ns["sync_claude_conversations"](conv, rebuild=True)
        assert stats.deferred_reason == "reclaim_backlog_over_ceiling"
        monkeypatch.setattr(retention, "observed_reclaim_backlog_bytes",
                            lambda c: retention.RECLAIM_CEILING_BYTES - 1)
        retention._write_reclaim_pending(conv, {
            "freelist_count": 9_999_999,
            "unreclaimed_bytes": retention.RECLAIM_CEILING_BYTES})
        conv.commit()
        stats = ns["sync_claude_conversations"](conv, rebuild=True)
        assert stats.deferred_reason != "reclaim_backlog_over_ceiling"
    finally:
        conv.close()


def _doctor_state(**kw):
    """A DoctorState with only the fields under test set; every other field
    falls back to its dataclass default or None."""
    import dataclasses
    import _lib_doctor as doctor

    fields = {
        f.name: (f.default if f.default is not dataclasses.MISSING else None)
        for f in dataclasses.fields(doctor.DoctorState)
    }
    fields.update(kw)
    return doctor.DoctorState(**fields)


def test_the_backlog_ceiling_raises_a_doctor_fail(tmp_path, monkeypatch):
    import _lib_doctor as doctor

    retention = importlib.import_module("_lib_conversation_retention")
    pages = retention.RECLAIM_CEILING_BYTES // 4096
    fail = doctor._check_db_conversations_reclaimable(_doctor_state(
        conversations_db_page_count=pages * 2,
        conversations_db_freelist_count=pages,
        conversations_db_page_size=4096))
    assert fail.severity == "fail"
    stale_record_only = doctor._check_db_conversations_reclaimable(_doctor_state(
        conversations_db_page_count=1000, conversations_db_freelist_count=10,
        conversations_db_page_size=4096,
        conversations_reclaim_pending={
            "freelist_count": 1,
            "unreclaimed_bytes": retention.RECLAIM_CEILING_BYTES}))
    assert stale_record_only.severity == "ok"


def _reclaim_warn_state(**kw):
    pages = 4 * 1024 * 1024 * 1024 // 4096          # 4 GiB free, 40%
    return _doctor_state(conversations_db_page_count=int(pages * 2.5),
                         conversations_db_freelist_count=pages,
                         conversations_db_page_size=4096, **kw)


def test_the_reclaim_warn_distinguishes_a_paced_wait_from_a_refusal():
    """#901 Q9 (§5.4 Doctor): a planner refusal is named by reason, never
    reported as pacing progress; the §5.7 summary is unchanged."""
    import _lib_doctor as doctor

    paced = doctor._check_db_conversations_reclaimable(_reclaim_warn_state())
    assert paced.severity == "warn"
    assert paced.summary == (
        "Reclaiming 4.0 GiB of free transcript space at a paced rate.")
    assert (paced.details["reclaim_wait"], paced.details["reclaim_refusal"]) \
        == ("paced", None)
    refused = doctor._check_db_conversations_reclaimable(_reclaim_warn_state(
        dashboard_disk_writes={"mode": "discovery", "instances": [
            {"port": 8789, "probe": "ok", "write_io": {"reclaimRefusal": {
                "reason": "wal_checksum_mismatch",
                "at": "2026-10-03T12:31:00Z"}}},
            {"port": 8790, "probe": "ok", "write_io": {"reclaimRefusal": {
                "reason": "read_budget_exhausted",
                "at": "2026-10-03T12:35:00Z"}}}]}))
    assert refused.severity == "warn"
    assert refused.summary == paced.summary
    assert refused.details["reclaim_wait"] == "refused"
    assert refused.details["reclaim_refusal"] == {
        "reason": "read_budget_exhausted", "at": "2026-10-03T12:35:00Z",
        "port": 8790}
    assert "refused (read budget exhausted)" in refused.remediation
    failing = doctor._check_db_conversations_reclaimable(_reclaim_warn_state(
        conversations_reclaim_pending={"eligible": True, "last_failure": {
            "reason": "no_checkpoint_on_close_unavailable",
            "at": "2026-10-03T12:00:00Z"}}))
    assert failing.details["reclaim_wait"] == "failing"


# ── #965 T3: in-process prune paths keep expired fixtures under the test default ──

_WINDOWS = pytest.mark.parametrize("window", [None, 30], ids=["test-default", "explicit-window"])


def _t3_env(tmp_path, monkeypatch, window):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    if window is not None:
        _opt_into_retention(ns, window)
    provider = tmp_path / "provider"
    rollout = provider / "sessions" / "2024" / "01" / "10" / "rollout-aged.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text((_CORPUS / "modern-full.jsonl").read_text()
                       .replace("2026-07-14", "2024-01-10"))
    monkeypatch.setenv("CODEX_HOME", str(provider))
    project = tmp_path / ".claude" / "projects" / "-Users-u-retention-965"
    project.mkdir(parents=True, exist_ok=True)
    jsonl = project / "aged.jsonl"
    jsonl.write_text(_claude_line("t3-old-1", OLD) + _claude_line("t3-old-2", OLDER))
    return ns, importlib.import_module("_cctally_cache"), jsonl


def _messages(conn, provider):
    sql = ("SELECT COUNT(*) FROM conversation_messages WHERE session_id='aged'"
           if provider == "claude" else "SELECT COUNT(*) FROM codex_conversation_messages")
    return conn.execute(sql).fetchone()[0]


def _expect(conn, window, provider):
    count = _messages(conn, provider)
    if window is None:
        assert count > 0, (f"{provider}: the test default deleted an expired fixture "
                           f"(message count {count})")
    else:
        assert count == 0, f"{provider}: an explicit {window}-day window deleted nothing"


@_WINDOWS
def test_965_rebuild_replays_keep_expired_fixtures(tmp_path, monkeypatch, window):
    ns, cache_mod, _ = _t3_env(tmp_path, monkeypatch, window)
    conn = ns["open_conversations_db"]()
    try:
        cache_mod.sync_claude_conversations(conn, rebuild=True)
        _expect(conn, window, "claude")
        cache_mod.sync_codex_conversations(conn, rebuild=True)
        _expect(conn, window, "codex")
    finally:
        conn.close()


@_WINDOWS
def test_965_a_truncation_replay_keeps_expired_fixtures(tmp_path, monkeypatch, window):
    ns, cache_mod, jsonl = _t3_env(tmp_path, monkeypatch, window)
    conn = ns["open_conversations_db"]()
    try:
        cache_mod.sync_claude_conversations(conn)
        assert _messages(conn, "claude") == 2, "an ordinary sync never prunes"
        jsonl.write_text(_claude_line("t3-old-1", OLD))
        stats = cache_mod.sync_claude_conversations(conn)
        assert stats.files_reset_truncated >= 1, "the rewrite must trip the truncation replay"
        _expect(conn, window, "claude")
    finally:
        conn.close()


@_WINDOWS
def test_965_the_codex_replay_marker_keeps_expired_fixtures(tmp_path, monkeypatch, window):
    ns, cache_mod, _ = _t3_env(tmp_path, monkeypatch, window)
    key = cache_mod.CODEX_CONVERSATION_REPLAY_FROM_ZERO_KEY
    conn = ns["open_conversations_db"]()
    try:
        cache_mod.sync_codex_conversations(conn)
        assert _messages(conn, "codex") > 0, "an ordinary sync never prunes"
        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)", (key, "1"))
        conn.commit()
        stats = cache_mod.sync_codex_conversations(conn)
        assert stats.deferred_reason is None, stats.deferred_reason
        assert conn.execute("SELECT 1 FROM cache_meta WHERE key=?", (key,)).fetchone() is None, (
            "the byte-zero replay did not run")
        _expect(conn, window, "codex")
    finally:
        conn.close()


@_WINDOWS
def test_965_the_dashboard_prune_keeps_expired_fixtures(tmp_path, monkeypatch, window):
    ns, cache_mod, _ = _t3_env(tmp_path, monkeypatch, window)
    conn = ns["open_conversations_db"]()
    try:
        cache_mod.sync_claude_conversations(conn)
        cache_mod.sync_codex_conversations(conn)
        assert _messages(conn, "claude") > 0 and _messages(conn, "codex") > 0
    finally:
        conn.close()
    importlib.import_module("_cctally_dashboard")._dashboard_maybe_prune_retention()
    conn = ns["open_conversations_db"]()
    try:
        _expect(conn, window, "claude")
        _expect(conn, window, "codex")
    finally:
        conn.close()


# ── #1157 spec §3.8: the slice fence and the forced-retention debt ─────────


def _meta_value(conn, key):
    row = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                       (key,)).fetchone()
    return None if row is None else row[0]


def _arm(conn, key):
    conn.execute("INSERT OR REPLACE INTO cache_meta(key, value) VALUES (?, '1')",
                 (key,))
    conn.commit()


def _seed_both_expired(conn):
    _seed_msg(conn, "old-claude", OLD)
    _seed_codex_event(conn, "conv-a", OLD, source_path="/a.jsonl",
                      line_offset=1)
    _seed_codex_msg(conn, "conv-a", OLD, source_path="/a.jsonl",
                    line_offset=1, text="aged codex content")
    conn.commit()


def _expired_counts(conn):
    return (
        conn.execute("SELECT COUNT(*) FROM conversation_messages "
                     "WHERE session_id='old-claude'").fetchone()[0],
        conn.execute("SELECT COUNT(*) FROM codex_conversation_messages "
                     "WHERE conversation_key='conv-a'").fetchone()[0])


@pytest.mark.parametrize("force", [False, True], ids=["ordinary", "forced"])
def test_an_armed_slice_fence_defers_every_visit_for_both_providers(
        tmp_path, monkeypatch, force):
    """While a sliced Codex conversation pass is open, a conversation may
    hold an old committed contributor while a recent one still waits,
    unread, for a later slice; a visit then would expire it for good. So an
    ordinary or a forced visit deletes nothing for EITHER provider and leaves
    the shared continuation, the applied cutoff and the due state as they
    were (a Claude deletion would advance the shared cutoff that Codex
    verification reads as proof that absent rows expired). Detects: lost
    Codex history across a slice boundary, or a cutoff that over-claims."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_both_expired(conn)
    _arm(conn, retention.SLICE_FENCE_KEY)
    record = retention.read_reclaim_pending(conn)
    result = retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW, retention_days=180, force=force)
    assert not (result and result.total_rows), result
    assert _expired_counts(conn) == (1, 1)
    assert _meta_value(conn, retention._RETENTION_LAST_PRUNE_KEY) is None
    assert _meta_value(conn, retention.APPLIED_CUTOFF_KEY) is None
    assert retention.read_reclaim_pending(conn) == record
    conn.execute("DELETE FROM cache_meta WHERE key=?",
                 (retention.SLICE_FENCE_KEY,))
    conn.commit()
    result = retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW, retention_days=180, force=force)
    assert result is not None and result.complete, result
    assert _expired_counts(conn) == (0, 0)


def _conversations_env(tmp_path, monkeypatch):
    """A real conversations store, as the production visits open it."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    conn = ns["open_conversations_db"](attach_cache=False)
    return ns, conn, importlib.import_module("_lib_conversation_retention")


def _seed_claude_rows(conn, session_id, rows):
    batch = []
    for _ in range(rows):
        _OFFSET[0] += 1
        batch.append((session_id, f"u-{_OFFSET[0]}", f"/{session_id}.jsonl",
                      _OFFSET[0], OLD, "assistant", "x" * 200))
    conn.executemany(
        "INSERT INTO conversation_messages (session_id, uuid, source_path, "
        "byte_offset, timestamp_utc, entry_type, text, blocks_json) "
        "VALUES (?,?,?,?,?,?,?,'[]')", batch)
    conn.commit()


def _session_rows(conn, session_id):
    return conn.execute("SELECT COUNT(*) FROM conversation_messages "
                        "WHERE session_id=?", (session_id,)).fetchone()[0]


def _set_debt(conn, retention, token):
    conn.execute("INSERT OR REPLACE INTO cache_meta(key, value) VALUES (?, ?)",
                 (retention.FORCED_RETENTION_DEBT_KEY, token))
    conn.commit()


def _production_visit(retention, conn, shape, now):
    """The two call shapes that service the debt: the dashboard's ordinary
    budgeted visit and the unbudgeted forced visit after a whole-scope
    pass."""
    if shape == "dashboard":
        return retention._maybe_prune_conversation_retention(
            conn, now_utc=now, retention_days=180,
            scan_budget_s=retention.SCAN_SLICE_SECONDS)
    return retention._maybe_prune_conversation_retention(
        conn, now_utc=now, retention_days=180, force=True)


_SHAPES = pytest.mark.parametrize("shape", ["dashboard", "forced"])


@_SHAPES
def test_a_held_cursor_from_before_the_arming_is_discarded(
        tmp_path, monkeypatch, shape):
    """A paced dashboard visit stops with its cursor past session ``s-m``;
    a replay then restores the expired ``s-a`` behind that cursor and arms a
    new debt generation. The next visit, in either production shape, must
    judge ``s-a``: a budgeted visit keeps its held cursor only when it
    started under the current generation, and an unbudgeted one always
    enumerates from the beginning. Detects a replay-restored expired
    transcript kept forever behind a held cursor by a visit that still
    settles the debt."""
    ns, conn, retention = _conversations_env(tmp_path, monkeypatch)
    # #1136: X unavailable, so each deletion keeps its reservation R and the
    # 400-row group puts the first visit in debt (a measured charge would
    # let it complete, and there would be no held cursor to test).
    wio = importlib.import_module("_lib_write_io")
    wio.reset_for_tests(counter=wio.ProcessWriteCounter(platform="win32"))
    _seed_claude_rows(conn, "s-m", 400)
    _seed_claude_rows(conn, "s-z", 1)
    _set_debt(conn, retention, "gen-1")
    first = _production_visit(retention, conn, "dashboard", NOW)
    assert first is not None and not first.complete, first
    assert (_session_rows(conn, "s-m"), _session_rows(conn, "s-z")) == (0, 1)
    _seed_claude_rows(conn, "s-a", 1)
    _set_debt(conn, retention, "gen-2")
    later = _production_visit(retention, conn, shape,
                              NOW + dt.timedelta(minutes=2))
    assert later is not None and later.complete, later
    assert _session_rows(conn, "s-a") == 0, (
        "the visit resumed behind the replay-restored expired session")
    assert _session_rows(conn, "s-z") == 0
    assert later.debt_settled
    assert _meta_value(conn, retention.FORCED_RETENTION_DEBT_KEY) is None
    conn.close()


@_SHAPES
def test_a_rearm_during_an_enumeration_survives_its_completion(
        tmp_path, monkeypatch, shape):
    """A new debt generation armed while an enumeration runs (a dashboard's
    Claude replay arms it outside the provider locks) may restore rows that
    enumeration has already passed, so the enumeration's completion leaves
    it armed (compare-and-delete), and the next visit, due because of the
    debt though the daily throttle is not, settles it. Detects a re-armed
    obligation dropped by the visit that was already under way."""
    ns, conn, retention = _conversations_env(tmp_path, monkeypatch)
    _seed_claude_rows(conn, "s-a", 1)
    _seed_claude_rows(conn, "s-b", 1)
    _set_debt(conn, retention, "gen-1")
    real = retention.delete_group
    rearmed = []

    def rearm_then_delete(*args, **kwargs):
        if not rearmed:
            rearmed.append(1)
            _set_debt(conn, retention, "gen-2")
        return real(*args, **kwargs)
    monkeypatch.setattr(retention, "delete_group", rearm_then_delete)
    result = _production_visit(retention, conn, shape, NOW)
    assert result is not None and result.complete, result
    assert rearmed and not result.debt_settled
    assert _meta_value(conn, retention.FORCED_RETENTION_DEBT_KEY) == "gen-2"
    assert _meta_value(conn, retention._RETENTION_LAST_PRUNE_KEY) is not None
    monkeypatch.setattr(retention, "delete_group", real)
    settling = _production_visit(retention, conn, shape,
                                 NOW + dt.timedelta(minutes=1))
    assert settling is not None and settling.complete, settling
    assert settling.debt_settled
    assert _meta_value(conn, retention.FORCED_RETENTION_DEBT_KEY) is None
    conn.close()


@pytest.mark.parametrize("entry", ["owner", "request"])
def test_a_dashboard_claude_replay_arms_the_debt_instead_of_visiting(
        tmp_path, monkeypatch, entry):
    """In a dashboard process a from-zero Claude replay arms the debt at
    the shared tail before the request-entry hand-over, and runs no visit
    inline (the visit enumerates both providers); the dashboard's ordinary
    budgeted visit then deletes the restored expired rows and settles the
    debt. A request-entry replay also hands the prune over as pending.
    Detects a full both-provider retention visit inside the dashboard, or
    replay-restored expired Claude transcripts kept until the next daily
    visit, including after a request-entry replay whose in-memory hand-over
    makes nothing due (complete-diff review F3 and its verification)."""
    import _cctally_core
    ns, cache_mod, _ = _t3_env(tmp_path, monkeypatch, 30)
    retention = importlib.import_module("_lib_conversation_retention")
    monkeypatch.setattr(_cctally_core, "_DASHBOARD_PROCESS", True)
    visits = []
    monkeypatch.setattr(cache_mod, "_force_retention_prune_after_replay",
                        lambda *a, **k: visits.append(1))
    conn = ns["open_conversations_db"]()
    try:
        if entry == "request":
            with _cctally_core.request_ingest_scope(
                    "sync_claude_conversations") as request:
                cache_mod.sync_claude_conversations(conn, rebuild=True)
            assert "retention_prune_pending" in request.pending
        else:
            cache_mod.sync_claude_conversations(conn, rebuild=True)
        assert visits == [], "the dashboard ran the forced visit inline"
        assert _messages(conn, "claude") > 0
        assert _meta_value(conn, retention.FORCED_RETENTION_DEBT_KEY) is not None
    finally:
        conn.close()
    importlib.import_module("_cctally_dashboard")._dashboard_maybe_prune_retention()
    conn = ns["open_conversations_db"]()
    try:
        assert _messages(conn, "claude") == 0
        assert _meta_value(conn, retention.FORCED_RETENTION_DEBT_KEY) is None
    finally:
        conn.close()


@pytest.mark.parametrize("failure", ["contended", "failed"])
def test_a_visit_that_does_not_complete_keeps_the_debt(
        tmp_path, monkeypatch, failure):
    """A contended or failing forced visit leaves the debt armed, so the
    next eligible pass retries it. Detects the obligation dropped by a visit
    that never ran to completion."""
    import fcntl
    import _cctally_core
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_both_expired(conn)
    _arm(conn, retention.FORCED_RETENTION_DEBT_KEY)
    held = None
    if failure == "contended":
        held = open(_cctally_core.CONVERSATIONS_LOCK_CODEX_PATH, "w")
        fcntl.flock(held, fcntl.LOCK_EX)
    else:
        def broken(*_a, **_k):
            raise sqlite3.OperationalError("injected deletion failure")
        monkeypatch.setattr(retention, "delete_group", broken)
    try:
        try:
            retention._maybe_prune_conversation_retention(
                conn, now_utc=NOW, retention_days=180, force=True)
        except sqlite3.OperationalError:
            assert failure == "failed"
    finally:
        if held is not None:
            fcntl.flock(held, fcntl.LOCK_UN)
            held.close()
    assert _meta_value(conn, retention.FORCED_RETENTION_DEBT_KEY) == "1"


def test_disabled_retention_records_and_settles_the_debt(
        tmp_path, monkeypatch):
    """With retention disabled the forced visit deletes nothing, records its
    disposition and deletes the debt under the provider locks; an ordinary
    visit still does nothing at all. Detects armed debt that a disabled
    store keeps forever (every whole-scope pass would fund a child for it)."""
    ns, conn, retention = _env(tmp_path, monkeypatch)
    _seed_both_expired(conn)
    _arm(conn, retention.FORCED_RETENTION_DEBT_KEY)
    assert retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW, retention_days=0) is None
    assert _meta_value(conn, retention.FORCED_RETENTION_DEBT_KEY) == "1"
    result = retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW, retention_days=0, force=True)
    assert result is not None and result.disabled and result.debt_settled
    assert _expired_counts(conn) == (1, 1)
    assert _meta_value(conn, retention.FORCED_RETENTION_DEBT_KEY) is None
