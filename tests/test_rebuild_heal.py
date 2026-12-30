"""Task 8 Items 1/3/5 — journal rebuild, classifier-gated auto-heal, determinism.

``rebuild_stats_index`` builds a FRESH stats index from the journal alone; the
HEAL_HOOK auto-heals a corrupt stats.db on the next open. These tests prove:

  * live-vs-rebuild convergence — a mixed workload (obs, a spanning-reset batch,
    a record-credit op incl. a forced re-record + a sub-1pp credit, Codex quota
    obs) driven through the live cycle rebuilds to an identical canonical logical
    dump of every journal-covered table (spec §10 determinism);
  * crash-replay determinism — the §5.2 crash window (evt fsync'd, COMMIT lost)
    resumes and rebuilds to the same state, over duplicate evt lines;
  * suppression replay — a workload where credit suppression fired rebuilds to
    the same post-suppression state;
  * rebuild fires ZERO alerts, and post-rebuild the cursor equals the journal HW;
  * corruption auto-heal — a garbage/truncated stats.db heals transparently with
    the incident dir + forensics left behind; BUSY never triggers heal; concurrent
    healers serialize under the maintenance lock;
  * the ``db rebuild --db stats`` operator command.

Isolation mirrors tests/test_writer_reroute.py: load_script() drops cached
_cctally_* siblings; fresh modules grabbed AFTER; redirect_paths pins the data dir.
"""
from __future__ import annotations
import types

import datetime as dt
import multiprocessing as mp
import os
import pathlib
import sqlite3
import time

import pytest

from conftest import load_script, redirect_paths

from tests._doctor_maintenance_helpers import (
    held_exclusive, keyed_rows, publish_pending_quarantine,
    remove_stats_family, seed_dead_marker, seed_invalid_pending,
    seed_unresumable_pending, write_repair_owner)
from tests._support_http import PRESENCE_BACKSTOP_SECONDS, remaining

_BIN_DIR = str(pathlib.Path(__file__).resolve().parent.parent / "bin")
# NOTE: appends use the DEFAULT real-now segment (no now_utc pin) so obs +
# derived evts share the current monthly segment and the live ingest cursor
# advances monotonically — a fixed-past obs segment would fall BEHIND the
# cursor once it entered the real-now evt segment (a fixture artifact;
# production always appends to the current segment).
_W1 = int(dt.datetime(2026, 1, 8, tzinfo=dt.timezone.utc).timestamp())


@pytest.fixture
def ns(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    return ns


def _jr():
    import _cctally_journal
    return _cctally_journal


def _jlib():
    import _lib_journal
    return _lib_journal


def _claude_obs(J, *, at, pct, resets=_W1, src="record-usage",
                fhp=None, fhr=None, source="statusline"):
    payload = {"weekly_percent": pct, "resets_at": resets, "source": source,
               "captured_at": at}
    if fhp is not None:
        payload["five_hour_percent"] = fhp
    if fhr is not None:
        payload["five_hour_resets_at"] = fhr
    return J.make_obs(at=at, src=src, provider="claude", payload=payload)


# --- canonical logical dump (spec §10: ORDER BY natural key; exclude rowids) ---

_DUMP_TABLES = (
    "weekly_usage_snapshots", "weekly_cost_snapshots", "week_reset_events",
    "five_hour_reset_events", "weekly_credit_floors", "percent_milestones",
    "five_hour_milestones", "budget_milestones", "projected_milestones",
    "project_budget_milestones", "quota_alert_arming",
)
# Integer rowid + rowid-FK columns are excluded: they are not stable across
# replay (logical identity is journal_id + the natural key).
_DROP_COLS = {"id", "usage_snapshot_id", "cost_snapshot_id", "reset_event_id",
              "block_id"}


def _table_rows(conn, table, where=""):
    cols = [d[1] for d in conn.execute(f"PRAGMA table_info({table})")]
    keep = [c for c in cols if c not in _DROP_COLS]
    sql = f"SELECT {', '.join(keep)} FROM {table} {where}"
    rows = [tuple(r) for r in conn.execute(sql)]
    return sorted(rows, key=lambda x: tuple(str(v) for v in x))


def _canonical_dump(conn):
    return {t: _table_rows(conn, t) for t in _DUMP_TABLES}


def _block_map(conn, where=""):
    cols = [d[1] for d in conn.execute("PRAGMA table_info(five_hour_blocks)")]
    keep = [c for c in cols if c not in _DROP_COLS]
    return {
        row[keep.index("five_hour_window_key")]: tuple(row)
        for row in conn.execute(
            f"SELECT {', '.join(keep)} FROM five_hour_blocks {where}")
    }


def _assert_blocks_converge(live, rb):
    """five_hour_blocks: CLOSED blocks are journal-covered (block_close evts) and
    must match live EXACTLY; the trailing OPEN block is a re-materialized
    projection whose is_closed/timestamps are time-dependent at rebuild (§5.3
    documented edge — in production rebuild runs at ~real-now so the current
    window's reset is still in the future and it stays open, but a fixed-date
    fixture's window reset is in the past). So compare closed-in-LIVE blocks fully,
    and separately require every live window to exist in the rebuild."""
    live_closed = _block_map(live, "WHERE is_closed = 1")
    rb_all = _block_map(rb)
    for key, row in live_closed.items():
        assert rb_all.get(key) == row, (
            f"closed block {key} diverged: live={row!r} rebuilt={rb_all.get(key)!r}")
    live_all = _block_map(live)
    assert set(live_all) <= set(rb_all), (
        f"rebuild missing blocks: {set(live_all) - set(rb_all)}")
    # Open-in-live blocks are re-materialized projections whose is_closed / last_*
    # / final_percent are time-dependent at rebuild (§5.3), but their window key
    # and BOUNDARY timestamps (block_start_at, five_hour_resets_at — pure functions
    # of the window key) MUST survive re-materialization. Assert those structural
    # columns explicitly, not mere key-existence (Task-8 P3-6).
    def _boundaries(conn, where):
        cols = [d[1] for d in conn.execute("PRAGMA table_info(five_hour_blocks)")]
        idx = {c: i for i, c in enumerate(cols)}
        return {
            row[idx["five_hour_window_key"]]:
                (row[idx["block_start_at"]], row[idx["five_hour_resets_at"]])
            for row in conn.execute(f"SELECT * FROM five_hour_blocks {where}")
        }
    live_open_bounds = _boundaries(live, "WHERE is_closed = 0")
    rb_bounds = _boundaries(rb, "")
    for key, bounds in live_open_bounds.items():
        assert rb_bounds.get(key) == bounds, (
            f"open block {key} boundary columns diverged: "
            f"live={bounds!r} rebuilt={rb_bounds.get(key)!r}")
    # Children of closed-in-live blocks are journal-covered → match exactly.
    for child in ("five_hour_block_models", "five_hour_block_projects"):
        keys = ", ".join(str(int(k)) for k in live_closed) or "NULL"
        lr = _table_rows(live, child, f"WHERE five_hour_window_key IN ({keys})")
        rr = _table_rows(rb, child, f"WHERE five_hour_window_key IN ({keys})")
        assert lr == rr, f"{child} for closed blocks diverged: {lr!r} vs {rr!r}"


def _rebuild_into(jr, tmp_path):
    target = tmp_path / "rebuilt.db"
    res = jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"),
        target_path=str(target),
    )
    import _cctally_core
    conn = _cctally_core.open_db(_target_path=str(target))
    return conn, res


def _assert_converges(ns, jr, tmp_path):
    import _cctally_core
    live = _cctally_core.open_db()
    rb, res = _rebuild_into(jr, tmp_path)
    try:
        L = _canonical_dump(live)
        R = _canonical_dump(rb)
        for table in L:
            assert L[table] == R[table], (
                f"{table} diverged: live={L[table]!r} rebuilt={R[table]!r}")
        _assert_blocks_converge(live, rb)
    finally:
        live.close()
        rb.close()
    return L, res


# ==========================================================================
# Item 1 / Item 5 — determinism
# ==========================================================================

def test_live_vs_rebuild_convergence_mixed_workload(ns, tmp_path):
    jr, J = _jr(), _jlib()
    # (1) accept + dedup + crossing + 5h data
    jr.append_record(_claude_obs(J, at="2026-01-04T09:00:00Z", pct=5.0,
                                 fhp=20.0, fhr="2026-01-04T14:00:00Z"))
    jr.run_stats_ingest(mode="authoritative")
    jr.append_record(_claude_obs(J, at="2026-01-04T09:05:00Z", pct=5.0,
                                 fhp=20.0, fhr="2026-01-04T14:00:00Z"))
    jr.run_stats_ingest(mode="authoritative")  # dedup skip
    jr.append_record(_claude_obs(J, at="2026-01-04T10:00:00Z", pct=9.0,
                                 fhp=40.0, fhr="2026-01-04T14:00:00Z"))
    jr.run_stats_ingest(mode="opportunistic")
    _assert_converges(ns, jr, tmp_path)


def test_rebuild_validation_failure_leaves_live_destination_untouched(
    ns, tmp_path, monkeypatch
):
    """#388: validation is a publication gate, not a post-cutover diagnostic."""
    jr, J = _jr(), _jlib()
    import _cctally_core

    _seed_one_snapshot(jr, J)
    before = _cctally_core.open_db()
    try:
        expected = before.execute(
            "SELECT weekly_percent, journal_id "
            "FROM weekly_usage_snapshots ORDER BY id"
        ).fetchall()
    finally:
        before.close()

    def reject(_conn, _high_water):
        raise jr.JournalError("simulated representative B-tree validation failure")

    monkeypatch.setattr(jr, "_validate_rebuilt_stats_index", reject)
    with pytest.raises(jr.JournalError, match="representative B-tree"):
        jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))

    after = _cctally_core.open_db()
    try:
        actual = after.execute(
            "SELECT weekly_percent, journal_id "
            "FROM weekly_usage_snapshots ORDER BY id"
        ).fetchall()
    finally:
        after.close()
    assert actual == expected
    quarantine = _cctally_core.APP_DIR / "quarantine"
    assert not quarantine.exists() or not list(quarantine.iterdir())


def test_rebuild_validator_rejects_integrity_and_cursor_mismatch(ns, tmp_path):
    jr = _jr()
    import _cctally_core

    scratch = tmp_path / "validator.db"
    conn = _cctally_core.open_db(_target_path=str(scratch))
    try:
        class IntegrityFailure:
            def execute(self, sql, *args):
                if sql == "PRAGMA integrity_check":
                    return [("database disk image is malformed",)]
                return conn.execute(sql, *args)

        with pytest.raises(jr.JournalError, match="failed integrity_check"):
            jr._validate_rebuilt_stats_index(IntegrityFailure(), None)
        with pytest.raises(jr.JournalError, match="pinned journal high-water"):
            jr._validate_rebuilt_stats_index(conn, ("2099-01.jsonl", 7))
    finally:
        conn.close()


def test_crash_replay_determinism(ns, tmp_path, monkeypatch):
    # Inject the §5.2 crash window: the cycle appended+fsync'd its evt lines but
    # the index COMMIT (and cursor advance) was lost. Raising in `_write_cursor`
    # — the last step before COMMIT, after every evt append — reproduces exactly
    # that: the txn rolls back (rows + cursor undone) while the evt lines stay in
    # the journal. The next cycle re-reads the range (cursor unmoved), replays the
    # fsync'd evts + re-derives the obs (deterministic ids), converging with NO
    # duplicate rows; a rebuild over the now-duplicate-bearing journal matches.
    jr, J = _jr(), _jlib()
    jr.append_record(_claude_obs(J, at="2026-01-04T09:00:00Z", pct=6.0))

    real_write_cursor = jr._write_cursor
    boom = {"armed": True}

    def flaky_write_cursor(conn, segment, offset):
        if boom["armed"]:
            boom["armed"] = False
            raise sqlite3.OperationalError("simulated lost COMMIT (crash window)")
        return real_write_cursor(conn, segment, offset)

    monkeypatch.setattr(jr, "_write_cursor", flaky_write_cursor)
    with pytest.raises(sqlite3.OperationalError):
        jr.run_stats_ingest(mode="authoritative")  # evts fsync'd, commit lost
    monkeypatch.setattr(jr, "_write_cursor", real_write_cursor)
    jr.run_stats_ingest(mode="authoritative")  # resume — converges, no dupes

    # Duplicate evt lines are LEGAL and present (cycle 1's fsync'd evts + cycle
    # 2's re-derivation both appended sa:<obs id> — byte-identical).
    L, _res = _assert_converges(ns, jr, tmp_path)
    assert len(L["weekly_usage_snapshots"]) == 1, "crash-replay must not duplicate"


# ==========================================================================
# Item 3 — classifier-gated auto-heal
# ==========================================================================

def _seed_one_snapshot(jr, J):
    jr.append_record(_claude_obs(J, at="2026-01-04T09:00:00Z", pct=7.0))
    jr.run_stats_ingest(mode="authoritative")


@pytest.fixture
def no_spawn(monkeypatch):
    """Record the detached spawn instead of launching a real background process."""
    import _cctally_update

    spawned: list[str] = []
    monkeypatch.setattr(
        _cctally_update,
        "_spawn_detached",
        lambda command: spawned.append(command) or True,
    )
    monkeypatch.setattr(
        _cctally_update,
        "_spawn_detached_with_pid",
        lambda command, **_kw: spawned.append(command) or os.getpid(),
    )
    return spawned


def test_corrupt_stats_db_defers_the_heal_and_the_worker_recovers_it(
    ns, tmp_path, no_spawn,
):
    """#530: the hook admits promptly; its worker captures and rebuilds."""
    jr, J = _jr(), _jlib()
    import _cctally_core
    import _cctally_db
    import _cctally_store as st
    _seed_one_snapshot(jr, J)
    _pre = _cctally_core.open_db()
    try:
        before = [dict(r) for r in _pre.execute(
            "SELECT weekly_percent, journal_id FROM weekly_usage_snapshots "
            "ORDER BY id")]
    finally:
        _pre.close()

    # Page-mangle: overwrite the header with non-DB garbage.
    with open(_cctally_core.DB_PATH, "r+b") as f:
        f.write(b"not a database " * 200)

    with pytest.raises(_cctally_db.StatsHealDeferred) as deferred:
        _cctally_core.open_db()
    assert deferred.value.outcome == "spawned"
    assert no_spawn == [st.STATS_CORRUPTION_HEAL_COMMAND]

    logs = _cctally_core.LOG_DIR
    forensics = [p for p in logs.iterdir() if "corruption-forensics" in p.name]
    assert forensics == [], "forensics belongs to the elected fresh worker"
    qdir = _cctally_core.APP_DIR / "quarantine"
    assert not qdir.exists(), (
        "the caller's thread must not replace anything — the worker owns that"
    )

    request = st._read_stats_heal_request()
    assert request["healId"] == deferred.value.heal_id
    assert request["probeKind"] == st._STATS_HEAL_PROBE_READABILITY
    assert request["forensicsPath"] is None
    assert deferred.value.forensics_path is None
    assert request["journalHighWater"] is not None

    import types as _types
    assert st.cmd_stats_corruption_heal_internal(_types.SimpleNamespace()) == 0

    healed = _cctally_core.open_db()
    try:
        after = [dict(r) for r in healed.execute(
            "SELECT weekly_percent, journal_id FROM weekly_usage_snapshots ORDER BY id")]
    finally:
        healed.close()
    assert after == before, "the worker must recover journal-covered facts"

    incidents = list(qdir.iterdir()) if qdir.exists() else []
    assert len(incidents) == 1, "the damaged family is quarantined into an incident dir"
    assert (incidents[0] / "manifest.json").exists()
    events = st.read_stats_heal_events()
    assert len(events) == 1
    assert pathlib.Path(events[0]["forensicsPath"]).is_absolute()
    assert pathlib.Path(events[0]["forensicsPath"]).exists()
    assert st._read_stats_heal_request() is None, (
        "a completed worker clears its own request"
    )
    log = (_cctally_core.LOG_DIR / "stats-corruption-heal.log").read_text()
    assert "result=success" in log
    assert request["healId"] in log


# ==========================================================================
# #949 — a replace publication keeps the incremental selector advancing
# ==========================================================================

def test_heal_admission_spawns_once_and_coalesces_later_detections(
    ns, tmp_path, no_spawn,
):
    """Repeated detections must not create a detached-process storm."""
    import _cctally_store as st

    request = {"schemaVersion": 1, "healId": "a", "probeKind": "readability"}
    assert st.defer_stats_corruption_heal(request) == "spawned"
    assert st.defer_stats_corruption_heal(
        {**request, "healId": "b"}
    ) == "pending"
    assert no_spawn == [st.STATS_CORRUPTION_HEAL_COMMAND]
    assert st._read_stats_heal_request()["healId"] == "a", (
        "a coalesced detection must not overwrite the request in flight"
    )
    events = st.read_stats_heal_events()
    assert len(events) == 1
    assert events[0]["healId"] == "a"
    assert events[0]["coalescedDetections"] == 1


def test_admission_contender_receives_the_elected_identity_before_marker_reread(
    ns, tmp_path, monkeypatch,
):
    """A loser arriving before marker creation must still name the winner."""
    import threading
    import _cctally_db
    import _cctally_store as st

    entered = threading.Event()
    contender_attempted = threading.Event()
    release = threading.Event()
    real_write = _cctally_db._atomic_write_private_json
    real_acquire = st._heal_flock_bounded
    first_marker_write = True

    def observed_acquire(path, timeout_s):
        if threading.current_thread().name == "heal-admission-contender":
            contender_attempted.set()
        return real_acquire(path, timeout_s)

    def paused_write(path, payload):
        nonlocal first_marker_write
        if path == st._stats_heal_marker_path() and first_marker_write:
            first_marker_write = False
            entered.set()
            assert release.wait(PRESENCE_BACKSTOP_SECONDS)
        return real_write(path, payload)

    monkeypatch.setattr(_cctally_db, "_atomic_write_private_json", paused_write)
    monkeypatch.setattr(st, "_heal_flock_bounded", observed_acquire)
    results = {}

    def reserve(name):
        request = {"healId": name, "probeKind": "readability"}
        event = {
            **st.build_stats_heal_event(request, "pending-classification"),
            "outcome": "admitted",
            "coalescedDetections": 0,
        }
        results[name] = st._reserve_stats_corruption_heal(
            request, admission_event=event,
        )

    winner = threading.Thread(target=reserve, args=("winner",))
    loser = threading.Thread(
        target=reserve,
        args=("loser",),
        name="heal-admission-contender",
    )
    winner.start()
    admission_deadline = time.monotonic() + PRESENCE_BACKSTOP_SECONDS
    assert entered.wait(remaining(admission_deadline))
    loser.start()
    assert contender_attempted.wait(remaining(admission_deadline)), (
        "the losing reservation never attempted the admission flock"
    )
    release.set()
    # timing-budget: the winning reservation thread has recorded its outcome in `results`
    winner.join(timeout=PRESENCE_BACKSTOP_SECONDS)
    # timing-budget: the losing reservation thread has recorded its outcome in `results`
    loser.join(timeout=PRESENCE_BACKSTOP_SECONDS)

    assert results["winner"][0] == "reserved"
    assert results["loser"][0] == "pending"
    assert results["loser"][1]["healId"] == "winner"
    assert results["loser"][1]["coalescedDetections"] == 1
    assert st._read_stats_heal_request()["healId"] == "winner"
    events = st.read_stats_heal_events()
    assert [(e["healId"], e["coalescedDetections"]) for e in events] == [
        ("winner", 1)
    ]


def test_admission_rolls_back_promptly_when_occurrence_event_cannot_persist(
    ns, tmp_path, monkeypatch,
):
    """No event means no owner, no marker and no ten-second detector wait.

    "Promptly" is the admission's own bounded ring wait reaching the ring
    lock, not a wall-clock reading of the whole call: an `elapsed < 1.0`
    check of that call failed under `-n 10` load while every behavior held.
    """
    import fcntl
    import _cctally_db
    import _cctally_store as st

    st._cctally_core.LOG_DIR.mkdir(parents=True, exist_ok=True)
    acquisitions = []
    marker_writes = []
    real_acquire = st._heal_flock_bounded
    real_write = _cctally_db._atomic_write_private_json

    def observed_acquire(path, timeout_s):
        fd = real_acquire(path, timeout_s)
        acquisitions.append((pathlib.Path(path), timeout_s, fd is not None))
        return fd

    def observed_write(path, payload):
        if pathlib.Path(path) == st._stats_heal_marker_path():
            marker_writes.append(payload.get("healId"))
        return real_write(path, payload)

    monkeypatch.setattr(st, "_heal_flock_bounded", observed_acquire)
    monkeypatch.setattr(_cctally_db, "_atomic_write_private_json",
                        observed_write)
    held = os.open(
        st._stats_heal_ring_lock_path(), os.O_WRONLY | os.O_CREAT, 0o600,
    )
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        status, elected = st._reserve_stats_corruption_heal(
            {"healId": "unrecorded", "probeKind": "readability"}
        )
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        os.close(held)

    # Failed admission.
    assert (status, elected) == ("failed", None)
    # Timeout propagation: the occurrence event's ring lock was tried with the
    # admission's own short wait, never the detector's ten-second ring wait,
    # and that bounded wait is what failed.
    ring = [(timeout, won) for path, timeout, won in acquisitions
            if path == st._stats_heal_ring_lock_path()]
    assert ring == [(st._STATS_HEAL_ADMISSION_RING_WAIT_S, False)], acquisitions
    assert st._STATS_HEAL_ADMISSION_RING_WAIT_S < st._STATS_HEAL_RING_WAIT_S
    admission = [(timeout, won) for path, timeout, won in acquisitions
                 if path == st._stats_heal_admission_path()]
    assert admission == [(st._STATS_HEAL_ADMISSION_WAIT_S, True)], acquisitions
    # Rollback: the marker was written inside admission, then removed when its
    # event could not persist. No marker, no event.
    assert marker_writes == ["unrecorded"]
    assert not st._stats_heal_marker_path().exists()
    assert st._read_stats_heal_request() is None
    assert st.read_stats_heal_events() == []
    # Both locks are free again: a later detection is not held off.
    for path in (st._stats_heal_admission_path(),
                 st._stats_heal_ring_lock_path()):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def test_worker_finalization_reconciles_a_coalesced_count_after_ring_contention(
    ns, tmp_path, monkeypatch,
):
    """The marker carries exact accounting until the worker settles it."""
    import _cctally_store as st

    request = {"healId": "owner", "probeKind": "readability"}
    assert st.reserve_stats_corruption_heal(request) == "reserved"
    real_update = st.update_stats_heal_event
    monkeypatch.setattr(st, "update_stats_heal_event", lambda *_a, **_kw: False)
    status, elected = st._reserve_stats_corruption_heal(
        {"healId": "loser", "probeKind": "readability"}
    )
    assert status == "pending"
    assert elected["healId"] == "owner"
    assert elected["coalescedDetections"] == 1
    assert st.read_stats_heal_events()[0]["coalescedDetections"] == 0

    monkeypatch.setattr(st, "update_stats_heal_event", real_update)
    assert st._finalize_stats_heal_request("owner") is True
    assert st._read_stats_heal_request() is None
    assert st.read_stats_heal_events()[0]["coalescedDetections"] == 1


def test_spawn_failure_waits_for_a_coalescer_and_settles_its_final_count(
    ns, tmp_path, monkeypatch,
):
    """A coalescer holding admission cannot leave a fresh ownerless marker."""
    import threading
    import _cctally_db
    import _cctally_store as st
    import _cctally_update

    owner = {"healId": "spawn-owner", "probeKind": "readability"}
    assert st.reserve_stats_corruption_heal(owner) == "reserved"
    entered = threading.Event()
    finisher_attempted = threading.Event()
    release = threading.Event()
    real_write = _cctally_db._atomic_write_private_json
    real_acquire = st._heal_flock_bounded

    def observed_acquire(path, timeout_s):
        if threading.current_thread().name == "heal-spawn-finisher":
            finisher_attempted.set()
        return real_acquire(path, timeout_s)

    def pause_coalescer(path, payload):
        if (
            path == st._stats_heal_marker_path()
            and int(payload.get("coalescedDetections") or 0) == 1
        ):
            entered.set()
            assert release.wait(PRESENCE_BACKSTOP_SECONDS)
        return real_write(path, payload)

    monkeypatch.setattr(_cctally_db, "_atomic_write_private_json", pause_coalescer)
    monkeypatch.setattr(st, "_heal_flock_bounded", observed_acquire)
    monkeypatch.setattr(_cctally_update, "_spawn_detached_with_pid",
                        lambda _cmd, **_kw: None)
    results = {}

    def coalesce():
        results["coalescer"] = st._reserve_stats_corruption_heal(
            {"healId": "spawn-loser", "probeKind": "readability"}
        )

    def fail_spawn():
        results["spawn"] = st.complete_stats_corruption_heal("reserved")

    loser = threading.Thread(target=coalesce)
    finisher = threading.Thread(target=fail_spawn, name="heal-spawn-finisher")
    loser.start()
    completion_deadline = time.monotonic() + PRESENCE_BACKSTOP_SECONDS
    assert entered.wait(remaining(completion_deadline))
    finisher.start()
    assert finisher_attempted.wait(remaining(completion_deadline)), (
        "spawn-failure cleanup never attempted the admission flock"
    )
    release.set()
    # timing-budget: the coalescing loser has recorded its outcome in `results`
    loser.join(timeout=PRESENCE_BACKSTOP_SECONDS)
    # timing-budget: the finishing rebuild thread has recorded its outcome in `results`
    finisher.join(timeout=PRESENCE_BACKSTOP_SECONDS)

    assert results["coalescer"][0] == "pending"
    assert results["coalescer"][1]["healId"] == "spawn-owner"
    assert results["spawn"] == "failed"
    assert st._read_stats_heal_request() is None
    events = st.read_stats_heal_events()
    assert len(events) == 1
    assert events[0]["outcome"] == "spawn-failed"
    assert events[0]["coalescedDetections"] == 1


def test_stale_crashed_owner_is_terminalized_and_replaced(
    ns, tmp_path, no_spawn,
):
    """A dead worker's stale marker cannot suppress the next recovery owner."""
    jr, J = _jr(), _jlib()
    import _cctally_core
    import _cctally_db
    import _cctally_store as st

    _seed_one_snapshot(jr, J)
    with open(_cctally_core.DB_PATH, "r+b") as handle:
        handle.write(b"not a database " * 200)
    with pytest.raises(_cctally_db.StatsHealDeferred) as first:
        _cctally_core.open_db()
    marker = st._stats_heal_marker_path()
    stale = time.time() - st._STATS_HEAL_RETRY_SECONDS - 1
    os.utime(marker, (stale, stale))

    with pytest.raises(_cctally_db.StatsHealDeferred) as second:
        _cctally_core.open_db()
    assert second.value.outcome == "spawned"
    assert second.value.heal_id != first.value.heal_id
    assert st._read_stats_heal_request()["healId"] == second.value.heal_id
    events = {event["healId"]: event for event in st.read_stats_heal_events()}
    assert events[first.value.heal_id]["outcome"] == "stale-retried"
    assert events[second.value.heal_id]["outcome"] == "admitted"
    assert no_spawn == [
        st.STATS_CORRUPTION_HEAL_COMMAND,
        st.STATS_CORRUPTION_HEAL_COMMAND,
    ]


def _age_heal_marker(st):
    stale = time.time() - st._STATS_HEAL_RETRY_SECONDS - 1
    os.utime(st._stats_heal_marker_path(), (stale, stale))


@pytest.mark.parametrize("identity,owner_end", [("null-birth", "finalized")])
def test_an_uncertain_heal_owner_keeps_its_request(
    ns, tmp_path, monkeypatch, identity, owner_end,
):
    """#1012 T8. Detects the heal admission invalidating a live heal whose
    identity it cannot confirm: replacing the request (`stale-retried`, a new
    `healId`) makes the live worker's persist and finalize refuse it. The
    admission now keeps request A, refreshes its marker and launches one
    same-request contender, which never records `busy` while the owner's
    identity is unconfirmed and takes over once the owner releases: a
    no-op when A was finalized, a real retry of A when it was not."""
    import types as _types
    import _cctally_db
    import _cctally_store as st
    import _cctally_update
    from test_997_worker_lifecycle import (
        _Run, _SyntheticOwner, _flock_barrier, _ps_times_out_for,
        _refusals_by, _until)

    request_a = {"healId": "A", "probeKind": "readability",
                 "forensicsDisposition": "confirmed"}
    assert st._reserve_stats_corruption_heal(request_a)[0] == "reserved"
    if identity == "null-birth":
        owner = _SyntheticOwner("heal", birth=None)
    else:
        owner = _SyntheticOwner("heal")
    owner.start()
    contender = None
    try:
        if identity == "identity-timeout":
            _ps_times_out_for(monkeypatch, os.getpid())
        _age_heal_marker(st)
        launches = []
        monkeypatch.setattr(
            _cctally_update, "_spawn_detached_with_pid",
            lambda command, *, env=None: launches.append(
                (env or {}).get(st.REBUILD_LAUNCH_ENV)) or os.getpid())
        unlinks = []
        real_unlink = st._unlink_stats_heal_marker_under_admission
        monkeypatch.setattr(
            st, "_unlink_stats_heal_marker_under_admission",
            lambda *a, **k: unlinks.append(a) or real_unlink(*a, **k))
        status, elected = st._reserve_stats_corruption_heal(
            {"healId": "B", "probeKind": "readability"})
        assert (status, elected["healId"]) == ("retry-elected", "A")
        assert st.complete_stats_corruption_heal(status) == "spawned"
        assert len(launches) == 1 and unlinks == []
        assert st._read_stats_heal_request()["healId"] == "A"
        assert time.time() - st._stats_heal_marker_path().stat().st_mtime < 5
        assert not [e for e in st.read_stats_heal_events()
                    if e["outcome"] == "stale-retried"]
        assert st._stats_open_maintenance_timeout_message() == str(
            _cctally_db.StatsHealDeferred("pending"))

        ran = []

        def run_heal(request):
            ran.append(request.get("healId"))
            return "declined-readable"

        monkeypatch.setattr(st, "_run_stats_corruption_heal", run_heal)
        answers = []
        real_ownership = st._rebuild_worker_ownership
        monkeypatch.setattr(
            st, "_rebuild_worker_ownership",
            lambda worker: answers.append(real_ownership(worker))
            or answers[-1])
        contender_ids: list = []
        bar = _flock_barrier(
            _types.SimpleNamespace(app=pathlib.Path(st._cctally_core.APP_DIR)),
            monkeypatch, "heal", holder_ids=[], claimant_ids=contender_ids)
        monkeypatch.setenv(st.REBUILD_LAUNCH_ENV, launches[0])
        contender = _Run(
            lambda: st.cmd_stats_corruption_heal_internal(
                _types.SimpleNamespace()),
            register=contender_ids, name="contender")
        contender.start()
        _until(lambda: (_refusals_by(bar, contender.ident, "claim") >= 2
                        and "uncertain" in answers)
               or not contender.is_alive(),
               "the contender never waited on the uncertain owner")
        assert contender.is_alive(), "the contender gave up on an uncertain owner"
        assert "owned" not in answers
        ledger = st.read_launch_ledger("heal")["ledger"]
        assert not [e for e in ledger["entries"] if e["outcome"] == "busy"]
        if owner_end == "finalized":
            current = dict(st._read_stats_heal_request())
            assert st._persist_stats_heal_request(current) is True
            assert st._finalize_stats_heal_request("A") is True
            owner.finish("success")
        else:
            owner.finish("failed")
        contender.finish()
    finally:
        owner.release()
        if contender is not None:
            contender.finish()
    assert contender.result == 0
    ledger = st.read_launch_ledger("heal")["ledger"]
    (entry,) = [e for e in ledger["entries"] if e["launchId"] == launches[0]]
    if owner_end == "finalized":
        assert entry["outcome"] == "finished:no-request" and ran == []
    else:
        assert entry["outcome"] == "finished:declined-readable"
        assert ran == ["A"], "the contender did not retry request A"
        assert st._read_stats_heal_request() is None
    assert not [e for e in ledger["entries"] if e["outcome"] == "busy"]


def test_an_uncertain_heal_record_without_a_request_still_admits(
    ns, tmp_path, no_spawn,
):
    """#1012. Detects an uncertain heal record blocking recovery forever:
    with no marker there is no request to preserve, so an unreadable run
    state must not turn every detection into a failed admission (the worker
    that would archive that state is never launched). It admits the new
    request and spawns its worker, as the lock probe's "no worker" did."""
    import _cctally_store as st

    st._cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    st._worker_state_path("heal").write_bytes(b"{not json")
    assert st._rebuild_worker_ownership("heal") == "uncertain"
    status, elected = st._reserve_stats_corruption_heal(
        {"healId": "fresh", "probeKind": "readability"})
    assert (status, elected["healId"]) == ("reserved", "fresh")
    assert st.complete_stats_corruption_heal(status) == "spawned"
    assert no_spawn == [st.STATS_CORRUPTION_HEAL_COMMAND]


def test_an_unreadable_marker_under_an_uncertain_heal_record_still_admits(
    ns, tmp_path, no_spawn,
):
    """#1012 C3. Detects an unreadable heal marker stranding recovery while
    the owner is uncertain: every detection returned `failed` and nothing
    ever launched the worker. A corrupt marker carries no healId a live
    worker could still persist or finalize against, so the admission
    proceeds exactly as with no marker."""
    import _cctally_store as st

    st._cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    st._worker_state_path("heal").write_bytes(b"{not json")
    st._stats_heal_marker_path().write_bytes(b"{not json")
    _age_heal_marker(st)
    assert st._rebuild_worker_ownership("heal") == "uncertain"
    status, elected = st._reserve_stats_corruption_heal(
        {"healId": "fresh", "probeKind": "readability"})
    assert (status, elected["healId"]) == ("reserved", "fresh")
    assert st.complete_stats_corruption_heal(status) == "spawned"
    assert no_spawn == [st.STATS_CORRUPTION_HEAL_COMMAND]
    assert st._read_stats_heal_request()["healId"] == "fresh"


def test_a_retry_elected_spawn_failure_keeps_request_a(
    ns, tmp_path, monkeypatch,
):
    """#1012 C2 (G9/G10). Detects a failed contender launch for an uncertain
    owner dropping that owner's request: removing A's marker, or marking A
    `spawn-failed`, makes the possibly live worker's persist and finalize
    refuse A. The failed start is recorded in the launch ledger only, and A
    stays pending."""
    import _cctally_store as st
    from test_997_worker_lifecycle import _SyntheticOwner

    assert st._reserve_stats_corruption_heal(
        {"healId": "A", "probeKind": "readability",
         "forensicsDisposition": "confirmed"})[0] == "reserved"
    owner = _SyntheticOwner("heal", birth=None).start()
    try:
        _age_heal_marker(st)
        launches = []
        monkeypatch.setattr(
            st, "_spawn_rebuild_worker",
            lambda command, launch_id: launches.append(launch_id) or None)
        status, elected = st._reserve_stats_corruption_heal(
            {"healId": "B", "probeKind": "readability"})
        assert (status, elected["healId"]) == ("retry-elected", "A")
        assert st.complete_stats_corruption_heal(status) == "pending"
        assert len(launches) == 1
        assert st._read_stats_heal_request()["healId"] == "A"
        ledger = st.read_launch_ledger("heal")["ledger"]
        (entry,) = [e for e in ledger["entries"]
                    if e["launchId"] == launches[0]]
        assert entry["outcome"] == "spawn-failed"
        assert not [e for e in st.read_stats_heal_events()
                    if e["healId"] == "A" and e["outcome"] == "spawn-failed"]
    finally:
        owner.finish("failed")


def test_a_dead_heal_owner_takes_the_stale_retry_path(
    ns, tmp_path, no_spawn,
):
    """#1012 T8. Detects the uncertain path swallowing a confirmed death: a
    heal owner whose pid is gone is absent, so its stale request is retried
    under a new id exactly as before."""
    import subprocess
    import sys as _sys
    import _cctally_db
    import _cctally_store as st
    from test_997_worker_lifecycle import _SyntheticOwner

    assert st._reserve_stats_corruption_heal(
        {"healId": "A", "probeKind": "readability",
         "forensicsDisposition": "confirmed"})[0] == "reserved"
    sleeper = subprocess.Popen([_sys.executable, "-c",
                                "import time; time.sleep(600)"])
    owner = _SyntheticOwner("heal", pid=sleeper.pid)
    owner.start()
    try:
        sleeper.kill()
        sleeper.wait(timeout=PRESENCE_BACKSTOP_SECONDS)
        assert st._rebuild_worker_ownership("heal") == "absent"
        assert st._stats_open_maintenance_timeout_message() == (
            st._STATS_OPEN_MAINTENANCE_TIMEOUT_MSG)
        _age_heal_marker(st)
        status, elected = st._reserve_stats_corruption_heal(
            {"healId": "B", "probeKind": "readability"})
        assert (status, elected["healId"]) == ("reserved", "B")
        events = {e["healId"]: e for e in st.read_stats_heal_events()}
        assert events["A"]["outcome"] == "stale-retried"
    finally:
        owner.finish("failed")
        if sleeper.poll() is None:
            sleeper.kill()
            sleeper.wait(timeout=PRESENCE_BACKSTOP_SECONDS)


def test_heal_admission_and_epoch_admission_cannot_suppress_each_other(
    ns, tmp_path, no_spawn,
):
    """The two deferrals own disjoint admission, marker and worker files."""
    import _cctally_store as st

    paths = {
        st._stats_heal_marker_path(),
        st._stats_heal_admission_path(),
        st._stats_heal_worker_path(),
        st._stats_heal_log_path(),
    }
    epoch_paths = {
        st._stats_epoch_rebuild_marker_path(),
        st._stats_epoch_rebuild_admission_path(),
        st._stats_epoch_rebuild_worker_path(),
        st._stats_epoch_rebuild_log_path(),
    }
    assert paths.isdisjoint(epoch_paths)
    assert st.defer_stats_epoch_rebuild() == "spawned"
    assert st.defer_stats_corruption_heal({"healId": "q"}) == "spawned"


def test_deleted_stats_db_recovers_via_reingest(ns):
    # A deleted stats.db is disposable: open_db recreates it fresh and the next
    # ingest re-folds every journal line from cursor 0.
    jr, J = _jr(), _jlib()
    import _cctally_core
    _seed_one_snapshot(jr, J)
    os.unlink(_cctally_core.DB_PATH)
    jr.run_stats_ingest(mode="authoritative")
    conn = _cctally_core.open_db()
    try:
        n = conn.execute("SELECT COUNT(*) FROM weekly_usage_snapshots").fetchone()[0]
    finally:
        conn.close()
    assert n == 1


def test_busy_error_does_not_trigger_heal(ns):
    import _cctally_store as st
    # A non-corruption DatabaseError (BUSY / locked) must be DECLINED.
    assert st.HEAL_HOOK("stats", sqlite3.OperationalError("database is locked")) is False
    assert st.HEAL_HOOK(
        "stats", sqlite3.OperationalError("disk I/O error: no space")) is False
    qdir = None
    import _cctally_core
    qdir = _cctally_core.APP_DIR / "quarantine"
    assert not qdir.exists(), "a BUSY error must never quarantine"


def test_locked_recheck_rejects_lazy_open_corruption(monkeypatch, tmp_path):
    """Linux SQLite may answer SELECT 1 without reading a corrupt DB header."""
    import _cctally_store as st

    path = tmp_path / "stats.db"
    path.write_bytes(b"not a database")

    class LazyCorruptConnection:
        def execute(self, sql):
            if sql == "SELECT 1":
                return self
            raise sqlite3.DatabaseError("file is not a database")

        def fetchone(self):
            return (1,)

        def close(self):
            pass

    # #630 S2: patch the IMPORTER's reference, never the shared
    # stdlib module object, which every other importer and every
    # concurrent thread resolves through.
    _iso_sqlite3 = types.SimpleNamespace(**vars(st.sqlite3))
    _iso_sqlite3.connect = lambda *_args, **_kwargs: LazyCorruptConnection()
    monkeypatch.setattr(st, "sqlite3", _iso_sqlite3)

    assert st._probe_stats_ok(path) is False


# --- #496 S3 Task 11: the F4 gate, the F6 ring, the F15 message ---------

def test_an_unconfirmed_worker_probe_declines_without_replacement(
    ns, tmp_path, no_spawn, capsys,
):
    """Classifier gating remains a precondition inside the elected worker."""
    jr, J = _jr(), _jlib()
    import _cctally_core
    import _cctally_db
    import _cctally_store as st
    _seed_one_snapshot(jr, J)
    with open(_cctally_core.DB_PATH, "r+b") as f:
        f.write(b"not a database " * 200)

    real = _cctally_db.write_corruption_forensics

    def unconfirmed(*args, **kwargs):
        result = real(*args, **kwargs)
        return _cctally_db.CorruptionForensicsResult(
            path=result.path,
            disposition=_cctally_db.CorruptionProbeDisposition.UNCONFIRMED,
            reason="integrity_check_ok",
            integrity_check=result.integrity_check,
        )

    _cctally_db.write_corruption_forensics = unconfirmed
    try:
        with pytest.raises(_cctally_db.StatsHealDeferred):
            st.HEAL_HOOK(
                "stats", sqlite3.DatabaseError("database disk image is malformed")
            )
        import types as _types
        assert st.cmd_stats_corruption_heal_internal(
            _types.SimpleNamespace()
        ) == 0
    finally:
        _cctally_db.write_corruption_forensics = real

    assert no_spawn == [st.STATS_CORRUPTION_HEAL_COMMAND]
    assert st._read_stats_heal_request() is None
    assert not (_cctally_core.APP_DIR / "quarantine").exists()
    bundles = sorted(_cctally_core.LOG_DIR.glob(
        "stats.db-corruption-forensics-*.json"))
    assert len(bundles) == 1

    events = st.read_stats_heal_events()
    assert [e["disposition"] for e in events] == ["unconfirmed"]
    assert [e["outcome"] for e in events] == ["declined-unconfirmed"]
    assert events[0]["declineReason"] == "integrity_check_ok"
    assert events[0]["forensicsPath"] == str(bundles[0])


def test_a_contended_ring_writer_does_not_drop_its_event(ns, tmp_path):
    """A non-blocking acquire would make the accountability claim false.

    The writer-guard log may drop a line under contention because it is
    advisory; this ring is the only durable notification that a heal happened.
    """
    import threading
    import _cctally_store as st

    errors: list[BaseException] = []

    def writer(prefix: str):
        try:
            for i in range(12):
                st.append_stats_heal_event(
                    st.build_stats_heal_event(
                        {"healId": f"{prefix}-{i}"}, "confirmed"
                    )
                )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        threading.Thread(target=writer, args=(name,))
        for name in ("a", "b", "c")
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    ids = {e["healId"] for e in st.read_stats_heal_events()}
    expected = {f"{p}-{i}" for p in ("a", "b", "c") for i in range(12)}
    assert ids == expected, f"lost events: {sorted(expected - ids)}"


def test_the_ring_is_bounded_by_count_and_stays_private(ns, tmp_path):
    import _cctally_store as st

    total = st._STATS_HEAL_RING_CAPACITY + 7
    for i in range(total):
        st.append_stats_heal_event(
            st.build_stats_heal_event({"healId": f"h{i:03d}"}, "confirmed")
        )
    events = st.read_stats_heal_events()
    assert len(events) == st._STATS_HEAL_RING_CAPACITY
    assert events[-1]["healId"] == f"h{total - 1:03d}"
    assert events[0]["healId"] == f"h{total - st._STATS_HEAL_RING_CAPACITY:03d}"
    mode = st._stats_heal_ring_path().stat().st_mode & 0o777
    assert mode == 0o600, f"the ring holds absolute paths; mode is {oct(mode)}"


def test_a_verdict_that_reaches_no_ring_entry_is_reported_not_dropped(
    ns, tmp_path,
):
    """A legacy/malformed missing event must not make a verdict silent.

    `update_stats_heal_event` settles the entry MATCHING the heal id and
    returns False when there is none. Current admission rolls its marker back
    if the event cannot persist, but this remains a fail-loud defense for an
    old or externally damaged ring. The worker's stdout and stderr are
    `/dev/null`, so the durable heal log is the only channel that can report it.
    """
    import _cctally_core
    import _cctally_store as st

    assert st.read_stats_heal_events() == []
    st._record_stats_heal_outcome("never-appended", "rebuilt")

    log = (_cctally_core.LOG_DIR / "stats-corruption-heal.log").read_text()
    assert "result=ring-update-lost-rebuilt heal=never-appended" in log, log


def test_a_ring_file_that_cannot_be_read_is_reported_not_treated_as_empty(
    ns, tmp_path, capsys,
):
    """A malformed ring reads as an empty ring, and the next writer overwrites
    it, so the accountability history would disappear with nothing said."""
    import _cctally_core
    import _cctally_store as st

    st.append_stats_heal_event(
        st.build_stats_heal_event({"healId": "before-damage"}, "confirmed")
    )
    ring = st._stats_heal_ring_path()
    ring.write_text("{ this is not json")

    assert st.read_stats_heal_events() == []

    err = capsys.readouterr().err
    assert str(ring) in err
    assert "could not be read" in err
    log_path = _cctally_core.LOG_DIR / "stats-corruption-heal.log"
    assert "result=ring-unreadable-JSONDecodeError" in log_path.read_text()

    # Valid JSON that is not a ring is the same loss and reports the same way.
    ring.write_text('{"schemaVersion": 1}')
    assert st.read_stats_heal_events() == []
    assert "result=ring-unreadable-NoEventList" in log_path.read_text()


# --- concurrent heal serialization (spawn multiprocess) ---

def _corrupt_and_open_worker(bin_dir, home_dir, data_dir, q):
    """Meet the corrupt index from a separate process and report the deferral.

    The detached spawn is neutralized: a real background process would race
    the in-process worker the test drives afterwards, and the property under
    test is admission, not process launching.
    """
    try:
        _load_cctally_in_child(bin_dir, home_dir, data_dir)
        import _cctally_core
        import _cctally_db
        import _cctally_update

        _cctally_update._spawn_detached = lambda _command: True
        _cctally_update._spawn_detached_with_pid = (
            lambda _command, **_kw: os.getpid())
        try:
            conn = _cctally_core.open_db()
        except _cctally_db.StatsHealDeferred as deferred:
            q.put(("deferred", deferred.outcome))
            return
        n = conn.execute("SELECT COUNT(*) FROM weekly_usage_snapshots").fetchone()[0]
        conn.close()
        q.put(("ok", n))
    except BaseException as exc:  # pragma: no cover
        q.put(("ERR", f"{type(exc).__name__}:{exc}"))


# --- #496 S3 Task 9: mode-aware maintenance ownership -------------------

def _load_cctally_in_child(bin_dir, home_dir, data_dir):
    import os as _os
    import sys as _sys

    _os.environ["CCTALLY_DATA_DIR"] = data_dir
    _os.environ["HOME"] = home_dir
    _os.environ["TZ"] = "Etc/UTC"
    _sys.path.insert(0, bin_dir)
    import importlib.util
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader("cctally", _os.path.join(bin_dir, "cctally"))
    spec = importlib.util.spec_from_loader("cctally", loader)
    mod = importlib.util.module_from_spec(spec)
    _sys.modules["cctally"] = mod
    loader.exec_module(mod)
    _sys.modules["_cctally_core"].establish_script_owner()  # #787 / #861 spec 5.1
    return mod


def _heal_owning_maintenance_worker(bin_dir, home_dir, data_dir, q):
    """Call the heal while THIS process already holds maintenance EXCLUSIVE."""
    import fcntl as _fcntl
    import os as _os
    import sqlite3 as _sqlite3

    try:
        _load_cctally_in_child(bin_dir, home_dir, data_dir)
        import _cctally_core
        import _cctally_store

        fd = _os.open(
            str(_cctally_core.STATS_LOCK_MAINTENANCE_PATH),
            _os.O_RDWR | _os.O_CREAT,
            0o600,
        )
        _fcntl.flock(fd, _fcntl.LOCK_EX)
        _cctally_core.note_stats_maintenance_acquired()
        try:
            outcome = _cctally_store.HEAL_HOOK(
                "stats",
                _sqlite3.DatabaseError("database disk image is malformed"),
            )
            q.put(("returned", repr(outcome)))
        except BaseException as exc:  # noqa: BLE001 — a deferral is a result
            q.put(("raised", type(exc).__name__))
    except BaseException as exc:  # pragma: no cover
        q.put(("ERR", f"{type(exc).__name__}:{exc}"))


def _heal_under_foreign_holder_worker(bin_dir, home_dir, data_dir, q):
    """Call the heal while ANOTHER process holds maintenance EXCLUSIVE."""
    import sqlite3 as _sqlite3

    try:
        _load_cctally_in_child(bin_dir, home_dir, data_dir)
        import _cctally_store

        try:
            outcome = _cctally_store.HEAL_HOOK(
                "stats",
                _sqlite3.DatabaseError("database disk image is malformed"),
            )
            q.put(("returned", repr(outcome)))
        except BaseException as exc:  # noqa: BLE001 — a deferral is a result
            q.put(("raised", type(exc).__name__))
    except BaseException as exc:  # pragma: no cover
        q.put(("ERR", f"{type(exc).__name__}:{exc}"))


def _run_heal_child(target, tmp_path, *, timeout: float):
    """Drive one heal in a real subprocess; a deadlock FAILS instead of hangs."""
    import _cctally_core

    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    proc = ctx.Process(
        target=target,
        args=(
            _BIN_DIR,
            os.environ["HOME"],
            str(_cctally_core.APP_DIR),
            q,
        ),
    )
    proc.start()
    proc.join(timeout=timeout)
    alive = proc.is_alive()
    if alive:
        proc.terminate()
        # timing-budget: the terminated child process has been reaped
        proc.join(timeout=PRESENCE_BACKSTOP_SECONDS)
        if proc.is_alive():  # pragma: no cover
            proc.kill()
            # timing-budget: the killed child process has been reaped
            proc.join(timeout=PRESENCE_BACKSTOP_SECONDS)
        return None
    return q.get(timeout=10)


def _corrupt_stats_with_journal(ns, tmp_path):
    jr, J = _jr(), _jlib()
    import _cctally_core

    _seed_one_snapshot(jr, J)
    with open(_cctally_core.DB_PATH, "r+b") as f:
        f.write(b"garbage garbage " * 200)
    return _cctally_core


@pytest.mark.parametrize(
    ("branch", "expected"),
    [("prod", "prod-refused")],
)
def test_worker_fail_closed_branches_never_replace_the_corrupt_family(
    ns, tmp_path, monkeypatch, branch, expected,
):
    """Every new negative branch preserves the damaged family byte-for-byte."""
    core = _corrupt_stats_with_journal(ns, tmp_path)
    import _cctally_db
    import _cctally_journal
    import _cctally_store as st

    before = core.DB_PATH.read_bytes()
    request = st._build_stats_heal_request(
        sqlite3.DatabaseError("database disk image is malformed"),
        None,
        post_query=False,
        high_water=_cctally_journal.journal_high_water(),
    )
    if branch == "prod":
        monkeypatch.setattr(_cctally_db, "_would_block_prod_stats", lambda _p: True)
    elif branch in ("maintenance", "ingest"):
        real_flock = st._heal_flock_bounded

        def selected_busy(path, timeout_s):
            target = (
                core.STATS_LOCK_MAINTENANCE_PATH
                if branch == "maintenance"
                else core.JOURNAL_INGEST_LOCK_PATH
            )
            if path == target:
                return None
            return real_flock(path, timeout_s)

        monkeypatch.setattr(st, "_heal_flock_bounded", selected_busy)
    else:
        monkeypatch.setattr(st, "_persist_stats_heal_request", lambda _r: False)

    assert st._run_stats_corruption_heal(request) == expected
    assert core.DB_PATH.read_bytes() == before
    assert not (core.APP_DIR / "quarantine").exists()


def test_worker_retains_request_when_its_deferral_signal_escapes_the_rebuild(
    ns, monkeypatch,
):
    """The worker's own BaseException signal family must stay retryable."""
    import types as _types
    import _cctally_db
    import _cctally_store as st

    request = {"healId": "deferred-worker", "probeKind": "readability"}
    assert st.reserve_stats_corruption_heal(request) == "reserved"
    monkeypatch.setattr(
        st,
        "_run_stats_corruption_heal",
        lambda _request: (_ for _ in ()).throw(
            _cctally_db.StatsEpochRebuildDeferred("pending")
        ),
    )

    assert st.cmd_stats_corruption_heal_internal(_types.SimpleNamespace()) == 0
    assert st._read_stats_heal_request()["healId"] == "deferred-worker"
    event = st.read_stats_heal_events()[0]
    assert event["outcome"] == "failed"
    assert event["error"] == "StatsEpochRebuildDeferred"


def test_heal_under_an_exclusive_holder_does_not_self_deadlock(ns, tmp_path):
    """flock conflicts per open-file-description WITHIN a process: LOCK_EX on
    one fd then LOCK_SH on a second blocks forever, and run_stats_ingest can
    hold exclusive when it calls open_db().

    Ownership-first is the rule: an existing hold is REUSED whatever its mode,
    and nothing is acquired a second time.
    """
    _corrupt_stats_with_journal(ns, tmp_path)
    result = _run_heal_child(
        _heal_owning_maintenance_worker, tmp_path, timeout=90
    )
    assert result is not None, (
        "the corruption heal requested stats.db.maintenance.lock a second "
        "time while this process already held it exclusive, and blocked"
    )
    assert result[0] != "ERR", result
    # A bounded second acquire would not hang, but it would time out against
    # this process's own hold and DECLINE. Ownership-first is what makes the
    # heal proceed, so the decline is what this test has to exclude.
    assert result != ("returned", "False"), (
        "the heal declined instead of reusing the maintenance hold this "
        "process already owns"
    )


def test_heal_does_not_block_a_caller_behind_a_foreign_maintenance_holder(
    ns, tmp_path,
):
    """A detached heal worker owns maintenance EXCLUSIVE for the whole rebuild.

    An ordinary open that meets corruption while that worker runs must not
    wait for it: an unbounded acquire inside the hook is exactly the blocking
    the detached architecture exists to remove.
    """
    core = _corrupt_stats_with_journal(ns, tmp_path)
    lock_fd = os.open(
        str(core.STATS_LOCK_MAINTENANCE_PATH), os.O_RDWR | os.O_CREAT, 0o600
    )
    import fcntl

    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
        result = _run_heal_child(
            _heal_under_foreign_holder_worker, tmp_path, timeout=90
        )
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
    assert result is not None, (
        "the corruption heal blocked indefinitely on a foreign holder of "
        "stats.db.maintenance.lock instead of giving up within a bound"
    )
    assert result[0] != "ERR", result


def test_concurrent_detections_coalesce_into_one_deferred_heal(ns, tmp_path):
    """Three processes meeting the same corrupt index admit ONE heal.

    Before #496 S3 each racer healed inline and the maintenance lock plus the
    locked re-check kept them to one incident. The heal is detached now, so
    admission is what has to hold the line: one request is filed, later
    detections coalesce onto it, and the single worker leaves one incident.
    """
    jr, J = _jr(), _jlib()
    import types as _types
    import _cctally_core
    import _cctally_store as st
    _seed_one_snapshot(jr, J)
    data_dir = str(_cctally_core.APP_DIR)
    home_dir = os.environ["HOME"]
    with open(_cctally_core.DB_PATH, "r+b") as f:
        f.write(b"garbage garbage " * 200)

    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    procs = [ctx.Process(target=_corrupt_and_open_worker,
                         args=(_BIN_DIR, home_dir, data_dir, q)) for _ in range(3)]
    for p in procs:
        p.start()
    results = [q.get(timeout=120) for _ in procs]
    for p in procs:
        p.join(timeout=60)
    assert all(r[0] == "deferred" for r in results), results
    outcomes = sorted(r[1] for r in results)
    assert outcomes == ["pending", "pending", "spawned"], (
        f"admission must file exactly one request: {outcomes}"
    )
    assert not (_cctally_core.APP_DIR / "quarantine").exists(), (
        "no racer may replace the family on its own thread"
    )

    assert st.cmd_stats_corruption_heal_internal(_types.SimpleNamespace()) == 0
    incidents = list((_cctally_core.APP_DIR / "quarantine").iterdir())
    assert len(incidents) == 1, f"one admitted heal, one incident: {incidents}"
    conn = _cctally_core.open_db()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM weekly_usage_snapshots"
        ).fetchone()[0] == 1
    finally:
        conn.close()


# ==========================================================================
# Item 4 — db rebuild --db stats operator command
# ==========================================================================

def test_db_rebuild_command_publishes_in_place_and_rebuilds(ns, capsys):
    """#496 S3: a readable index is published transactionally into the live
    file, so the operator rebuild reproduces the journal-covered state without
    destroying anything.

    The quarantine copy and the line announcing it are gone on this path,
    because preservation is a consequence of destroying a file and nothing is
    destroyed. `db backup --db stats` is the supported snapshot command.
    """
    jr, J = _jr(), _jlib()
    import _cctally_core
    _seed_one_snapshot(jr, J)
    _pre = _cctally_core.open_db()
    try:
        before = _canonical_dump(_pre)
    finally:
        _pre.close()

    import argparse
    rc = ns["cmd_db_rebuild"](argparse.Namespace(db="stats", json=False))
    assert rc == 0
    out = capsys.readouterr().out
    assert "rebuilt stats.db" in out
    assert "quarantined" not in out

    _post = _cctally_core.open_db()
    try:
        after = _canonical_dump(_post)
    finally:
        _post.close()
    assert after == before, "operator rebuild reproduces the journal-covered state"
    quarantine = _cctally_core.APP_DIR / "quarantine"
    assert not quarantine.exists() or list(quarantine.iterdir()) == []


def test_db_rebuild_prod_guard_precedes_common_cutover(
    ns, monkeypatch, capsys
):
    """#388 must not move the #146 refusal behind scratch construction."""
    import argparse
    import _cctally_db
    import _cctally_journal

    monkeypatch.setattr(_cctally_db, "_would_block_prod_stats", lambda _path: True)

    def forbidden_rebuild(**_kwargs):
        raise AssertionError("prod guard allowed rebuild construction")

    monkeypatch.setattr(
        _cctally_journal, "rebuild_stats_index", forbidden_rebuild
    )
    rc = ns["cmd_db_rebuild"](argparse.Namespace(db="stats", json=False))
    assert rc == 2
    assert "refusing to rebuild the prod stats.db" in capsys.readouterr().err


# --------------------------------------------------------------------------
# #1220: stranded stats.db recovery evidence and `db unblock`
# --------------------------------------------------------------------------

def _stats_marker():
    import _cctally_core
    return _cctally_core.DB_PATH.with_name("stats.db.repairing")


def _owner_record(owner):
    """One owner record's bytes: `live`, `dead` or `reused` (a running pid
    whose start identity is another process's)."""
    import json
    import tempfile
    with tempfile.TemporaryDirectory() as scratch:
        target = pathlib.Path(scratch) / "owner"
        write_repair_owner(target, "dead" if owner == "dead" else "live")
        record = json.loads(target.read_text())
    if owner == "reused":
        record["process_start"] = "proc:1"
    return json.dumps(record).encode("utf-8")


_MARKER_CASES = {
    "live": (lambda: _owner_record("live"), "live"),
    "dead": (lambda: _owner_record("dead"), "stranded"),
    "reused-pid": (lambda: _owner_record("reused"), "stranded"),
    "malformed": (lambda: b"{not json", "stranded"),
    "empty": (lambda: b"", "stranded"),
    "not-utf8": (lambda: b"\xff\xfe\x00bad", "stranded"),
    # Replacement decoding leaves valid JSON here: the owner fields decide.
    "live-with-undecodable-byte": (
        lambda: _owner_record("live").replace(b"test-live", b"test-\xff"),
        "live"),
    "no-owner-file": (lambda: None, "stranded"),
    "unreadable": (lambda: _owner_record("dead"), "unverifiable"),
}


@pytest.mark.parametrize("form,case", [
    (form, case) for form in ("file", "directory") for case in _MARKER_CASES
    if (form, case) != ("file", "no-owner-file")])
def test_the_repair_marker_inspector_tells_a_live_owner_from_leftovers(
        ns, form, case):
    """#1220 T4 (failures: a live `db repair` whose marker is called stranded
    loses it to `db unblock`; an unreadable marker is called clear)."""
    import _cctally_core
    import _cctally_db
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    assert _cctally_db.inspect_stats_repair_marker().state == "absent"
    payload, expected = _MARKER_CASES[case]
    marker = _stats_marker()
    record = marker
    if form == "directory":
        marker.mkdir()
        record = marker / "owner"
    content = payload()
    if content is not None:
        record.write_bytes(content)
    if case == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads a mode-000 file")
        record.chmod(0)
    control = _cctally_db.inspect_stats_repair_marker()
    assert (control.kind, control.state) == ("repair_marker", expected)


@pytest.mark.parametrize("case,expected", [
        ("at-source", ("resumable", None)),
        ("no-members-no-incident", ("resumable", None)),
    ])
def test_the_pending_record_inspector_names_what_can_still_resume(
        ns, case, expected):
    """#1220 T4 (failures: a record that no resume can finish is reported as
    pending forever; #1053's legitimate record is called stranded)."""
    import json
    import shutil
    import _cctally_core
    import _cctally_db
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    assert _cctally_db.inspect_pending_quarantine().state == "absent"
    if case != "no-members-no-incident":
        _cctally_core.DB_PATH.write_bytes(b"main")
    pending = publish_pending_quarantine()
    record = json.loads(pending.read_text())
    incident = pathlib.Path(record["incidentPath"])
    if case == "no-members-no-incident":
        assert record["members"] == []
        shutil.rmtree(incident)
    elif case == "not-json":
        pending.write_text("{not json")
    elif case == "not-utf8":
        pending.write_bytes(b"\xff\xfe\x00")
    elif case == "at-both":
        (incident / "stats.db").write_bytes(b"main")
    elif case == "at-neither":
        _cctally_core.DB_PATH.unlink()
    elif case == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads a mode-000 file")
        pending.chmod(0)
    control = _cctally_db.inspect_pending_quarantine()
    assert control.kind == "pending_quarantine"
    assert (control.state, control.reason) == expected


def _seed_history(ns):
    """A current-epoch stats.db whose journal covers usage, cost, milestone
    and 5-hour rows (a pre-journal store, imported). Returns its rows.

    One `db rebuild` first: a rebuild also materializes the open 5-hour block
    of the newest snapshot, which the import does not (the projection edge
    `test_cutover._assert_blocks_converge` documents)."""
    import argparse
    import _cctally_core
    from tests.test_cutover import _build_legacy_install
    _build_legacy_install(ns)
    _cctally_core.open_db().close()
    imported = keyed_rows(_cctally_core.DB_PATH)
    assert all(imported.values()), imported
    assert ns["cmd_db_rebuild"](argparse.Namespace(db="stats", json=False)) == 0
    rows = keyed_rows(_cctally_core.DB_PATH)
    assert {**rows, "five_hour_blocks": None} == {
        **imported, "five_hour_blocks": None}
    return rows


def _unblock(capsys, *, as_json=True):
    """`cctally db unblock --db stats` in process: (exit, payload or stdout,
    stderr)."""
    import argparse
    import json
    import _cctally_db
    capsys.readouterr()
    rc = _cctally_db.cmd_db_unblock(argparse.Namespace(
        db="stats", json=as_json))
    out, err = capsys.readouterr()
    return rc, (json.loads(out) if as_json and out else out), err


def _tree():
    """Every file under the data directory with its bytes, except the lock
    files a command may create."""
    import _cctally_core
    root = _cctally_core.APP_DIR
    return {str(path.relative_to(root)): path.read_bytes()
            for path in sorted(root.rglob("*"))
            if path.is_file() and not path.name.endswith(".lock")}


def _move_family_to_incident(name="stats.db-20261222T000000Z"):
    """The old family moved into one quarantine incident."""
    import _cctally_core
    incident = _cctally_core.APP_DIR / "quarantine" / name
    incident.mkdir(parents=True, exist_ok=True)
    _cctally_core.DB_PATH.replace(incident / "stats.db")
    return incident


def _pending_for(incident, members):
    """A schema-valid pending record over ``members`` and ``incident``."""
    import json
    import _cctally_core
    import _cctally_db
    pending = _cctally_db._quarantine_pending_path(_cctally_core.DB_PATH)
    pending.write_text(json.dumps({
        "schemaVersion": 1, "originalPath": str(_cctally_core.DB_PATH),
        "incidentPath": str(incident), "members": members,
        "createdAtUtc": "2026-12-22T00:00:00Z"}))
    return pending


def _add_row_the_journal_lacks():
    import _cctally_core
    conn = sqlite3.connect(_cctally_core.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO weekly_cost_snapshots (captured_at_utc, "
            "week_start_date, week_end_date, cost_usd, source, mode) "
            "VALUES ('2026-01-05T09:00:00Z', '2026-01-01', '2026-01-08', "
            "99.0, 'cctally-range-cost', 'auto')")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("store", ["present"])
@pytest.mark.parametrize("evidence", ["marker"])
def test_the_printed_command_clears_the_block_and_keeps_every_row(
        ns, tmp_path, evidence, store):
    """#1220 T3 (failures: the command Doctor names drops rows, on its first
    run or when it is run again; it does not end the block): the command
    read from Doctor's own `db.stats.file` row, run twice, and then an
    ordinary report. Doctor is clean after it."""
    import json
    import re
    import shlex
    import subprocess
    import sys
    import _cctally_core
    from tests.test_cmd_doctor import CCTALLY, _cli_env, _doctor_json

    db = _cctally_core.DB_PATH
    _seed_history(ns)
    if store == "present":
        _add_row_the_journal_lacks()
    rows = keyed_rows(db)
    preserved = None
    if store != "present":
        if evidence == "marker":
            remove_stats_family()
        else:
            preserved = _move_family_to_incident()
    if store == "zero-byte":
        db.touch()
    if evidence == "marker":
        control = seed_dead_marker()
    elif evidence == "invalid":
        control = seed_invalid_pending()
    elif preserved is None:
        control = seed_unresumable_pending()
    else:
        control = _pending_for(preserved, ["stats.db-journal", "stats.db"])
    control_bytes = control.read_bytes()
    before = db.read_bytes() if store == "present" else None
    env = _cli_env(tmp_path)

    def run(*args):
        return subprocess.run([sys.executable, str(CCTALLY), *args], env=env,
                              capture_output=True, text=True, timeout=300)

    assert run("report").returncode == 3, "premise: the evidence blocks"
    row = _doctor_json(env)[1]["db.stats.file"]
    assert row["severity"] == "fail", row
    [printed] = re.findall(r"`([^`]+)`", row["remediation"])
    command = shlex.split(printed)
    assert command[:3] == ["cctally", "db", "unblock"]
    first = run(*command[1:], "--json")
    assert first.returncode == 0, first.stderr
    payload = json.loads(first.stdout)
    assert payload["schemaVersion"] == 1 and payload["db"] == "stats"
    assert payload["status"] == "unblocked"
    assert payload["rebuilt"] is (store != "present")
    kind = "repair_marker" if evidence == "marker" else "pending_quarantine"
    moved = {item["kind"]: pathlib.Path(item["path"])
             for item in payload["moved"]}
    assert set(moved) == {kind} | (
        {"family_member"} if store == "zero-byte" else set())
    assert moved[kind].read_bytes() == control_bytes
    assert moved[kind].parent == pathlib.Path(payload["evidenceDir"])
    assert payload["preservedCopy"] == (
        str(preserved / "stats.db") if preserved else None)
    assert payload["missingMembers"] == (
        ["stats.db-journal"] if evidence == "unresumable" else [])
    assert not control.exists() and not _stats_marker().exists()
    if before is not None:
        assert db.read_bytes() == before
    assert keyed_rows(db) == rows
    row = _doctor_json(env)[1]["db.stats.file"]
    assert row["severity"] == "ok", row

    published = db.read_bytes()
    second = run(*command[1:])
    assert second.returncode == 0, second.stderr
    assert "nothing is blocking stats.db" in second.stdout
    assert db.read_bytes() == published

    report = run("report")
    assert report.returncode == 0, report.stderr
    assert keyed_rows(db) == rows


def _orphan_wal(ns):
    """stats.db missing, a nonempty WAL still beside it, a dead marker."""
    import _cctally_core
    _seed_history(ns)
    _move_family_to_incident()
    pathlib.Path(f"{_cctally_core.DB_PATH}-wal").write_bytes(b"wal" * 40)
    seed_dead_marker()


@pytest.mark.parametrize("seed,step,present", [
        pytest.param(_orphan_wal, "cp ", True, id="orphan-wal-copy-back"),
        pytest.param(_orphan_wal, "mv ", True, id="orphan-wal-move-away"),
    ])
def test_a_refusal_changes_nothing_and_its_printed_step_ends_it(
        ns, tmp_path, capsys, seed, step, present):
    """#1220 T4 (failures: the only copy of the history is hidden behind an
    empty index; the printed instruction leads back to the same refusal)."""
    import subprocess
    import _cctally_core
    seed(ns)
    before = _tree()
    refusals = []
    for _run in range(2):
        rc, out, err = _unblock(capsys)
        assert (rc, out) == (3, "")
        assert _tree() == before
        refusals.append(err)
    assert refusals[0] == refusals[1]

    # Follow the printed step to the letter: every command line of that
    # verb, with the one placeholder replaced by a real folder.
    other = tmp_path / "another folder"
    other.mkdir()
    commands = [line.strip() for line in refusals[0].splitlines()
                if line.startswith("    ")]
    exact = [line for line in commands if line.startswith(step)
             and (step != "mv " or not line.startswith("mv -n "))]
    assert exact, commands
    for line in exact:
        subprocess.run(
            ["bash", "-c", line.replace("ANOTHER_FOLDER", f"'{other}'")],
            check=True)
    rc, payload, err = _unblock(capsys)
    assert rc == 0, err
    assert payload["status"] == "unblocked"
    assert (_cctally_core.DB_PATH.exists()) is present
    if present:
        assert all(keyed_rows(_cctally_core.DB_PATH).values())


def test_unblock_keeps_a_live_repair_and_an_unreadable_control(ns, capsys):
    """#1220 T4 (failure: `db unblock` takes the marker of a running
    `db repair`, or acts on evidence it could not read)."""
    _seed_history(ns)
    write_repair_owner(_stats_marker(), "live")
    before = _tree()
    rc, _out, err = _unblock(capsys)
    assert rc == 3 and "repair is in progress" in err
    assert _tree() == before
    _stats_marker().unlink()

    if os.geteuid() == 0:
        pytest.skip("root reads a mode-000 file")
    pending = seed_invalid_pending()
    pending.chmod(0)
    rc, _out, err = _unblock(capsys)
    assert rc == 3 and pending.name in err and "permissions" in err
    assert pending.exists()


def test_unblock_reports_a_held_maintenance_lock(ns, capsys, monkeypatch):
    """#1220 T4 (failure: the command waits without end behind a running
    maintenance command, or acts beside it)."""
    import _cctally_core
    import _cctally_db
    _seed_history(ns)
    marker = seed_dead_marker()
    monkeypatch.setattr(_cctally_db, "_STATS_UNBLOCK_WAIT_S", 0.05)
    with held_exclusive(_cctally_core.STATS_LOCK_MAINTENANCE_PATH):
        rc, _out, err = _unblock(capsys)
    assert rc == 3 and "stats.db.maintenance.lock" in err
    assert marker.exists()


@pytest.mark.parametrize("damaged", [True],
                         ids=["damaged-record"])
@pytest.mark.parametrize("main", ["source"])
def test_unblock_recovers_a_real_interrupted_quarantine(
        ns, capsys, monkeypatch, main, damaged):
    """#1220 T4 (failure: a quarantine that a full disk stopped, before or
    after the main file moved, loses rows or stays blocked)."""
    import _cctally_core
    import _cctally_db
    db = _cctally_core.DB_PATH
    rows = _seed_history(ns)
    real_replace, real_write = os.replace, _cctally_db._atomic_write_private_json

    def replace(source, target, **kwargs):
        if main == "source" and pathlib.Path(source) == db:
            raise OSError("disk full")
        return real_replace(source, target, **kwargs)

    def write(target, payload):
        if pathlib.Path(target).name == "manifest.json":
            raise OSError("disk full")
        return real_write(target, payload)

    with monkeypatch.context() as patch:
        patch.setattr(_cctally_db.os, "replace", replace)
        patch.setattr(_cctally_db, "_atomic_write_private_json", write)
        with pytest.raises(OSError, match="disk full"):
            _cctally_db._quarantine_db_family_strict(db)
    assert db.exists() is (main == "source")
    if damaged:
        _cctally_db._quarantine_pending_path(db).write_text("{")
    rc, payload, err = _unblock(capsys)
    assert rc == 0, err
    assert payload["rebuilt"] is (main == "incident")
    assert keyed_rows(db) == rows
    _cctally_core.open_db().close()
    assert keyed_rows(db) == rows


def test_unblock_rebuilds_a_missing_store_past_its_leftovers(ns, capsys):
    """#1220 T4 (failure: an empty journal or a stale `-shm` beside a missing
    stats.db makes the publication fail or attach to the rebuilt file)."""
    import _cctally_core
    db = _cctally_core.DB_PATH
    rows = _seed_history(ns)
    remove_stats_family()
    pathlib.Path(f"{db}-journal").touch()
    pathlib.Path(f"{db}-shm").write_bytes(b"shm" * 40)
    seed_dead_marker()
    rc, payload, err = _unblock(capsys)
    assert rc == 0, err
    assert payload["rebuilt"] is True
    assert sorted(pathlib.Path(item["path"]).name for item in payload["moved"]
                  if item["kind"] == "family_member") == [
        "stats.db-journal", "stats.db-shm"]
    assert keyed_rows(db) == rows
    _cctally_core.open_db().close()
    assert keyed_rows(db) == rows


def test_unblock_says_when_there_is_nothing_to_rebuild_from(ns, capsys):
    """#1220 T4 (failure: an empty start is reported as a recovery)."""
    import _cctally_core
    seed_dead_marker()
    rc, out, err = _unblock(capsys, as_json=False)
    assert rc == 0, err
    assert "the journal is empty" in out
    assert not _cctally_core.DB_PATH.exists()
    assert not _stats_marker().exists()


def _stop_after_moving(kind):
    """Interrupt `db unblock` right after it moved a file of ``kind``."""
    def patch_move(patch, stop):
        import _cctally_db
        real = _cctally_db._StatsUnblock.move

        def move(run, moved_kind, source):
            real(run, moved_kind, source)
            if moved_kind == kind:
                stop()
        patch.setattr(_cctally_db._StatsUnblock, "move", move)
    return patch_move


@pytest.mark.parametrize("seam", [
        _stop_after_moving("pending_quarantine"),
        ("_cctally_journal", "_stamp_replace_scratch"),
        ("_cctally_db", "_owner_record_removal_lock"),
    ], ids=["record-moved", "before-publication", "before-the-marker-clears"])
@pytest.mark.parametrize("error", [KeyboardInterrupt])
def test_an_interrupted_unblock_stays_blocked_and_the_next_run_finishes(
        ns, capsys, monkeypatch, seam, error):
    """#1220 T4 (failures: an ordinary open after a crash publishes an empty
    index over recoverable history, or takes the rebuilt stats.db for an old
    member and moves it away)."""
    import importlib
    import _cctally_core
    import _cctally_db
    rows = _seed_history(ns)
    incident = _move_family_to_incident()
    pathlib.Path(f"{_cctally_core.DB_PATH}-shm").write_bytes(b"shm" * 40)
    seed_dead_marker()
    _pending_for(incident, ["stats.db-journal", "stats.db"])

    def stop(*_args, **_kwargs):
        raise error("interrupted here")

    with monkeypatch.context() as patch:
        if callable(seam):
            seam(patch, stop)
        else:
            patch.setattr(importlib.import_module(seam[0]), seam[1], stop)
        if error is KeyboardInterrupt:
            with pytest.raises(KeyboardInterrupt):
                _unblock(capsys)
        else:
            rc, _out, err = _unblock(capsys)
            assert rc == 3 and "interrupted here" in err
    with pytest.raises(_cctally_db.StatsDbMaintenanceError):
        _cctally_core.open_db()
    rc, _payload, err = _unblock(capsys)
    assert rc == 0, err
    assert keyed_rows(_cctally_core.DB_PATH) == rows
    _cctally_core.open_db().close()
    assert keyed_rows(_cctally_core.DB_PATH) == rows


_UNBLOCK = "cctally db unblock --db stats"
def test_an_open_never_moves_part_of_a_record_it_cannot_finish(ns):
    """#1220 T5 (failure: the resume moves the first member, fails on the
    second and leaves the family split between two folders)."""
    import shutil
    import _cctally_core
    import _cctally_db
    db = _cctally_core.DB_PATH
    _seed_history(ns)
    pathlib.Path(f"{db}-shm").write_bytes(b"shm" * 40)
    incident = _cctally_core.APP_DIR / "quarantine" / "stats.db-20261222T000000Z"
    incident.mkdir(parents=True)
    shutil.copy(db, incident / "stats.db")
    _pending_for(incident, ["stats.db-shm", "stats.db"])
    before = _tree()
    with pytest.raises(_cctally_db.StatsDbMaintenanceError, match=_UNBLOCK):
        _cctally_core.open_db()
    assert _tree() == before


def _write_state():
    """What a refused command must leave as it was."""
    import _cctally_core
    return {name: data for name, data in _tree().items()
            if name.startswith(("journal", "quarantine", "stats.db"))
            and not name.startswith("journal/.")}, (
        _cctally_core.DB_PATH.exists())


@pytest.mark.parametrize("store", ["absent"])
@pytest.mark.parametrize("seed", [seed_dead_marker])
def test_no_command_builds_a_stats_db_beside_a_control(
        ns, capsys, seed, store):
    """#1220 T5 (failure: one of these commands creates or replaces stats.db
    while the old main file sits in the quarantine folder, after which the
    record can never resume; `db vacuum` rewrites it without a journal that
    was moved away; a correction appends to the journal first)."""
    import _cctally_db
    _seed_history(ns)
    if store == "absent":
        _move_family_to_incident()
    seed()
    before = _write_state()
    migration = f"stats.db:{_cctally_db._STATS_MIGRATIONS[-1].name}"
    commands = [
        ["db", "rebuild", "--db", "stats"],
        ["db", "rederive", "--family", "claude-usage", "--yes"],
        ["db", "journal-repair", "--violation", "0" * 64, "--yes"],
        ["db", "skip", migration],
    ]
    commands += ([["db", "unskip", migration],
                  ["db", "vacuum", "--db", "stats"]] if store == "present"
                 else [["db", "repair", "--db", "stats", "--yes"]])
    for argv in commands:
        capsys.readouterr()
        assert ns["main"](argv) == 3, argv
        assert _UNBLOCK in capsys.readouterr().err, argv
        assert _write_state() == before, argv
    import json
    for argv in commands[1:3]:
        assert ns["main"]([*argv, "--json"]) == 3, argv
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "failed", payload
        assert _UNBLOCK in payload["errors"][0], payload


@pytest.mark.parametrize("journal", ["partial"])
@pytest.mark.parametrize("mode", ["wal"])
def test_db_rebuild_keeps_a_store_from_before_the_journal(
        ns, capsys, mode, journal):
    """#1220 T5 (failure: `db rebuild` replaces a pre-journal store with what
    an absent or partial journal holds, and drops its history)."""
    import _cctally_core
    from tests.test_cutover import _build_legacy_install
    db = _cctally_core.DB_PATH
    _build_legacy_install(ns)
    if journal == "partial":
        _jr().append_record(
            _claude_obs(_jlib(), at="2026-01-04T09:00:00Z", pct=7.0))
    conn = sqlite3.connect(db)
    try:
        conn.execute(f"PRAGMA journal_mode={mode}")
        conn.execute("UPDATE weekly_cost_snapshots SET cost_usd = 13.5")
        conn.commit()
        rows = keyed_rows(db)
        assert ns["main"](["db", "rebuild", "--db", "stats"]) == 3
        assert "`cctally report`" in capsys.readouterr().err
        assert keyed_rows(db) == rows
    finally:
        conn.close()
    assert ns["main"](["report"]) == 0
    imported = keyed_rows(db)
    for table, kept in rows.items():
        assert all(row in imported[table] for row in kept), table
