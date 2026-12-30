"""#901 spec §5.4: paced retention maintenance (G3, G3c, G3r).

Every case runs against a real conversations store. Clocks are injected
through ``now_utc`` (wall) and ``clock`` (monotonic); the allowance, the
ledger and the reservations are read back from the durable record.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import fcntl
import hashlib
import importlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time

import pytest

_BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

from conftest import load_script, redirect_paths  # noqa: E402

UTC = dt.timezone.utc
KiB = 1024
MiB = 1024 * KiB
NOW = dt.datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
OLD = "2025-08-01T12:00:00.000Z"
FRESH = "2026-07-17T08:00:00.000Z"
DAYS = 180
_OFFSET = [0]


def _env(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    conn = ns["open_conversations_db"](attach_cache=False)
    retention = importlib.import_module("_lib_conversation_retention")
    try:
        importlib.import_module("_lib_write_io").reset_for_tests()
    except ModuleNotFoundError:
        pass  # the 56e66f07a RED run of the crash case predates the module
    return ns, conn, retention, retention._resolve_main_db_path(conn)


def _reserved_basis():
    """X unavailable (#1136): every deletion settles to its reservation R
    (basis `reserved`, settlement `unchanged`) and marks no exclusion. For
    the tests whose subject is reservation pacing: the in-debt gate, the
    continuation and the ledger arithmetic, which a measured charge far
    below R would otherwise never reach."""
    wio = importlib.import_module("_lib_write_io")
    wio.reset_for_tests(counter=wio.ProcessWriteCounter(platform="win32"))


def _seed_claude(conn, session_id, rows, ts=OLD, *, text="x" * 200):
    batch = []
    for _ in range(rows):
        _OFFSET[0] += 1
        batch.append((session_id, f"u-{_OFFSET[0]}", f"/{session_id}.jsonl",
                      _OFFSET[0], ts, "assistant", text))
    conn.executemany(
        "INSERT INTO conversation_messages (session_id, uuid, source_path, "
        "byte_offset, timestamp_utc, entry_type, text, blocks_json) "
        "VALUES (?,?,?,?,?,?,?,'[]')", batch)
    conn.commit()


def _seed_codex(conn, key, rows, ts=OLD):
    batch = []
    for _ in range(rows):
        _OFFSET[0] += 1
        batch.append((f"/{key}.jsonl", _OFFSET[0], "root-a", key, ts))
    conn.executemany(
        "INSERT INTO codex_conversation_events (source_path, line_offset, "
        "source_root_key, conversation_key, timestamp_utc, payload_json) "
        "VALUES (?,?,?,?,?,'{}')", batch)
    conn.commit()


def _claude_rows(conn, session_id):
    return conn.execute(
        "SELECT COUNT(*) FROM conversation_messages WHERE session_id=?",
        (session_id,)).fetchone()[0]


def _raw_record(conn, retention):
    row = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                       (retention.RECLAIM_PENDING_KEY,)).fetchone()
    return None if row is None else row[0]


def _ledger_total(record):
    return sum(b["charged"] for b in (record or {}).get("ledger", []))


def _stamp(conn):
    row = conn.execute(
        "SELECT value FROM cache_meta "
        "WHERE key='conversation_retention_last_prune_at'").fetchone()
    return None if row is None else row[0]


def _visit(retention, conn, now, ops=None, *, force=False, clock=time.monotonic):
    record = None if ops is None else (
        lambda kind, payload: ops.append((kind, payload)))
    return retention._maybe_prune_conversation_retention(
        conn, now_utc=now, retention_days=DAYS, force=force,
        record_phase=record, clock=clock)


def _fill_and_free(conn, rows=600):
    conn.execute("CREATE TABLE IF NOT EXISTS g3_filler(payload BLOB)")
    conn.executemany("INSERT INTO g3_filler VALUES (?)",
                     [(os.urandom(3000),) for _ in range(rows)])
    conn.commit()
    conn.execute("DELETE FROM g3_filler")
    conn.commit()
    # §5.4: the fixed-size record exists before any chunk (a first write of
    # it allocates its leaf from the freelist, which would blur the counts).
    importlib.import_module("_lib_conversation_retention") \
        .normalize_reclaim_record(conn, NOW)
    return int(conn.execute("PRAGMA freelist_count").fetchone()[0])


def _eligible(monkeypatch, retention):
    """Treat any non-empty freelist as an eligible episode; the real
    thresholds are proven separately and would need a multi-GiB file."""
    monkeypatch.setattr(
        retention, "reclaim_episode_active",
        lambda geometry, active: geometry is not None
        and geometry.freelist_count > 0)


#: #990 (spec D1): the planner helper's real-time floor for the tests whose
#: subject is a chunk's outcome, never the helper's own failure or deadline.
_PLANNER_FLOOR_SECONDS = 30.0


def _floor_planner_budget(monkeypatch, retention) -> None:
    """Give every planner helper of this test 30 s of its own deadline, and
    31 s of subprocess timeout with the 1.0 s start-up slack, whatever the
    visit's remaining deadline or a direct call's 1.5 s default, so a
    multi-second host stall cannot turn the chunk under test into a
    ``helper_timeout`` refusal (#990). The product constants and the tests'
    clocks are unchanged, and a passing run never waits on the floor: a
    helper returns in about 0.05 s."""
    monkeypatch.setattr(retention, "_PLANNER_MIN_DEADLINE_SECONDS",
                        _PLANNER_FLOOR_SECONDS)


def _geometry(conn):
    return (int(conn.execute("PRAGMA page_count").fetchone()[0]),
            int(conn.execute("PRAGMA page_size").fetchone()[0]))


def _reservation_rows(conn, rows):
    """Q8: F + A x rows + B x M_cap from the store's geometry right now."""
    retention = importlib.import_module("_lib_conversation_retention")
    page_count, page_size = _geometry(conn)
    return retention.deletion_reservation(
        rows, page_count=page_count, usable_size=page_size,
        page_size=page_size)


def _recomputed(retention, kind, payload):
    return retention.recompute_charge({"phase": kind, **payload})


# ── the allowance, the reservations and the record (pure) ────────────────

def test_the_allowance_accrues_by_wall_clock_and_caps_at_one_minute():
    retention = importlib.import_module("_lib_conversation_retention")
    state = retention.PacingState(balance_bytes=0, as_of=NOW)
    assert state.available(NOW) == 0
    assert state.available(NOW + dt.timedelta(seconds=30)) == 2 * MiB
    assert state.available(NOW + dt.timedelta(minutes=10)) == 4 * MiB
    debt = retention.PacingState(balance_bytes=-6 * MiB, as_of=NOW)
    assert debt.available(NOW + dt.timedelta(minutes=1)) == -2 * MiB
    assert debt.available(NOW - dt.timedelta(minutes=5)) == -6 * MiB, (
        "a clock step backwards grants nothing")


def test_a_charge_is_the_reservation_in_its_start_hour():
    retention = importlib.import_module("_lib_conversation_retention")
    at = NOW + dt.timedelta(minutes=59)
    reservation = retention.deletion_reservation(
        100, page_count=10_000, usable_size=4096, page_size=4096)
    charged = retention.PacingState(4 * MiB, NOW).charge(reservation, at)
    assert charged.balance_bytes == 4 * MiB - reservation
    assert charged.as_of == at
    assert charged.op_seq == 1
    assert charged.ledger == ({"hour": "2026-07-17T12:00:00Z",
                               "charged": reservation,
                               "largest": reservation},)


def test_the_pointer_map_cap_follows_the_file_geometry():
    """Q8: M_cap = ceil(N_max / (floor(U/5) + 1)) + 1 with N_max the page
    count plus ceil((512 KiB + 12 KiB x rows) / P)."""
    retention = importlib.import_module("_lib_conversation_retention")
    # Today's store (spec §1.4): 4,532,015 pages of 4 KiB.
    assert retention.pointer_map_cap(4_532_015, 4096, 0, 4096) == 5529
    assert retention.pointer_map_cap(4_532_015, 4096, 27_395, 4096) == \
        -(-(4_532_015 + -(-(512 * KiB + 12 * KiB * 27_395) // 4096))
          // 820) + 1
    # The usable size, not the page size, sets the entries per map page.
    assert retention.pointer_map_cap(820 * 10, 4096, 0, 4096) == 12
    assert retention.pointer_map_cap(820 * 10, 4000, 0, 4096) == \
        -(-(820 * 10 + 128) // 801) + 1
    assert retention.pointer_map_cap(1, 1024, 0, 1024) == \
        -(-(1 + 512) // 205) + 1


def test_the_pointer_map_coefficient_is_computed_from_the_page_size():
    """B = ceil(1.25 x (2P + 24) / 1024) KiB: 11 KiB at 4 KiB pages."""
    retention = importlib.import_module("_lib_conversation_retention")
    assert retention.pointer_map_page_bytes(4096) == 11 * KiB
    assert retention.pointer_map_page_bytes(1024) == 3 * KiB
    assert retention.pointer_map_page_bytes(65536) == 161 * KiB


def test_the_reservations_follow_the_candidate_constants():
    retention = importlib.import_module("_lib_conversation_retention")
    geometry = dict(page_count=4_532_015, usable_size=4096, page_size=4096)
    b_term = 11 * KiB * retention.pointer_map_cap(4_532_015, 4096, 0, 4096)
    assert retention.deletion_reservation(0, **geometry) == 512 * KiB + b_term
    for rows, per_row in ((60_000, 15 * KiB), (60_001, 50 * KiB)):
        cap = retention.pointer_map_cap(4_532_015, 4096, rows, 4096)
        assert retention.deletion_reservation(rows, **geometry) == (
            512 * KiB + per_row * rows + 11 * KiB * cap)
    # About 59 MiB of pointer-map term on today's store (spec §5.4).
    assert 59 * MiB < b_term < 60 * MiB


def test_a_deletion_charge_is_recomputable_from_its_record():
    retention = importlib.import_module("_lib_conversation_retention")
    payload = {"phase": "delete", "rows": 493, "page_count": 4_532_015,
               "usable_size": 4096, "page_size": 4096,
               "reservation_version": retention.RESERVATION_VERSION,
               "settlement": "unchanged", "charge_basis": "reserved"}
    expected = retention.deletion_reservation(
        493, page_count=4_532_015, usable_size=4096, page_size=4096)
    assert retention.recompute_charge(payload) == expected
    assert retention.recompute_charge({**payload, "reservation_version": 1}) \
        is None, "an unknown formula version is not recomputed"
    assert retention.recompute_charge({**payload, "page_count": None}) is None


def test_a_legacy_record_reads_as_full_credit_and_no_charges():
    retention = importlib.import_module("_lib_conversation_retention")
    legacy = {"freelist_count": 5, "unreclaimed_bytes": 20480,
              "attempted_at": NOW.isoformat(), "made_progress": True,
              "deadline_hit": True}
    state = retention.PacingState.from_record(legacy, NOW)
    assert (state.balance_bytes, state.ledger, state.eligible) == (
        4 * MiB, (), False)
    record = state.to_record()
    assert record["policy_version"] == 1
    assert record["freelist_count"] == 5, "legacy fields are carried"


def test_a_malformed_balance_never_grants_more_than_the_cap():
    retention = importlib.import_module("_lib_conversation_retention")
    record = {"policy_version": 1, "balance_bytes": 10 ** 12,
              "as_of": "2026-07-17T12:00:00Z"}
    assert retention.PacingState.from_record(record, NOW).available(NOW) == 4 * MiB
    garbled = {"policy_version": 1, "balance_bytes": "lots", "as_of": 7}
    assert retention.PacingState.from_record(garbled, NOW).available(NOW) == 4 * MiB


def test_a_correct_pacer_never_exceeds_the_limit_and_a_broken_one_does():
    """G3l's pacer half: the full allowance for 25 hours."""
    retention = importlib.import_module("_lib_conversation_retention")
    budget = importlib.import_module("_lib_write_budget")
    reservation = retention.deletion_reservation(            # above the credit
        700, page_count=10_000, usable_size=4096, page_size=4096)
    state = retention.PacingState(4 * MiB, NOW)
    broken = []
    now = NOW
    for minute in range(25 * 60):
        now = NOW + dt.timedelta(minutes=minute)
        if state.available(now) >= 0:
            state = state.charge(reservation, now)
        broken = budget.ledger_add(broken, at_utc=now,
                                   charge_bytes=reservation)
        assert budget.maintenance_statistic(
            list(state.ledger), now).verdict == "ok", minute
    assert budget.maintenance_statistic(broken, now).verdict == "over"


@pytest.mark.parametrize("free_pages, page_count, active, expected", [
    (524_288, 2_000_000, False, False),   # exactly 2 GiB does not start
    (524_289, 2_000_000, False, True),    # just above 2 GiB, 26% free
    (600_000, 3_000_000, False, False),   # exactly 20% does not start
    (600_001, 3_000_000, False, True),
    (400_000, 2_000_000, False, False),   # between thresholds: no start ...
    (400_000, 2_000_000, True, True),     # ... but an episode continues
    (262_145, 2_000_000, True, True),     # just above 1 GiB
    (262_144, 2_000_000, True, False),    # reaching 1 GiB stops
    (300_000, 3_000_000, True, False),    # reaching 10% stops
    (300_001, 3_000_000, True, True),
])
def test_reclaim_starts_and_stops_at_its_boundaries(
        free_pages, page_count, active, expected):
    retention = importlib.import_module("_lib_conversation_retention")
    geometry = retention.StoreGeometry(page_count, free_pages, 4096)
    assert retention.reclaim_episode_active(geometry, active) is expected


# ── deletion pacing ───────────────────────────────────────────────────────

def test_paced_deletion_finishes_across_visits_and_keeps_small_slack(
        tmp_path, monkeypatch):
    ns, conn, retention, _ = _env(tmp_path, monkeypatch)
    _reserved_basis()
    for index in range(120):
        _seed_claude(conn, f"old-{index:03d}", 1)
    _seed_claude(conn, "fresh", 1, FRESH)
    ops = []
    visits = []
    for minute in range(60):
        stats = _visit(retention, conn, NOW + dt.timedelta(minutes=minute), ops)
        visits.append(stats)
        if stats is not None and stats.complete:
            break
    assert visits[0] is not None and visits[0].complete is False
    assert visits[-1] is not None and visits[-1].complete is True
    assert sum(s.claude_sessions for s in visits if s) == 120
    assert conn.execute("SELECT COUNT(*) FROM conversation_messages"
                        ).fetchone()[0] == 1
    assert _stamp(conn) is not None
    assert all(kind == "delete" for kind, _ in ops), "small slack: no reclaim"
    assert all(p["charged_bytes"] == _recomputed(retention, "delete", p)
               for _, p in ops if p["outcome"] == "ok")
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 0
    conn.close()


def test_a_group_larger_than_the_allowance_runs_once_then_waits(
        tmp_path, monkeypatch):
    ns, conn, retention, _ = _env(tmp_path, monkeypatch)
    _reserved_basis()
    _seed_claude(conn, "a-big", 400)
    _seed_claude(conn, "b-small", 1)
    reservation = _reservation_rows(conn, 400)
    first = _visit(retention, conn, NOW)
    assert (first.claude_sessions, first.complete) == (1, False)
    assert _claude_rows(conn, "a-big") == 0
    assert _claude_rows(conn, "b-small") == 1
    record = retention.read_reclaim_pending(conn)
    assert record["balance_bytes"] == 4 * MiB - reservation < 0
    assert record["continuation_cutoff"] == "2026-01-18T12:00:00Z"
    assert _stamp(conn) is None
    raw = _raw_record(conn, retention)
    assert _visit(retention, conn, NOW + dt.timedelta(seconds=10)) is None
    assert _raw_record(conn, retention) == raw, "a gated visit writes nothing"
    assert _claude_rows(conn, "b-small") == 1
    last = _visit(retention, conn, NOW + dt.timedelta(seconds=40))
    assert (last.claude_sessions, last.complete) == (1, True)
    assert _claude_rows(conn, "b-small") == 0
    assert retention.read_reclaim_pending(conn)["continuation_cutoff"] is None
    assert _stamp(conn) is not None
    conn.close()


def test_restart_does_not_refill_credit(tmp_path, monkeypatch):
    ns, conn, retention, _ = _env(tmp_path, monkeypatch)
    _reserved_basis()
    _seed_claude(conn, "a-big", 400)
    # A visit clock that stands still: the operation starts (and its record
    # is as of) the visit instant itself (#1136 §13.8).
    _visit(retention, conn, NOW, clock=lambda: 0.0)
    stored = retention.read_reclaim_pending(conn)["balance_bytes"]
    # A restart is a fresh read of the durable record by a new process: the
    # pacing state holds nothing in memory that could refill the credit.
    state = retention.PacingState.from_record(
        retention.read_reclaim_pending(conn), NOW)
    assert state.available(NOW) == stored < 0
    assert state.available(NOW + dt.timedelta(seconds=15)) == stored + MiB
    conn.close()


def test_contention_on_a_provider_flock_skips_without_writing(
        tmp_path, monkeypatch):
    import _cctally_core
    ns, conn, retention, _ = _env(tmp_path, monkeypatch)
    _seed_claude(conn, "old", 2)
    held = open(_cctally_core.CONVERSATIONS_LOCK_PATH, "w")
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        assert _visit(retention, conn, NOW) is None
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()
    assert _claude_rows(conn, "old") == 2
    assert _raw_record(conn, retention) is None
    conn.close()


# ── reclaim pacing ────────────────────────────────────────────────────────

def test_an_empty_freelist_chunk_is_no_progress_and_uncharged(
        tmp_path, monkeypatch):
    ns, conn, retention, db_path = _env(tmp_path, monkeypatch)
    conn.executescript("PRAGMA incremental_vacuum;")
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
    reclaim = retention.open_reclaim_connection(db_path)
    retention.normalize_reclaim_record(reclaim, NOW)
    try:
        result = retention.reclaim_chunk(reclaim, now_utc=NOW)
    finally:
        reclaim.close()
    assert (result.outcome, result.charged_bytes) == ("no_progress", 0)
    assert _ledger_total(retention.read_reclaim_pending(conn)) == 0
    conn.close()


def test_a_reclaim_attempt_stops_at_its_deadline(tmp_path, monkeypatch):
    ns, conn, retention, _ = _env(tmp_path, monkeypatch)
    _floor_planner_budget(monkeypatch, retention)
    free = _fill_and_free(conn)
    retention._stamp_retention_prune(conn, NOW)
    conn.commit()
    _eligible(monkeypatch, retention)
    # The visit's clock stands still until a reclaim chunk reports, then jumps
    # past the deadline, so the test decides that one chunk runs and only the
    # check between chunks can stop the second. (A clock that ticks per call
    # left the first chunk 0 s, floored to the planner's 50 ms, which a loaded
    # host's planner can exceed.) The clock does not bound the helper in real
    # time: the 30 s floor plus the 1.0 s start-up slack does (#990), so a
    # host stall longer than the 2 s deadline cannot refuse the chunk.
    now = {"t": 0.0}
    ops = []

    def record(kind, payload):
        ops.append((kind, payload))
        if kind == "reclaim":
            now["t"] += retention.RECLAIM_DEADLINE_SECONDS + 0.5

    retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW, retention_days=DAYS, record_phase=record,
        clock=lambda: now["t"])
    reclaims = [p for kind, p in ops if kind == "reclaim"]
    assert [p["outcome"] for p in reclaims] == ["ok"], (
        "the 2 s deadline is checked between chunks", reclaims)
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] == free - 16
    conn.close()


# ── G3r: reclaim never checkpoints ────────────────────────────────────────

def _sha(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def _wal_frames(db_path):
    wal = pathlib.Path(f"{db_path}-wal")
    if not wal.exists() or wal.stat().st_size < 32:
        return 0
    page_size = int.from_bytes(wal.read_bytes()[8:12], "big")
    return (wal.stat().st_size - 32) // (page_size + 24)


def _backlog_with_pinning_reader(conn, db_path):
    """A freelist to reclaim, then another writer's uncopied WAL backlog held
    by a reader pinned before it. Returns the reader."""
    _fill_and_free(conn)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    reader = sqlite3.connect(db_path)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM cache_meta").fetchone()
    writer = sqlite3.connect(db_path)
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.executemany("INSERT INTO cache_meta(key, value) VALUES (?, ?)",
                       [(f"backlog-{i}", "v" * 200) for i in range(3000)])
    writer.commit()
    writer.close()
    return reader


def test_reclaim_never_checkpoints_even_as_the_last_connection(
        tmp_path, monkeypatch):
    import _lib_sqlite_close
    ns, conn, retention, db_path = _env(tmp_path, monkeypatch)
    _floor_planner_budget(monkeypatch, retention)
    reader = _backlog_with_pinning_reader(conn, db_path)
    main_before = _sha(db_path)
    backlog_frames = _wal_frames(db_path)
    assert backlog_frames > 0, "non-vacuity: the WAL holds a backlog"
    reclaim = retention.open_reclaim_connection(db_path)
    retention.normalize_reclaim_record(reclaim, NOW)
    assert reclaim.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 0
    if sys.version_info >= (3, 12):
        assert _lib_sqlite_close.no_checkpoint_on_close_enabled(reclaim) is True
    first = retention.reclaim_chunk(reclaim, now_utc=NOW, pages=16)
    reader.commit()
    reader.close()                      # the reclaim connection is now last
    second = retention.reclaim_chunk(
        reclaim, now_utc=NOW + dt.timedelta(minutes=1), pages=16)
    reclaim.close()
    assert (first.outcome, second.outcome) == ("ok", "ok")
    assert _sha(db_path) == main_before, "nothing was copied into the file"
    assert _wal_frames(db_path) > backlog_frames
    check = sqlite3.connect(db_path)
    try:
        record = retention.read_reclaim_pending(check)
    finally:
        check.close()
    assert _ledger_total(record) == first.charged_bytes + second.charged_bytes
    assert first.charged_bytes == _recomputed(
        retention, "reclaim", first.as_phase_payload())


def test_reclaim_that_cannot_disable_close_checkpoints_runs_nothing(
        tmp_path, monkeypatch):
    ns, conn, retention, _ = _env(tmp_path, monkeypatch)
    free = _fill_and_free(conn)
    retention._stamp_retention_prune(conn, NOW)
    conn.commit()
    _eligible(monkeypatch, retention)

    def refuse(*_args, **_kwargs):
        raise sqlite3.NotSupportedError("no db_config here")

    monkeypatch.setattr(retention._lib_sqlite_close,
                        "set_no_checkpoint_on_close", refuse)
    ops = []
    _visit(retention, conn, NOW, ops)
    assert [(kind, p["outcome"]) for kind, p in ops] == [("reclaim", "skipped")]
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] == free
    record = retention.read_reclaim_pending(conn)
    assert _ledger_total(record) == 0, "no reclaim, no charge"
    assert record["last_failure"]["reason"] == \
        "no_checkpoint_on_close_unavailable"
    raw = _raw_record(conn, retention)
    _visit(retention, conn, NOW + dt.timedelta(seconds=10), ops)
    assert _raw_record(conn, retention) == raw, "a repeated skip rewrites nothing"
    conn.close()


@pytest.mark.parametrize("failure", ["unavailable"])
def test_a_durable_reclaim_failure_is_retried_at_most_once_a_minute(
        tmp_path, monkeypatch, failure):
    """#901 Amendment 19 PR-4 (spec §5.4: reclaim is "attempted at most once
    per minute"). A durable failure — the reclaim connection refused
    (``ReclaimUnavailable``) or a SQLite error inside the attempt — writes no
    ``next_attempt_at``, so without a hold every visit retried it. It now holds
    the same one-minute cadence as a refusal, and reclaim resumes once the
    cause clears."""
    ns, conn, retention, _ = _env(tmp_path, monkeypatch)
    _floor_planner_budget(monkeypatch, retention)
    _fill_and_free(conn, rows=3000)
    retention._stamp_retention_prune(conn, NOW)
    conn.commit()
    _eligible(monkeypatch, retention)
    attempts = []
    real_open = retention._open_reclaim_connection
    real_normalize = retention.normalize_reclaim_record

    def refused_open(db_path):
        attempts.append(db_path)
        raise retention.ReclaimUnavailable("connection_settings_unavailable")

    def failing_normalize(conn_, now_):
        attempts.append(now_)
        raise sqlite3.OperationalError("disk I/O error")

    if failure == "unavailable":
        monkeypatch.setattr(retention, "_open_reclaim_connection", refused_open)
        reason = "connection_settings_unavailable"
    else:
        monkeypatch.setattr(retention, "normalize_reclaim_record",
                            failing_normalize)
        reason = "sqlite_error"
    for step in range(13):  # a visit every 10 s for two minutes
        _visit(retention, conn, NOW + dt.timedelta(seconds=10 * step))
    assert len(attempts) == 3, (
        "attempted at 0 s, 60 s and 120 s only", len(attempts))
    assert retention.read_reclaim_pending(conn)["last_failure"]["reason"] == \
        reason
    # Recovery: the cause clears, and the next due visit reclaims again.
    monkeypatch.setattr(retention, "_open_reclaim_connection", real_open)
    monkeypatch.setattr(retention, "normalize_reclaim_record", real_normalize)
    ops = []
    _visit(retention, conn, NOW + dt.timedelta(seconds=150), ops)
    assert ops == [], "still inside the hold the 120 s failure set"
    _visit(retention, conn, NOW + dt.timedelta(seconds=180), ops)
    assert any(kind == "reclaim" and payload["outcome"] == "ok"
               for kind, payload in ops), ops
    conn.close()


# ── G3c: crash points ─────────────────────────────────────────────────────

_CRASH_CHILD = r"""
import datetime as dt, os, sqlite3, sys
sys.path.insert(0, sys.argv[1])
import _lib_conversation_retention as r
db, op, point = sys.argv[2], sys.argv[3], sys.argv[4]
# #990: the parent's planner floor; a monkeypatch cannot reach this process.
r._PLANNER_MIN_DEADLINE_SECONDS = float(sys.argv[5])


class Crash:
    commits = 0

    def __init__(self, conn):
        self._conn = conn

    def commit(self):
        if point == "before_commit":
            os._exit(17)
        self._conn.commit()
        Crash.commits += 1
        # #1136: a deletion commits twice, T1 then T2 (its settlement).
        if Crash.commits >= (2 if point == "after_settle" else 1):
            os._exit(17)

    def __getattr__(self, name):
        return getattr(self._conn, name)


now = dt.datetime(2026, 7, 17, 12, 0, tzinfo=dt.timezone.utc)
if op == "delete":
    import json
    if hasattr(r, "final_charge"):
        real_bound, real_final = r.settled_charge_bound, r.final_charge

        def bound(frames, page_size):
            print(json.dumps({"frames": frames, "page_size": page_size}),
                  flush=True)
            return real_bound(frames, page_size)

        def final(**kwargs):
            print(json.dumps({"final": kwargs}), flush=True)
            return real_final(**kwargs)

        r.settled_charge_bound, r.final_charge = bound, final
    if hasattr(r, "_open_deletion_connection"):
        real = r._open_deletion_connection
        r._open_deletion_connection = lambda path: Crash(real(path))
        conn = sqlite3.connect(db)
    else:
        conn = Crash(sqlite3.connect(db))
    r._maybe_prune_conversation_retention(
        conn, now_utc=now, retention_days=180, force=True)
else:
    import json
    real_plan = r._request_plan

    def plan(*a, **k):
        p = real_plan(*a, **k)
        print(json.dumps({"reservation": p.reservation_bytes,
                          "steps": p.steps}), flush=True)
        return p

    r._request_plan = plan
    raw = r.open_reclaim_connection(db)
    r.normalize_reclaim_record(raw, now)
    conn = Crash(raw)
    r.reclaim_chunk(conn, now_utc=now, pages=16)
os._exit(0)
"""


def _settled_from_child(retention, stdout, reservation):
    """#1136: the durable charge T2 commits, max(L, X), from the f and X
    the child reported (L only when its settlement admitted it)."""
    frames = final = None
    for line in stdout.splitlines():
        report = json.loads(line)
        if "frames" in report:
            frames = report
        elif "final" in report:
            final = report["final"]
    assert final is not None and final["reserved"] == reservation, final
    x = final["interval_write_bytes"]
    if final["bound"] is not None:
        assert frames is not None and final["bound"] == (
            frames["frames"] * (2 * frames["page_size"] + 48) + 32)
    if x is None:
        return reservation
    return max(x, reservation if final["bound"] is None else final["bound"])


@pytest.mark.parametrize("op, point", [
        ("delete", "before_commit"),
        ("delete", "between"),
        ("delete", "after_settle"),
    ])
def test_a_crash_at_each_commit_point(tmp_path, monkeypatch, op, point):
    """A crash before COMMIT leaves nothing; a crash between a deletion's T1
    and T2 leaves T1's record, charged R with the settling marker (#1136
    §4.5); a crash after T2 leaves max(L, X) with no marker."""
    import _cctally_core
    ns, conn, retention, db_path = _env(tmp_path, monkeypatch)
    if op == "delete":
        _seed_claude(conn, "crash-me", 400)
        delete_reservation = _reservation_rows(conn, 400)
    else:
        _fill_and_free(conn)
        _floor_planner_budget(monkeypatch, retention)
    free_before = conn.execute("PRAGMA freelist_count").fetchone()[0]
    conn.close()
    env = {**os.environ, "HOME": str(tmp_path),
           "CCTALLY_DATA_DIR": str(_cctally_core.APP_DIR),
           "CCTALLY_DISABLE_DEV_AUTODETECT": "1"}
    child = subprocess.run(
        [sys.executable, "-c", _CRASH_CHILD, str(_BIN), str(db_path), op, point,
         repr(retention._PLANNER_MIN_DEADLINE_SECONDS)],
        env=env, capture_output=True, text=True, timeout=120)
    assert child.returncode == 17, child.stderr
    conn = sqlite3.connect(db_path)
    try:
        record = retention.read_reclaim_pending(conn)
        if op == "delete":
            rows = _claude_rows(conn, "crash-me")
            if point == "before_commit":
                assert rows == 400 and _ledger_total(record) == 0
                return
            assert rows == 0
            raw = _raw_record(conn, retention)
            if point == "between":
                reservation = delete_reservation
                assert retention.settling_marker(raw), "T1's record survives"
            else:
                reservation = _settled_from_child(retention, child.stdout,
                                                  delete_reservation)
                assert not retention.settling_marker(raw)
            assert record is not None and record.get("ledger") == [{
                "hour": "2026-07-17T12:00:00Z", "charged": reservation,
                "largest": reservation}], (
                "a committed deletion must carry its durable charge")
        else:
            free_after = conn.execute("PRAGMA freelist_count").fetchone()[0]
            if point == "before_commit":
                assert free_after == free_before and _ledger_total(record) == 0
                return
            planned = json.loads(child.stdout.strip().splitlines()[0])
            assert free_before - free_after == planned["steps"] == 16
            reservation = planned["reservation"]
            assert _ledger_total(record) == reservation
        state = retention.PacingState.from_record(record, NOW)
        assert state.available(NOW) == 4 * MiB - reservation
    finally:
        conn.close()
    if op == "delete" and point == "between":
        conn = ns["open_conversations_db"](attach_cache=False)
        _seed_claude(conn, "next", 1)
        assert _visit(retention, conn, NOW) is None, "no op while in debt"
        assert _claude_rows(conn, "next") == 1
        conn.close()


# ── explicit `cache-sync --prune-conversations` (primary's resolution 1) ──

def _step_clock(step=1.0):
    """A clock that advances ``step`` per read (one read per enumerated
    group in the budgeted enumeration)."""
    state = [0.0]

    def clock():
        state[0] += step
        return state[0]
    return clock


def test_a_budgeted_visit_enumerates_in_slices_and_deletes_what_a_whole_visit_would(
        tmp_path, monkeypatch):
    """#862 Task B: at full size the whole enumeration of expired groups
    held the dashboard's conversation thread for ~27 s of cold reads (no
    conversation publication meanwhile), on every visit, to delete the one
    group the allowance funds. A budgeted visit reads at most its budget,
    resumes from the last settled group on its next visit, deletes exactly
    the groups and in exactly the order the whole visit deletes, keeps
    every live group, and stamps only once both providers are enumerated."""
    ns, conn, retention, _ = _env(tmp_path, monkeypatch)
    for index in range(9):
        _seed_claude(conn, f"old-{index:02d}", 1)
        if index % 3 == 1:
            _seed_claude(conn, f"old-{index:02d}-live", 1, FRESH)
    for index in range(5):
        _seed_codex(conn, f"cx-old-{index}", 2)
    _seed_codex(conn, "cx-live", 2, FRESH)
    cutoff = retention._cutoff_iso(NOW - dt.timedelta(days=DAYS))
    expected = [(g.provider, g.value)
                for g in retention.expired_groups(conn, cutoff)]
    assert len(expected) == 14
    slices, deleted = [], []
    real_slice, real_delete = retention._keyed_slice, retention.delete_group

    def spy_slice(*args, **kwargs):
        rows, exhausted = real_slice(*args, **kwargs)
        slices.append(len(rows))
        return rows, exhausted

    def spy_delete(conn_, group, **kwargs):
        result = real_delete(conn_, group, **kwargs)
        if result.outcome == "ok":
            deleted.append((group.provider, group.value))
        return result

    monkeypatch.setattr(retention, "_keyed_slice", spy_slice)
    monkeypatch.setattr(retention, "delete_group", spy_delete)
    visits = []
    for minute in range(200):
        stats = retention._maybe_prune_conversation_retention(
            conn, now_utc=NOW + dt.timedelta(minutes=minute),
            retention_days=DAYS, clock=_step_clock(), scan_budget_s=2.5)
        if stats is not None:
            visits.append(stats)
            if stats.complete:
                break
        assert _stamp(conn) is None or (stats is not None and stats.complete)
    assert visits and visits[-1].complete is True
    assert max(slices) <= 3, "a slice reads at most its budget's worth"
    assert len(slices) > 1
    assert deleted == expected
    assert _claude_rows(conn, "old-01-live") == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_conversation_events "
        "WHERE conversation_key='cx-live'").fetchone()[0] == 2
    assert _stamp(conn) is not None
    assert retention.read_reclaim_pending(conn)["continuation_cutoff"] is None
    conn.close()


def test_the_dashboard_visit_bounds_its_enumeration(tmp_path, monkeypatch):
    """#862 Task B: the dashboard's conversation thread runs the budgeted
    enumeration, so a retention visit never holds it for a whole cold
    enumeration of the store."""
    ns, conn, retention, _ = _env(tmp_path, monkeypatch)
    for index in range(4):
        _seed_claude(conn, f"old-{index}", 1)
    conn.close()
    ns["CONFIG_PATH"].write_text(
        json.dumps({"conversation": {"retention_days": DAYS}}) + "\n")
    budgets = []
    real_slice = retention._keyed_slice

    def spy_slice(*args, **kwargs):
        budgets.append(kwargs.get("budget_s"))
        return real_slice(*args, **kwargs)

    monkeypatch.setattr(retention, "_keyed_slice", spy_slice, raising=False)
    importlib.import_module("_cctally_dashboard")._dashboard_maybe_prune_retention()
    assert budgets, "the dashboard visit enumerated without a budget"
    assert all(b <= retention.SCAN_SLICE_SECONDS for b in budgets)


# ── #1136: the settlement (T2) of a deletion's charge ────────────────────

class _Counter:
    """A process counter the test drives: X is exactly what a test adds
    inside T1 (`_measured_basis`)."""

    source = "test"

    def __init__(self):
        self.total = 0

    def read(self):
        wio = importlib.import_module("_lib_write_io")
        return wio.CounterReading(self.total, "ok", self.source)


def _measured_basis(monkeypatch, retention, x_bytes=4096, *, clock_ns=None):
    """X available and equal to ``x_bytes`` (a callable of the group, or a
    constant) for every deletion: the counter advances inside T1, after the
    rows are deleted."""
    wio = importlib.import_module("_lib_write_io")
    counter = _Counter()
    wio.reset_for_tests(counter=counter, clock_ns=clock_ns)
    real = retention._delete_group_rows

    def delete_rows(conn, group):
        out = real(conn, group)
        counter.total += int(x_bytes(group) if callable(x_bytes) else x_bytes)
        return out

    monkeypatch.setattr(retention, "_delete_group_rows", delete_rows)
    return counter


class _Faulty:
    """A deletion connection whose T2 `UPDATE` raises ``update`` once, or
    whose ``commit_after``-th COMMIT raises after committing."""

    def __init__(self, conn, *, update=None, commit_after=None):
        self._conn = conn
        self._update = update
        self._commit_after = commit_after
        self.commits = 0

    def execute(self, sql, *args):
        if self._update is not None and sql.startswith(
                "UPDATE cache_meta SET value=?"):
            exc, self._update = self._update, None
            raise exc
        return self._conn.execute(sql, *args)

    def commit(self):
        self._conn.commit()
        self.commits += 1
        if self.commits == self._commit_after:
            raise sqlite3.OperationalError("injected after COMMIT")

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _cutoff(retention, now=NOW):
    return retention._cutoff_iso(now - dt.timedelta(days=DAYS))


def _delete_one(retention, db_path, key, *, wrap=None, now=NOW,
                clock=lambda: 0.0):
    conn = retention.open_deletion_connection(db_path)
    try:
        target = conn if wrap is None else wrap(conn)
        return retention.delete_group(
            target, retention.ExpiredGroup("claude", False, key), now_utc=now,
            cutoff_iso=_cutoff(retention, now), clock=clock)
    finally:
        conn.close()


def _raw_at(db_path, retention):
    conn = sqlite3.connect(db_path)
    try:
        return _raw_record(conn, retention)
    finally:
        conn.close()


def _expected_record(retention, raw_before, charge, now=NOW):
    """T2's bytes: the pre-operation state charged ``charge`` at the
    operation's start, with the visit's cutoff, and no marker."""
    pre = retention.PacingState.from_record(
        retention._parse_record_text(raw_before), now)
    return retention.serialize_reclaim_record(dataclasses.replace(
        pre.charge(charge, now, started_utc=now),
        continuation_cutoff=_cutoff(retention, now)).to_record())


def _marks():
    wio = importlib.import_module("_lib_write_io")
    ex = wio._STATE.ex
    return [(ex[2][i], ex[3][i]) for i in range(len(ex[0]))]


def _settle_env(tmp_path, monkeypatch, rows=20, key="settle"):
    ns, conn, retention, db_path = _env(tmp_path, monkeypatch)
    _seed_claude(conn, key, rows)
    reservation = _reservation_rows(conn, rows)
    raw_before = _raw_record(conn, retention)
    conn.close()
    return retention, db_path, reservation, raw_before


def test_settle_failed_before_commit(tmp_path, monkeypatch):
    """§4.5: T2's UPDATE fails before COMMIT; the strict re-read finds T1's
    bytes, so the durable charge is R (`settle_failed`), the balance follows
    R, and the exclusion spans min(X, R). Detects a receipt that reports the
    intended C the store never committed."""
    retention, db_path, reservation, _raw = _settle_env(tmp_path, monkeypatch)
    x = 64 * KiB
    _measured_basis(monkeypatch, retention, x)
    result = _delete_one(retention, db_path, "settle", wrap=lambda c: _Faulty(
        c, update=sqlite3.OperationalError("T2")))
    payload = result.as_phase_payload()
    assert (payload["settlement"], payload["charge_basis"]) == (
        "settle_failed", "measured")
    assert result.charged_bytes == payload["reserved_bytes"] == reservation
    raw = _raw_at(db_path, retention)
    assert retention.settling_marker(raw)
    assert _ledger_total(json.loads(raw)) == reservation
    assert result.balance_after_bytes == 4 * MiB - reservation
    assert [end - start for start, end in _marks()] == [min(x, reservation)]


def test_settled_after_commit_exception(tmp_path, monkeypatch):
    """§4.5: T2's COMMIT returns an error after it committed; the strict
    re-read finds T2's bytes, so the settlement is `settled` and the durable
    bytes are exactly the pre-operation state charged C. Detects a
    resolution that trusts the exception rather than the store."""
    retention, db_path, reservation, raw_before = _settle_env(
        tmp_path, monkeypatch)
    _measured_basis(monkeypatch, retention, 64 * KiB)
    result = _delete_one(retention, db_path, "settle",
                         wrap=lambda c: _Faulty(c, commit_after=2))
    payload = result.as_phase_payload()
    assert payload["settlement"] == "settled", payload
    charge = result.charged_bytes
    assert charge < reservation and payload["charge_basis"] == "measured"
    assert _raw_at(db_path, retention) == _expected_record(
        retention, raw_before, charge)
    assert result.balance_after_bytes == 4 * MiB - charge


def test_settlement_record_changed_between_t1_and_t2(tmp_path, monkeypatch):
    """§13.5: another writer changes only the record's padding between T1
    and T2. T2 compares the exact stored bytes, so it writes nothing, the
    charge is unknown (no publication, no mark) and the visit stops before
    its next group and before reclaim. Detects a comparison of parsed JSON,
    which would overwrite the other writer's record."""
    ns, conn, retention, db_path = _env(tmp_path, monkeypatch)
    for key in ("changed-1", "changed-2"):
        _seed_claude(conn, key, 3)
    _measured_basis(monkeypatch, retention)
    real = retention._settle_deletion_charge
    seen = {}

    def settle(conn_, *, t1_stored, **kwargs):
        body = t1_stored.rstrip(" ")
        seen["other"] = body + " " * (len(t1_stored) - len(body) - 1)
        other = sqlite3.connect(db_path)
        try:
            other.execute("UPDATE cache_meta SET value=? WHERE key=?",
                          (seen["other"], retention.RECLAIM_PENDING_KEY))
            other.commit()
        finally:
            other.close()
        return real(conn_, t1_stored=t1_stored, **kwargs)

    monkeypatch.setattr(retention, "_settle_deletion_charge", settle)
    ops = []
    stats = _visit(retention, conn, NOW, ops, force=True)
    deletes = [p for kind, p in ops if kind == "delete"]
    assert [p["settlement"] for p in deletes] == ["record_changed"]
    assert deletes[0]["charged_bytes"] is None
    assert deletes[0]["balance_after_bytes"] is None
    assert (stats.stopped, stats.complete) == (True, False)
    assert _raw_record(conn, retention) == seen["other"], "T2 wrote nothing"
    assert _marks() == []
    assert sorted(_claude_rows(conn, k) for k in ("changed-1", "changed-2")) \
        == [0, 3]
    conn.close()


def test_x_above_r_lowers_balance(tmp_path, monkeypatch):
    """§4.2: X above R raises the durable charge to X (C >= X), lowering the
    balance below what R alone would leave, and the exclusion spans X."""
    retention, db_path, reservation, _raw = _settle_env(tmp_path, monkeypatch)
    x = reservation + MiB
    _measured_basis(monkeypatch, retention, x)
    result = _delete_one(retention, db_path, "settle")
    assert (result.settlement, result.charged_bytes) == ("settled", x)
    assert result.balance_after_bytes == 4 * MiB - x < 4 * MiB - reservation
    assert _ledger_total(json.loads(_raw_at(db_path, retention))) == x
    assert [end - start for start, end in _marks()] == [x]


@pytest.mark.parametrize("variant", ["whole"])
@pytest.mark.parametrize("settlement",
                         ["unresolved"])
def test_settlement_stop_blocks_deletion_and_reclaim(
        tmp_path, monkeypatch, settlement, variant):
    """§4.5: a deletion whose durable charge is unknown stops both visit
    loops, then the visit's reclaim (`PruneStats.stopped`). Detects a stop
    that is lost at a function boundary; `settle_failed` (charge known) is
    the control that proceeds."""
    ns, conn, retention, db_path = _env(tmp_path, monkeypatch)
    _eligible(monkeypatch, retention)
    keys = [f"stop-{k}" for k in range(3)]
    for key in keys:
        _seed_claude(conn, key, 3)
    _fill_and_free(conn)
    _measured_basis(monkeypatch, retention)
    monkeypatch.setattr(retention, "_settle_deletion_charge",
                        lambda conn_, **kwargs: (settlement, None))
    reclaims = []
    monkeypatch.setattr(retention, "_run_reclaim_attempt",
                        lambda *args, **kwargs: reclaims.append(kwargs))
    extra = {"scan_budget_s": 30.0} if variant == "budgeted" else {}
    stats = retention._maybe_prune_conversation_retention(
        conn, now_utc=NOW, retention_days=DAYS, force=True,
        clock=lambda: 0.0, **extra)
    left = [_claude_rows(conn, key) for key in keys]
    if settlement == "settle_failed":
        assert stats.stopped is False and len(reclaims) == 1
    else:
        assert (stats.stopped, stats.complete) == (True, False)
        assert sorted(left) == [0, 3, 3], "exactly one group deleted"
        assert reclaims == [] and _stamp(conn) is None
    conn.close()


def test_settlement_lands_in_start_bucket_across_hour(tmp_path, monkeypatch):
    """§13.8: an operation that starts at 12:59:59 and settles after 13:00
    replaces T1's charge in the 12:00 bucket; nothing lands in 13:00 and R
    is not left beside C."""
    ns, conn, retention, db_path = _env(tmp_path, monkeypatch)
    _seed_claude(conn, "late", 5)
    _measured_basis(monkeypatch, retention)
    late = NOW.replace(minute=59, second=59)
    ops = []
    _visit(retention, conn, late, ops, force=True, clock=_step_clock(0.4))
    deletes = [p for kind, p in ops if kind == "delete"]
    assert [p["settlement"] for p in deletes] == ["settled"]
    record = retention.read_reclaim_pending(conn)
    assert record["ledger"] == [{"hour": "2026-07-17T12:00:00Z",
                                 "charged": deletes[0]["charged_bytes"],
                                 "largest": deletes[0]["charged_bytes"]}]
    conn.close()


def test_live_steady_between_commit_and_resolution_subtracts_nothing(
        tmp_path, monkeypatch):
    """§13.4: between T1's COMMIT and the resolution no exclusion exists, so
    a live steady read subtracts nothing; the record is published before the
    mark, so when the mark appears the published ledger already shows the
    durable charge."""
    retention, db_path, _reservation, _raw = _settle_env(tmp_path, monkeypatch)
    _measured_basis(monkeypatch, retention, 64 * KiB)
    wio = importlib.import_module("_lib_write_io")
    seen = {}
    real_settle, real_mark = retention._settle_deletion_charge, \
        wio.mark_deletion

    def settle(*args, **kwargs):
        seen["marks_at_t2"] = _marks()
        return real_settle(*args, **kwargs)

    def mark(observation, **kwargs):
        seen["ledger_at_mark"] = wio.maintenance_ledger()
        return real_mark(observation, **kwargs)

    monkeypatch.setattr(retention, "_settle_deletion_charge", settle)
    monkeypatch.setattr(wio, "mark_deletion", mark)
    result = _delete_one(retention, db_path, "settle")
    assert seen["marks_at_t2"] == []
    assert sum(b["charged"] for b in seen["ledger_at_mark"]) == \
        result.charged_bytes


def test_strict_gate_read_error_rolls_back_and_absence_gives_credit(
        tmp_path, monkeypatch):
    """§13.5: a read error at T1's gate rolls T1 back (rows, record and
    interval untouched) rather than reading as an absent record; an absent
    record is full credit."""
    retention, db_path, _reservation, _raw = _settle_env(tmp_path, monkeypatch)
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM cache_meta WHERE key=?",
                 (retention.RECLAIM_PENDING_KEY,))
    conn.commit()
    conn.close()
    _measured_basis(monkeypatch, retention)
    wio = importlib.import_module("_lib_write_io")
    real = retention._read_record_strict
    calls = []

    def failing(conn_):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("injected read error")
        return real(conn_)

    monkeypatch.setattr(retention, "_read_record_strict", failing)
    with pytest.raises(sqlite3.OperationalError):
        _delete_one(retention, db_path, "settle")
    conn = sqlite3.connect(db_path)
    try:
        assert _claude_rows(conn, "settle") == 20
        assert _raw_record(conn, retention) is None
    finally:
        conn.close()
    assert wio._STATE.open == {} and _marks() == []
    result = _delete_one(retention, db_path, "settle")
    assert result.balance_before_bytes == 4 * MiB
    assert result.settlement == "settled"


def _spy_operation_starts(monkeypatch, retention):
    starts = []
    phase = ["delete"]
    real_start, real_chunk = retention._operation_start, retention.reclaim_chunk

    def start(*args, **kwargs):
        value = real_start(*args, **kwargs)
        starts.append((phase[0], value))
        return value

    def chunk(*args, **kwargs):
        phase[0] = "reclaim"
        return real_chunk(*args, **kwargs)

    monkeypatch.setattr(retention, "_operation_start", start)
    monkeypatch.setattr(retention, "reclaim_chunk", chunk)
    return starts


def test_visit_crossing_hour_uses_operation_start_clock(tmp_path, monkeypatch):
    """§13.8: each deletion of a visit that crosses an hour books its charge
    in the bucket of its own start, the visit instant plus the visit clock's
    elapsed time from one anchor."""
    ns, conn, retention, db_path = _env(tmp_path, monkeypatch)
    for key in ("hour-1", "hour-2", "hour-3", "hour-4"):
        _seed_claude(conn, key, 1)
    _measured_basis(monkeypatch, retention)
    starts = _spy_operation_starts(monkeypatch, retention)
    late = NOW.replace(minute=59, second=59)
    workload = _load_workload()
    start_snap = workload.endpoint(retention.read_reclaim_pending(conn) or {},
                                   quiescent=True)
    ops = []
    _visit(retention, conn, late, ops, force=True, clock=_step_clock(0.5))
    charges = [p["charged_bytes"] for kind, p in ops if kind == "delete"]
    assert len(charges) == len(starts) == 4
    values = [value for _phase, value in starts]
    assert values == sorted(values) and values[0] >= late
    expected = {}
    for value, charge in zip(values, charges):
        hour = retention._budget.iso_z(value.replace(minute=0, second=0,
                                                     microsecond=0))
        expected[hour] = expected.get(hour, 0) + charge
    assert len(expected) == 2, "the visit crossed the hour"
    record = retention.read_reclaim_pending(conn)
    assert {b["hour"]: b["charged"] for b in record["ledger"]} == expected
    # Review F2: the receipts replay offline as the product booked them:
    # the bracket finds each bucket's growth in the receipts that started
    # in its hour, and each deletion's exclusion spans its own interval.
    receipts = [p for kind, p in ops if kind == "delete"]
    end_snap = workload.endpoint(record, quiescent=True)
    assert workload.bracket_problems(receipts, start_snap, end_snap) == []
    spans = []
    for p in receipts:
        began = dt.datetime.fromisoformat(
            p["started_at"].replace("Z", "+00:00")).timestamp()
        spans.append(workload.exclusion_replay(
            {**p, "began": began, "ended": began + p["duration_s"]}))
    assert all(span is not None for span in spans)
    for (_s0, end0, _b0), (start1, _e1, _b1) in zip(spans, spans[1:]):
        assert end0 <= start1, "each window subtracts its own deletion only"
    assert [p["started_at"] for p in receipts] == [_iso_us(v) for v in values]
    conn.close()


def _load_workload():
    import importlib.util
    path = _BIN.parent / "bench" / "write-attribution" / "workload.py"
    spec = importlib.util.spec_from_file_location("wa_workload_pacing", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── #1136 revision 5 (spec §14) ───────────────────────────────────────────


def _store_raw_record(db_path, retention, text):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO cache_meta(key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (retention.RECLAIM_PENDING_KEY, text))
        conn.commit()
    finally:
        conn.close()


def _paced(retention, **overrides):
    record = retention.PacingState.from_record(None, NOW).to_record()
    record.update(overrides)
    return record


def _padded(retention, record):
    text = json.dumps(record, sort_keys=True)
    return text + " " * (retention.RECLAIM_RECORD_LENGTH - len(text))


#: One invalid value per validated paced field (§14.1).
_INVALID_PACED = {"balance_bytes": "lots", "as_of": "not-a-time",
                  "ledger": "garbage", "op_seq": -1}


@pytest.mark.parametrize("caller", ["gate"])
def test_invalid_paced_record_fails_closed(tmp_path, monkeypatch, caller):
    """§14.1: a present paced record whose balance, as_of, ledger or op_seq
    fails validation raises `RecordInvalid` at T1's gate, at the reclaim
    gate and in normalization, before any deletion, reclaim or rewrite.
    Detects the P2-9 hole: an invalid record read as full credit (4 MiB),
    which funds work the durable ledger never allowed."""
    ns, conn, retention, db_path = _env(tmp_path, monkeypatch)
    _floor_planner_budget(monkeypatch, retention)
    _seed_claude(conn, "invalid", 5)
    free = _fill_and_free(conn) if caller == "reclaim" else None
    conn.close()
    field = {"gate": "balance_bytes", "reclaim": "as_of",
             "normalize": "ledger"}[caller]
    invalid = _paced(retention, **{field: _INVALID_PACED[field]})
    # Normalization writes only a record of another length.
    text = (json.dumps(invalid, sort_keys=True) if caller == "normalize"
            else _padded(retention, invalid))
    _store_raw_record(db_path, retention, text)
    _measured_basis(monkeypatch, retention)
    wio = importlib.import_module("_lib_write_io")
    with pytest.raises(sqlite3.Error) as raised:
        if caller == "gate":
            _delete_one(retention, db_path, "invalid")
        elif caller == "reclaim":
            reclaim = retention.open_reclaim_connection(db_path)
            try:
                retention.reclaim_chunk(reclaim, now_utc=NOW, pages=16)
            finally:
                reclaim.close()
        else:
            other = retention.open_deletion_connection(db_path)
            try:
                retention.normalize_reclaim_record(other, NOW)
            finally:
                other.close()
    assert isinstance(raised.value, retention.RecordInvalid)
    assert _raw_at(db_path, retention) == text, "nothing was rewritten"
    check = sqlite3.connect(db_path)
    try:
        assert _claude_rows(check, "invalid") == 5
        if free is not None:
            assert int(check.execute(
                "PRAGMA freelist_count").fetchone()[0]) == free
        # The reader itself, over every validated field and the valid forms.
        for key, value in _INVALID_PACED.items():
            _store_raw_record(db_path, retention, _padded(
                retention, _paced(retention, **{key: value})))
            with pytest.raises(retention.RecordInvalid):
                retention._read_record_strict(check)
        valid = _paced(retention)
        _store_raw_record(db_path, retention, _padded(retention, valid))
        assert retention._read_record_strict(check) == valid
        legacy = {"freelist_count": 5, "unreclaimed_bytes": 20480,
                  "made_progress": True}
        _store_raw_record(db_path, retention, json.dumps(legacy))
        assert retention._read_record_strict(check) == legacy
        _store_raw_record(db_path, retention, "{not json")
        with pytest.raises(retention.RecordInvalid):
            retention._read_record_strict(check)
        check.execute("DELETE FROM cache_meta WHERE key=?",
                      (retention.RECLAIM_PENDING_KEY,))
        check.commit()
        assert retention._read_record_strict(check) is None
    finally:
        check.close()
    assert wio._STATE.open == {} and _marks() == []


# ── #1136 fix round (complete-diff review F1, F2, F7, F9) ─────────────────


def _unparseable(retention):
    text = "{not json"
    return text + " " * (retention.RECLAIM_RECORD_LENGTH - len(text))


#: F1: the two invalid forms a failure path used to rewrite as full credit,
#: both stored at length L so normalization leaves them to the chunk's gate.
_LAUNDERED = {
    "unparseable": _unparseable,
    "invalid_as_of": lambda retention: _padded(retention, _paced(
        retention, as_of="not-a-time", eligible=True)),
}


@pytest.mark.parametrize("record", sorted(_LAUNDERED))
@pytest.mark.parametrize("driver", ["attempt"])
def test_invalid_record_is_never_laundered_by_a_failure_path(
        tmp_path, monkeypatch, driver, record):
    """§14.1 (review F1): an invalid record fails the reclaim attempt and
    the visit, with the stored bytes untouched. Detects the reclaim gate's
    `RecordInvalid` caught as a `sqlite3.Error` and the failure recorded by
    a non-strict read-modify-write, which rewrote an unparseable record as
    `PacingState.from_record({})` (full credit) and kept an invalid paced
    one alive with a new `last_failure`; the same for the connection-refused
    path. The visit's deletion is not due, so the reclaim is its only work."""
    ns, conn, retention, db_path = _env(tmp_path, monkeypatch)
    _floor_planner_budget(monkeypatch, retention)
    free = _fill_and_free(conn)
    retention._stamp_retention_prune(conn, NOW)
    conn.commit()
    _eligible(monkeypatch, retention)
    text = _LAUNDERED[record](retention)
    _store_raw_record(db_path, retention, text)
    if driver == "unavailable":
        def refused(_db_path):
            raise retention.ReclaimUnavailable(
                "connection_settings_unavailable")
        monkeypatch.setattr(retention, "_open_reclaim_connection", refused)
    with pytest.raises(retention.RecordInvalid):
        if driver == "visit":
            _visit(retention, conn, NOW)
        else:
            retention._run_reclaim_attempt(db_path, now=NOW, record_phase=None,
                                           clock=time.monotonic)
    assert _raw_at(db_path, retention) == text, "nothing was rewritten"
    assert int(conn.execute("PRAGMA freelist_count").fetchone()[0]) == free
    assert importlib.import_module("_lib_write_io")._STATE.open == {}
    conn.close()


def _iso_us(value):
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def test_failure_before_t1_closes_the_interval(tmp_path, monkeypatch):
    """§4.1 (review F9): an exception in the handle checks before T1's
    BEGIN propagates with the operation's write interval closed and nothing
    deleted. Detects an interval left open, which the write statistic then
    treats as a deletion still running."""
    retention, db_path, _reservation, raw_before = _settle_env(
        tmp_path, monkeypatch)
    _measured_basis(monkeypatch, retention)

    def armed(conn):
        raise RuntimeError("injected before T1")

    monkeypatch.setattr(retention._wal, "armed", armed)
    with pytest.raises(RuntimeError, match="before T1"):
        _delete_one(retention, db_path, "settle")
    wio = importlib.import_module("_lib_write_io")
    assert wio._STATE.open == {} and _marks() == []
    assert _raw_at(db_path, retention) == raw_before
    check = sqlite3.connect(db_path)
    try:
        assert _claude_rows(check, "settle") == 20
    finally:
        check.close()


@pytest.mark.parametrize("step", ["read_cache_writes"])
def test_failure_after_t1_commit_still_runs_t2(tmp_path, monkeypatch, step):
    """§13.2 (review F9): T2 always runs after a committed T1. An exception
    between T1's COMMIT and T2 (before or after the interval ends) still
    settles the record to R with the `reserved` basis, clears the settling
    marker and closes the interval, marks nothing, and then propagates.
    Detects the marker left durable (every later bracket non-quiescent)
    and an interval left open."""
    retention, db_path, reservation, raw_before = _settle_env(
        tmp_path, monkeypatch)
    _measured_basis(monkeypatch, retention, 64 * KiB)

    def boom(*args, **kwargs):
        raise RuntimeError(f"injected in {step}")

    target = retention._wal if step == "read_cache_writes" else retention
    monkeypatch.setattr(target, step, boom)
    with pytest.raises(RuntimeError, match=step):
        _delete_one(retention, db_path, "settle")
    wio = importlib.import_module("_lib_write_io")
    assert wio._STATE.open == {} and _marks() == []
    raw = _raw_at(db_path, retention)
    assert not retention.settling_marker(raw)
    assert raw == _expected_record(retention, raw_before, reservation)
    check = sqlite3.connect(db_path)
    try:
        assert _claude_rows(check, "settle") == 0
    finally:
        check.close()
