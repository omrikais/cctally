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


def test_spanning_reset_batch_rebuild_matches_live(ns, tmp_path):
    # A batch spanning an auto-detected same-week ≥25pp credit consumed in ONE
    # opportunistic cycle — the snapshot_accept decision-replay guarantees the
    # rebuild's logical dump matches live (spec §10 spanning-reset requirement).
    jr, J = _jr(), _jlib()
    jr.append_record(_claude_obs(J, at="2026-01-04T09:00:00Z", pct=40.0))
    jr.append_record(_claude_obs(J, at="2026-01-04T11:00:00Z", pct=10.0))
    jr.append_record(_claude_obs(J, at="2026-01-04T12:00:00Z", pct=12.0))
    res = jr.run_stats_ingest(mode="opportunistic")
    assert res.ran is True
    _assert_converges(ns, jr, tmp_path)


def test_rebuild_fires_zero_alerts_and_cursor_at_high_water(ns, tmp_path, monkeypatch):
    jr, J = _jr(), _jlib()
    dispatched = []
    monkeypatch.setitem(ns, "_dispatch_alert_notification",
                        lambda p, **k: dispatched.append(p))
    monkeypatch.setitem(
        ns, "load_config",
        lambda *a, **k: {"alerts": {"enabled": True, "weekly_thresholds": [5]}})
    jr.append_record(_claude_obs(J, at="2026-01-04T09:00:00Z", pct=5.0))
    jr.run_stats_ingest(mode="authoritative")
    dispatched.clear()

    rb, res = _rebuild_into(jr, tmp_path)
    try:
        assert dispatched == [], "rebuild must never dispatch an alert"
        # Post-rebuild the cursor equals the journal high-water: the next ingest
        # is a no-op over the already-folded lines.
        hw = jr.journal_high_water()
        cur = jr._read_cursor(rb)
        assert cur == hw, f"cursor {cur} != high-water {hw}"
    finally:
        rb.close()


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


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (
            "DROP TABLE quota_projection_state",
            "table contract mismatch",
        ),
        (
            "DROP INDEX idx_quota_blocks_active",
            "index contract mismatch",
        ),
        (
            "ALTER TABLE quota_projection_state "
            "RENAME COLUMN physical_signature TO physical_signature_broken",
            "schema definition mismatch",
        ),
        (
            "PRAGMA user_version = 1000",
            "has epoch 1000",
        ),
    ],
)
def test_rebuild_validator_rejects_each_publication_contract_clause(
    ns, tmp_path, mutation, message
):
    """#388: schema names, indexes, definitions, and epoch are real gates."""
    jr = _jr()
    import _cctally_core

    scratch = tmp_path / "validator.db"
    conn = _cctally_core.open_db(_target_path=str(scratch))
    try:
        conn.execute(mutation)
        conn.commit()
        with pytest.raises(jr.JournalError, match=message):
            jr._validate_rebuilt_stats_index(conn, None)
    finally:
        conn.close()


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


def test_live_rebuild_fsyncs_quarantine_entry_in_app_dir(
    ns, tmp_path, monkeypatch
):
    """#388: the quarantine root entry is durable before old sidecar removal."""
    jr, J = _jr(), _jlib()
    import _cctally_core

    _seed_one_snapshot(jr, J)
    real_fsync_dir = jr._fsync_dir
    fsynced = []

    def record_fsync(path):
        fsynced.append(pathlib.Path(path))
        return real_fsync_dir(path)

    monkeypatch.setattr(jr, "_fsync_dir", record_fsync)
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    assert _cctally_core.APP_DIR in fsynced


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


def test_suppression_replay_rebuild_matches(ns, tmp_path):
    # A record-credit op whose credit suppressed a stale-replica snapshot rebuilds
    # to the same post-suppression state (Design B event+effects replay).
    jr, J = _jr(), _jlib()
    import _cctally_core
    conn = _cctally_core.open_db()
    try:
        conn.execute(
            "INSERT INTO weekly_usage_snapshots "
            "(captured_at_utc, week_start_date, week_end_date, week_start_at, "
            " week_end_at, weekly_percent, source, payload_json, journal_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("2026-01-04T09:00:03Z", "2026-01-01", "2026-01-08",
             "2026-01-01T00:00:00+00:00", "2026-01-07T23:59:59+00:00", 60.0,
             "test", "{}", "sa:pre"),
        )
        conn.commit()
    finally:
        conn.close()
    plan = {
        "week_start_date": "2026-01-01",
        "week_start_at": "2026-01-01T00:00:00+00:00",
        "week_end_at": "2026-01-07T23:59:59+00:00",
        "cur_end_canon": "2026-01-07T23:59:59+00:00",
        "from_pct": 60.0, "from_source": "hwm", "to_pct": 40.0,
        "effective_iso": "2026-01-04T09:00:00+00:00",
        "captured_iso": "2026-01-04T09:00:05Z",
    }
    op = J.make_op(at="2026-01-04T09:00:05Z", src="record-credit", payload={
        "kind": "weekly_credit_floor", "week_start_date": "2026-01-01",
        "effective_at_utc": "2026-01-04T09:00:00+00:00",
        "observed_pre_credit_pct": 60.0, "applied_at_utc": "2026-01-04T09:00:05Z",
        "plan": plan, "five_hour": [None, None, None], "forced": False,
    })
    jr.append_record(op)
    jr.run_stats_ingest(mode="authoritative")
    _assert_converges(ns, jr, tmp_path)


def test_rebuild_rematerializes_quota_cache_from_journal(ns, tmp_path):
    # Codex quota obs are the durable source (rollout JSONL evaporates). A rebuild
    # re-materializes cache.db quota_window_snapshots from the journal obs.
    jr, J = _jr(), _jlib()
    import _cctally_core
    _cctally_core.open_db().close()  # create cache.db path via a first open
    # Ensure cache.db exists with the quota_window_snapshots table.
    import _cctally_cache
    cache = _cctally_cache.open_cache_db()
    cache.close()

    payload = {
        "kind": "quota_window_snapshot", "source": "codex",
        "source_root_key": "root-a", "source_path": "/x/rollout.jsonl",
        "line_offset": 10, "captured_at_utc": "2026-01-04T09:00:00Z",
        "observed_slot": "primary", "logical_limit_key": "5h", "limit_id": "L1",
        "limit_name": "5h", "window_minutes": 300, "used_percent": 42.0,
        "resets_at_utc": "2026-01-04T14:00:00Z", "plan_type": "pro",
        "individual_limit_json": None, "reached_type": None,
        "observed_model": "gpt-5",
    }
    jr.append_record(J.make_obs(at="2026-01-04T09:00:00Z", src="hook-tick",
                                provider="codex", payload=payload))
    # Wipe cache quota rows to prove the rebuild re-materializes them.
    cache = _cctally_cache.open_cache_db()
    try:
        cache.execute("DELETE FROM quota_window_snapshots")
        cache.commit()
    finally:
        cache.close()
    jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"),
        target_path=str(tmp_path / "rb.db"),
    )
    cache = _cctally_cache.open_cache_db()
    try:
        n = cache.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots "
            "WHERE source_root_key = 'root-a'").fetchone()[0]
    finally:
        cache.close()
    assert n == 1, "rebuild must re-materialize cache quota_window_snapshots"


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

def _publication_identity(path):
    """The destination's publication stamp rows and its durable selector
    generation identity, read on a fresh read-only connection."""
    jr = _jr()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        stamp = [tuple(r) for r in conn.execute(
            "SELECT record_path, stamped_at_utc FROM stats_publication_stamp")]
        state = jr._read_selector_state(conn)
    finally:
        conn.close()
    return stamp, (state.generation_record_path, state.generation_stamped_at_utc)


def _publish_by(mode, no_spawn):
    """Republish the live index through one publication mechanism."""
    jr = _jr()
    import _cctally_core
    import _cctally_db
    import _cctally_store as st
    if mode == "corruption_heal":
        with open(_cctally_core.DB_PATH, "r+b") as f:
            f.write(b"not a database " * 200)
        with pytest.raises(_cctally_db.StatsHealDeferred):
            _cctally_core.open_db()
        assert st.cmd_stats_corruption_heal_internal(types.SimpleNamespace()) == 0
        return
    if mode == "missing_destination":
        for suffix in ("", "-journal", "-wal", "-shm"):
            stale = pathlib.Path(str(_cctally_core.DB_PATH) + suffix)
            if stale.exists():
                stale.unlink()
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="db-rebuild"))


def _count_selections(monkeypatch):
    jr = _jr()
    counts = {"incremental_none": 0, "incremental_ok": 0,
              "generation_mismatch": 0, "full_selection": 0}
    real_inc = jr._incremental_selection
    real_gen = jr._selector_generation_matches
    real_full = jr._full_effective_selection

    def incremental(*a, **k):
        result = real_inc(*a, **k)
        counts["incremental_none" if result is None else "incremental_ok"] += 1
        return result

    def generation(*a, **k):
        result = real_gen(*a, **k)
        if not result:
            counts["generation_mismatch"] += 1
        return result

    def full(*a, **k):
        counts["full_selection"] += 1
        return real_full(*a, **k)

    monkeypatch.setattr(jr, "_incremental_selection", incremental)
    monkeypatch.setattr(jr, "_selector_generation_matches", generation)
    monkeypatch.setattr(jr, "_full_effective_selection", full)
    return counts


@pytest.mark.parametrize(
    "mode", ["in_place", "corruption_heal", "missing_destination"])
def test_a_replace_publication_keeps_the_incremental_selector_advancing(
    ns, tmp_path, monkeypatch, no_spawn, mode,
):
    """#949. Detects a replace publication (the corruption heal, or a rebuild
    onto a missing stats.db) installing an index with no publication stamp and
    no selector generation identity. Every later ingest then fails the
    generation check, the durable selector stops advancing, a correction-bearing
    pass would read the whole journal prefix, and the next rebuild reports
    `selectorDesynchronized` with the bytes ingested since the replace.
    `in_place` is the control: that mechanism already stamped both."""
    jr, J = _jr(), _jlib()
    import _cctally_core
    jr.append_record(_claude_obs(J, at="2026-01-04T09:00:00Z", pct=5.0))
    jr.run_stats_ingest(mode="authoritative")
    jr.append_record(_claude_obs(J, at="2026-01-04T10:00:00Z", pct=6.0))
    jr.run_stats_ingest(mode="authoritative")

    _publish_by(mode, no_spawn)

    stamp, generation = _publication_identity(_cctally_core.DB_PATH)
    assert len(stamp) == 1, f"{mode}: the publication must stamp the index"
    assert generation == stamp[0], (
        f"{mode}: the selector generation identity must equal the stamp")

    counts = _count_selections(monkeypatch)
    for i in range(3):
        jr.append_record(_claude_obs(
            J, at=f"2026-01-05T{10 + i:02d}:00:00Z", pct=7.0 + i))
        jr.run_stats_ingest(mode="authoritative")
    assert counts["generation_mismatch"] == 0, (mode, counts)
    assert counts["incremental_none"] == 0, (mode, counts)
    assert counts["incremental_ok"] >= 3, (mode, counts)
    assert counts["full_selection"] == 0, (mode, counts)

    # The ingested state still equals a clean rebuild of the same journal.
    _assert_converges(ns, jr, tmp_path)

    result = jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="db-rebuild"))
    assert result.selector_desynchronized is None, (
        f"{mode}: {result.selector_desynchronized}")


def _readable_but_quick_check_corrupt(core):
    """Damage one index B-tree page: the file opens, `quick_check` does not.

    This is the population the architecture exists to serve — 26 of the 87
    quarantined production indexes opened without raising — so the probe the
    worker runs has to be the one the DETECTION established.
    """
    name = "s3_task10_probe_index"
    conn = core.open_db()
    try:
        conn.execute(
            f"CREATE INDEX {name} ON weekly_usage_snapshots("
            "week_start_at, week_end_at, week_start_date, captured_at_utc)"
        )
        conn.commit()
        root_page = int(
            conn.execute(
                "SELECT rootpage FROM sqlite_schema WHERE name = ?", (name,),
            ).fetchone()[0]
        )
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    finally:
        conn.close()
    with pathlib.Path(core.DB_PATH).open("r+b", buffering=0) as handle:
        handle.seek((root_page - 1) * page_size)
        handle.write(b"\x00")
    return name


def test_worker_runs_the_integrity_probe_for_a_post_query_detection(
    ns, tmp_path, no_spawn,
):
    """A readable-but-`quick_check`-corrupt index must not be declined.

    The cheap readability probe answers "ok" on exactly this shape, so a worker
    that always used it would exit without replacing the population this
    architecture exists to serve.
    """
    jr, J = _jr(), _jlib()
    import _cctally_core
    import _cctally_db
    import _cctally_store as st
    import types as _types
    _seed_one_snapshot(jr, J)
    index_name = _readable_but_quick_check_corrupt(_cctally_core)

    assert st._probe_stats_ok(_cctally_core.DB_PATH) is True, (
        "this fixture is only meaningful while the cheap probe still passes"
    )
    assert st._probe_stats_integrity_ok(_cctally_core.DB_PATH) is False

    with pytest.raises(_cctally_db.StatsHealDeferred):
        st.HEAL_HOOK(
            "stats",
            sqlite3.DatabaseError("database disk image is malformed"),
            post_query=True,
        )
    assert st._read_stats_heal_request()["probeKind"] == (
        st._STATS_HEAL_PROBE_INTEGRITY
    )

    assert st.cmd_stats_corruption_heal_internal(_types.SimpleNamespace()) == 0
    conn = _cctally_core.open_db()
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = ?", (index_name,),
        ).fetchone() is None, "the worker declined the readable-but-corrupt index"
    finally:
        conn.close()


def test_worker_rechecks_the_journal_high_water_under_its_own_lock(
    ns, tmp_path, no_spawn,
):
    """`rebuild_stats_index` accepts a None high-water and would build EMPTY.

    The hook checked the guard before spawning; the worker runs later, so it
    re-checks under the lock rather than rebuilding a pre-cutover index to
    nothing.
    """
    import shutil
    jr, J = _jr(), _jlib()
    import _cctally_core
    import _cctally_db
    import _cctally_store as st
    import types as _types
    _seed_one_snapshot(jr, J)
    with open(_cctally_core.DB_PATH, "r+b") as f:
        f.write(b"not a database " * 200)
    with pytest.raises(_cctally_db.StatsHealDeferred):
        _cctally_core.open_db()

    shutil.rmtree(_cctally_core.APP_DIR / "journal")
    assert st.cmd_stats_corruption_heal_internal(_types.SimpleNamespace()) == 0

    qdir = _cctally_core.APP_DIR / "quarantine"
    assert not qdir.exists(), (
        "a vanished journal must not authorize a rebuild-to-empty"
    )
    log = (_cctally_core.LOG_DIR / "stats-corruption-heal.log").read_text()
    assert "result=declined-no-journal" in log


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


def test_hook_spawn_failure_clears_admission_for_immediate_retry(
    ns, tmp_path, monkeypatch,
):
    """A failed detached spawn must not suppress the next eligible owner."""
    jr, J = _jr(), _jlib()
    import _cctally_core
    import _cctally_db
    import _cctally_store as st
    import _cctally_update

    _seed_one_snapshot(jr, J)
    with open(_cctally_core.DB_PATH, "r+b") as handle:
        handle.write(b"not a database " * 200)
    def fail_after_coalescer(_command):
        status, elected = st._reserve_stats_corruption_heal(
            {"healId": "spawn-race-loser", "probeKind": "readability"}
        )
        assert status == "pending"
        assert elected["coalescedDetections"] == 1
        return None

    monkeypatch.setattr(_cctally_update, "_spawn_detached_with_pid",
                        lambda command, **_kw: fail_after_coalescer(command))
    with pytest.raises(_cctally_db.StatsHealDeferred) as failed:
        _cctally_core.open_db()
    assert failed.value.outcome == "failed"
    assert st._read_stats_heal_request() is None
    first = st.read_stats_heal_events()
    assert len(first) == 1 and first[0]["outcome"] == "spawn-failed"
    assert first[0]["coalescedDetections"] == 1

    monkeypatch.setattr(_cctally_update, "_spawn_detached_with_pid",
                        lambda _command, **_kw: os.getpid())
    with pytest.raises(_cctally_db.StatsHealDeferred) as retried:
        _cctally_core.open_db()
    assert retried.value.outcome == "spawned"
    assert st._read_stats_heal_request()["healId"] == retried.value.heal_id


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
    started = time.monotonic()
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
    assert time.monotonic() - started < 1.0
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


def test_heal_admission_refreshes_while_a_long_worker_holds_its_flock(
    ns, tmp_path, no_spawn,
):
    """A real rebuild outliving the marker TTL must not spawn a duplicate.

    #1012: the running worker is identified by its records, not by probing
    its flock."""
    import _cctally_store as st
    import _cctally_core
    from test_997_worker_lifecycle import _SyntheticOwner

    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    marker = st._stats_heal_marker_path()
    assert st.reserve_stats_corruption_heal({"healId": "held"}) == "reserved"
    stale = time.time() - st._STATS_HEAL_RETRY_SECONDS - 1
    os.utime(marker, (stale, stale))
    with _SyntheticOwner("heal"):
        assert st.defer_stats_corruption_heal({"healId": "z"}) == "pending"
    assert no_spawn == []
    assert time.time() - marker.stat().st_mtime < 5
    assert st._read_stats_heal_request()["healId"] == "held"
    assert st._read_stats_heal_request()["coalescedDetections"] == 1


def _age_heal_marker(st):
    stale = time.time() - st._STATS_HEAL_RETRY_SECONDS - 1
    os.utime(st._stats_heal_marker_path(), (stale, stale))


@pytest.mark.parametrize("identity,owner_end", [
    ("null-birth", "finalized"),
    ("identity-timeout", "finalized"),
    ("null-birth", "failed"),
])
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


def test_a_retry_elected_detection_reports_request_a(ns, tmp_path, no_spawn):
    """#1012 C2 (F9). Detects the auto-heal hook naming the new detection's
    healId on a `retry-elected` admission: the user would be told of a heal
    that no worker runs or finalizes, while request A is the one kept. The
    deferral it raises names A."""
    jr, J = _jr(), _jlib()
    import _cctally_db
    import _cctally_store as st
    from test_997_worker_lifecycle import _SyntheticOwner

    _seed_one_snapshot(jr, J)
    assert st._reserve_stats_corruption_heal(
        {"healId": "A", "probeKind": "readability"})[0] == "reserved"
    owner = _SyntheticOwner("heal", birth=None).start()
    try:
        _age_heal_marker(st)
        with pytest.raises(_cctally_db.StatsHealDeferred) as raised:
            st._stats_heal_hook(
                "stats", sqlite3.DatabaseError("file is not a database"))
        assert raised.value.heal_id == "A"
        assert raised.value.outcome == "spawned"
        assert no_spawn == [st.STATS_CORRUPTION_HEAL_COMMAND]
        assert st._read_stats_heal_request()["healId"] == "A"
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


def test_deferred_heal_worker_flock_prevents_a_concurrent_rebuild(
    ns, tmp_path, no_spawn, monkeypatch,
):
    """A heal worker started while another heal worker runs never enters
    the heal (#1012: it loses the claim and records `busy` against the
    running owner)."""
    import types as _types
    import _cctally_store as st
    import _cctally_core
    from test_997_worker_lifecycle import _SyntheticOwner, _in_thread

    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    st._stats_heal_marker_path().write_text('{"healId": "held"}')
    monkeypatch.setattr(
        st,
        "_run_stats_corruption_heal",
        lambda _request: pytest.fail("a duplicate worker entered the heal"),
    )
    with _SyntheticOwner("heal"):
        assert _in_thread(_types.SimpleNamespace(st=st), "heal",
                          "duplicate heal worker") == 0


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


def test_the_worker_declines_a_readable_index_under_its_own_lock(
    ns, tmp_path, no_spawn,
):
    """F4, second point, and it is DISJOINT from the hook's.

    The hook judged an integrity probe taken at detection; the worker judges
    the file under a lock the hook never held. A sibling that republished in
    between must not be replaced again.
    """
    import types as _types
    jr, J = _jr(), _jlib()
    import _cctally_core
    import _cctally_store as st
    _seed_one_snapshot(jr, J)

    st._cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    request = {
        "schemaVersion": 1,
        "healId": "readable-under-lock",
        "detectedAtUtc": _cctally_core.now_utc_iso(),
        "probeKind": st._STATS_HEAL_PROBE_READABILITY,
        "triggerError": "database disk image is malformed",
    }
    st.append_stats_heal_event(st.build_stats_heal_event(request, "confirmed"))
    import _cctally_db
    _cctally_db._atomic_write_private_json(
        st._stats_heal_marker_path(), request
    )

    assert st.cmd_stats_corruption_heal_internal(_types.SimpleNamespace()) == 0
    assert not (_cctally_core.APP_DIR / "quarantine").exists(), (
        "a re-probe that finds the index readable must not replace it"
    )
    log = (_cctally_core.LOG_DIR / "stats-corruption-heal.log").read_text()
    assert "result=declined-readable" in log
    events = st.read_stats_heal_events()
    assert [e["healId"] for e in events] == ["readable-under-lock"]
    assert events[0]["outcome"] == "declined-readable"
    assert events[0]["incidentPath"] is None


def test_the_ring_records_the_detection_and_the_worker_updates_its_entry(
    ns, tmp_path, no_spawn,
):
    """One occurrence event carries admission, coalescing and worker outcome."""
    import types as _types
    jr, J = _jr(), _jlib()
    import _cctally_core
    import _cctally_db
    import _cctally_store as st
    _seed_one_snapshot(jr, J)
    with open(_cctally_core.DB_PATH, "r+b") as f:
        f.write(b"not a database " * 200)

    with pytest.raises(_cctally_db.StatsHealDeferred) as deferred:
        _cctally_core.open_db()
    heal_id = deferred.value.heal_id

    events = st.read_stats_heal_events()
    assert [e["healId"] for e in events] == [heal_id]
    detected = events[0]
    assert detected["outcome"] == "admitted"
    assert detected["disposition"] == "pending-classification"
    assert detected["forensicsPath"] is None
    assert deferred.value.forensics_path is None
    assert detected["incidentPath"] is None, (
        "preservation has not allocated an incident directory at detection"
    )
    assert detected["changed"] == "unknown"
    assert detected["coalescedDetections"] == 0

    # A second detection increments the elected event rather than creating a
    # second incident-shaped ring entry.
    with pytest.raises(_cctally_db.StatsHealDeferred) as coalesced:
        _cctally_core.open_db()
    assert coalesced.value.outcome == "pending"
    events = st.read_stats_heal_events()
    assert len(events) == 1
    assert events[0]["coalescedDetections"] == 1

    assert st.cmd_stats_corruption_heal_internal(_types.SimpleNamespace()) == 0

    events = {e["healId"]: e for e in st.read_stats_heal_events()}
    assert events[heal_id]["outcome"] == "rebuilt"
    assert events[heal_id]["incidentPath"] is not None
    assert pathlib.Path(events[heal_id]["incidentPath"]).is_dir()
    assert events[heal_id]["publicationMechanism"] == "replace"
    assert events[heal_id]["changed"] == "unknown", (
        "`conflicts` and `protocol_violations` mean replay ambiguity, not a "
        "comparison against the index that was replaced"
    )
    assert events[heal_id]["conflicts"] == 0
    assert events[heal_id]["protocolViolations"] == 0
    assert events[heal_id]["coalescedDetections"] == 1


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


def test_the_detection_message_names_the_id_and_worker_owned_forensics(
    ns, tmp_path, no_spawn, capsys,
):
    """Admission names the owner; forensics and incident follow in the worker."""
    jr, J = _jr(), _jlib()
    import _cctally_core
    import _cctally_db
    import _cctally_store as st
    _seed_one_snapshot(jr, J)
    with open(_cctally_core.DB_PATH, "r+b") as f:
        f.write(b"not a database " * 200)

    with pytest.raises(_cctally_db.StatsHealDeferred) as deferred:
        _cctally_core.open_db()
    err = capsys.readouterr().err

    assert deferred.value.heal_id in err
    assert deferred.value.forensics_path is None
    assert "Forensics will be captured by that owner" in err
    assert "quarantine/" not in err, (
        "no incident directory exists at detection time"
    )
    assert "background" in err


def test_recurrence_escalates_by_reporting_and_never_halts_the_heal(
    ns, tmp_path, no_spawn, capsys,
):
    """Escalation is report-only: no halt, and no throttle beyond admission's
    existing retry interval."""
    import _cctally_core
    import _cctally_db
    import _cctally_store as st
    jr, J = _jr(), _jlib()
    _seed_one_snapshot(jr, J)

    for i in range(st._STATS_HEAL_RECURRENCE_THRESHOLD):
        st.append_stats_heal_event(
            st.build_stats_heal_event({"healId": f"prior-{i}"}, "confirmed")
        )
    assert st.stats_heal_recurrence() >= st._STATS_HEAL_RECURRENCE_THRESHOLD

    with open(_cctally_core.DB_PATH, "r+b") as f:
        f.write(b"not a database " * 200)
    with pytest.raises(_cctally_db.StatsHealDeferred) as deferred:
        _cctally_core.open_db()

    err = capsys.readouterr().err
    assert "recurring" in err
    assert deferred.value.outcome == "spawned", (
        "escalation must not halt or throttle the heal"
    )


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
    [
        ("prod", "prod-refused"),
        ("maintenance", "maintenance-busy"),
        ("ingest", "ingest-busy"),
        ("persist", "request-persist-failed"),
    ],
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


@pytest.mark.parametrize(
    ("outcome", "retryable"),
    [
        ("maintenance-busy", True),
        ("ingest-busy", True),
        ("prod-refused", False),
        ("request-persist-failed", False),
    ],
)
def test_worker_fail_closed_marker_lifecycle(
    ns, tmp_path, monkeypatch, outcome, retryable,
):
    """Busy owners retain admission; terminal declines release it."""
    import types as _types
    import _cctally_store as st

    request = {"healId": "negative-owner", "probeKind": "readability"}
    assert st.reserve_stats_corruption_heal(request) == "reserved"
    monkeypatch.setattr(st, "_run_stats_corruption_heal", lambda _r: outcome)

    assert st.cmd_stats_corruption_heal_internal(_types.SimpleNamespace()) == 0
    assert (st._read_stats_heal_request() is not None) is retryable
    event = st.read_stats_heal_events()[0]
    if retryable:
        assert event["outcome"] == "admitted"
    else:
        assert event["outcome"] == outcome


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


def _corrupt_selector_with_foreign_model_page(ns, tmp_path):
    """Reproduce the observed selector -> model-page signature, not its cause.

    Production exposed 45 ``journal_selector_state`` rows whose first nine
    values were the corresponding ``five_hour_block_models`` values.  Valid
    SQL through the selector schema cannot create that shape.  This fixture
    uses ``writable_schema`` solely to make the two table definitions resolve
    to the same B-tree root, which deterministically reproduces the observable
    signature and an integrity failure without pretending to know which
    low-level mechanism substituted the production page.
    """
    jr, J = _jr(), _jlib()
    import _cctally_core

    _seed_one_snapshot(jr, J)
    conn = sqlite3.connect(str(_cctally_core.DB_PATH))
    try:
        conn.executemany(
            "INSERT INTO five_hour_block_models ("
            "block_id, five_hour_window_key, model, input_tokens, "
            "output_tokens, cache_create_tokens, cache_read_tokens, cost_usd, "
            "entry_count, account_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (445 + i, 10_000 + i, f"foreign-model-{i:02d}", i + 1,
                 i + 2, i + 3, i + 4, float(i) / 10.0, i + 5,
                 "unattributed")
                for i in range(45)
            ],
        )
        model_root = int(conn.execute(
            "SELECT rootpage FROM sqlite_schema "
            "WHERE type = 'table' AND name = 'five_hour_block_models'"
        ).fetchone()[0])
        schema_version = int(conn.execute("PRAGMA schema_version").fetchone()[0])
        conn.execute("PRAGMA writable_schema = ON")
        conn.execute(
            "UPDATE sqlite_schema SET rootpage = ? "
            "WHERE type = 'table' AND name = 'journal_selector_state'",
            (model_root,),
        )
        conn.execute(f"PRAGMA schema_version = {schema_version + 1}")
        conn.commit()
    finally:
        conn.close()

    probe = sqlite3.connect(str(_cctally_core.DB_PATH))
    try:
        selector_rows = probe.execute(
            "SELECT id, generation_record_path, generation_stamped_at_utc, "
            "covered_segment, covered_offset, next_sequence, selector_version, "
            "cutover_seen, cutover_account_key FROM journal_selector_state "
            "ORDER BY id"
        ).fetchall()
        model_rows = probe.execute(
            "SELECT id, block_id, five_hour_window_key, model, input_tokens, "
            "output_tokens, cache_create_tokens, cache_read_tokens, cost_usd "
            "FROM five_hour_block_models ORDER BY id"
        ).fetchall()
        assert len(selector_rows) == 45
        assert selector_rows == model_rows
        assert probe.execute("PRAGMA quick_check").fetchall() != [("ok",)]
    finally:
        probe.close()
    return _cctally_core


def _shared_maintenance_holder(bin_dir, home_dir, data_dir, ready, release):
    """Hold maintenance SHARED in a real process until the parent releases it."""
    import fcntl as _fcntl
    import os as _os

    _load_cctally_in_child(bin_dir, home_dir, data_dir)
    import _cctally_core

    fd = _os.open(
        str(_cctally_core.STATS_LOCK_MAINTENANCE_PATH),
        _os.O_RDWR | _os.O_CREAT,
        0o600,
    )
    _fcntl.flock(fd, _fcntl.LOCK_SH)
    ready.set()
    try:
        release.wait(30)
    finally:
        _fcntl.flock(fd, _fcntl.LOCK_UN)
        _os.close(fd)


def _heal_without_spawning_worker(bin_dir, home_dir, data_dir, q, ready, begin):
    """Run the real detector but record, rather than launch, its worker.

    `ready` and `begin` exist so the parent's ceiling bounds admission alone.
    The spawn and the `_load_cctally_in_child` import are paid before `ready`
    is set; the parent reads its clock only once every child has signalled, so
    neither cost lies inside the measured span.
    """
    import sqlite3 as _sqlite3

    try:
        _load_cctally_in_child(bin_dir, home_dir, data_dir)
        import _cctally_store
        import _cctally_update

        _cctally_update._spawn_detached = lambda _command: True
        _cctally_update._spawn_detached_with_pid = (
            lambda _command, **_kw: os.getpid())
        ready.set()
        # A barrier rather than a duration: the parent sets `begin` as soon as
        # every child is ready, so the argument is a liveness backstop and not
        # a period this child is expected to spend.
        begin.wait(PRESENCE_BACKSTOP_SECONDS)
        try:
            outcome = _cctally_store.HEAL_HOOK(
                "stats",
                _sqlite3.DatabaseError("database disk image is malformed"),
                post_query=True,
            )
            q.put(("returned", repr(outcome)))
        except BaseException as exc:  # noqa: BLE001 - deferral is the result
            q.put(("raised", type(exc).__name__, getattr(exc, "outcome", None)))
    except BaseException as exc:  # pragma: no cover
        q.put(("ERR", f"{type(exc).__name__}:{exc}"))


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


def test_foreign_page_storm_admits_once_before_shared_maintenance_drains(
    ns, tmp_path,
):
    """#530 RED: election must precede every maintenance-exclusive wait.

    Three independent detectors meet the production-shaped foreign-page
    corruption while another process holds maintenance SHARED.  The admitted
    request must exist while that hold is still live, within a bound far below
    the old five-second detector timeout, and all callers must return through
    one spawned plus two coalesced deferrals.
    """
    core = _corrupt_selector_with_foreign_model_page(ns, tmp_path)
    ctx = mp.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    holder = ctx.Process(
        target=_shared_maintenance_holder,
        args=(_BIN_DIR, os.environ["HOME"], str(core.APP_DIR), ready, release),
    )
    holder.start()
    assert ready.wait(20), "the shared maintenance holder never became ready"

    q = ctx.Queue()
    begin = ctx.Event()
    detector_ready = [ctx.Event() for _ in range(3)]
    detectors = [
        ctx.Process(
            target=_heal_without_spawning_worker,
            args=(_BIN_DIR, os.environ["HOME"], str(core.APP_DIR), q,
                  detector_ready[index], begin),
        )
        for index in range(3)
    ]
    for detector in detectors:
        detector.start()
    # ONE budget for all three waits, not one budget each. Three sequential
    # `PRESENCE_BACKSTOP_SECONDS` waits are ninety seconds in a test that
    # already spends up to twenty on `ready.wait(20)` and thirty on the marker
    # deadline, under a 120-second pytest cap: a detector that never signals
    # gets the worker killed before this assertion can say which one it was.
    barrier_deadline = time.monotonic() + PRESENCE_BACKSTOP_SECONDS
    for index, signal in enumerate(detector_ready):
        assert signal.wait(remaining(barrier_deadline)), (
            f"detector {index} never finished loading cctally, so the "
            f"admission clock cannot start")
    # Every child has paid its spawn and import cost, so from here the only
    # work inside the measured span is the admission itself.
    started = time.monotonic()
    begin.set()
    marker = core.APP_DIR / "stats-corruption-heal.pending"
    deadline = started + PRESENCE_BACKSTOP_SECONDS
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    admission_elapsed = time.monotonic() - started
    admitted_while_contended = marker.exists()

    results = []
    if admitted_while_contended:
        results = [q.get(timeout=20) for _ in detectors]
    release.set()
    for detector in detectors:
        # timing-budget: this detector child has exited now that `release` is set
        detector.join(timeout=PRESENCE_BACKSTOP_SECONDS)
        if detector.is_alive():
            detector.terminate()
            detector.join(timeout=10)
    # timing-budget: the lock-holding child has exited now that `release` is set
    holder.join(timeout=PRESENCE_BACKSTOP_SECONDS)
    if holder.is_alive():
        holder.terminate()
        holder.join(timeout=10)

    assert admitted_while_contended, (
        "no durable heal request was admitted while maintenance stayed shared; "
        "detectors are still waiting on the old pre-admission five-second path"
    )
    assert admission_elapsed < 5.0
    assert all(result[0] == "raised" for result in results), results
    assert sorted(result[2] for result in results) == [
        "pending", "pending", "spawned",
    ]
    import _cctally_store as st
    events = st.read_stats_heal_events()
    assert len(events) == 1, events
    assert events[0]["coalescedDetections"] == 2


def test_the_contended_admission_is_timed_from_a_ready_barrier():
    """The ceiling must bound admission, not three process spawns.

    `started` was taken before `detector.start()`, so a 5-second ceiling
    written as a fail-fast claim about admission actually bounded three spawn
    calls, three module imports in the children, and everything after them. The
    barrier is what makes the recorded rationale true: the children pay the
    spawn and import cost BEFORE the clock is read, and only the admission runs
    inside the measured span.

    The span has two ends and this test asserts BOTH. Proving only that every
    spawn precedes the clock read left the closing end unpinned: moving
    `admission_elapsed` back below the queue reads and the joins would restore
    the exact defect this barrier removed, and a test that checks only the
    opening end would stay green through it.
    """
    import inspect
    source = inspect.getsource(
        test_foreign_page_storm_admits_once_before_shared_maintenance_drains)
    # Each token must identify one site. `detector.join(` alone appears twice —
    # the backstop join and the post-terminate one — so the closing end is
    # keyed on the full backstop call, which appears once.
    for token in ("admission_elapsed = time.monotonic() - started", "q.get(",
                  "detector.join(timeout=PRESENCE_BACKSTOP_SECONDS)"):
        assert source.count(token) == 1, (
            f"{token!r} no longer identifies exactly one site in the test "
            f"under inspection, so an index into it names the wrong statement")
    # The barrier WAIT, not the event list's declaration. The events must be
    # created before the children that receive them, so the declaration is
    # necessarily above the spawn loop and says nothing about ordering.
    ready_at = source.index("enumerate(detector_ready)")
    started_at = source.index("started = time.monotonic()")
    begin_at = source.index("begin.set()")
    spawn_at = source.index("detector.start()")
    assert spawn_at < ready_at < started_at < begin_at, (
        "the clock must be read after every detector is ready and before they "
        "are released, so no spawn lies inside the measured span")
    snapshot_at = source.index("admission_elapsed = time.monotonic() - started")
    queue_at = source.index("q.get(")
    join_at = source.index("detector.join(timeout=PRESENCE_BACKSTOP_SECONDS)")
    assert begin_at < snapshot_at < queue_at, (
        "the elapsed reading must be snapshotted when the marker appears and "
        "before any result is dequeued, so no `q.get` lies inside the "
        "measured span")
    assert snapshot_at < join_at, (
        "the elapsed reading must be snapshotted before the detectors are "
        "joined, so no join lies inside the measured span")
    child = inspect.getsource(_heal_without_spawning_worker)
    assert child.index("ready.set()") < child.index("begin.wait("), (
        "the child must signal ready before it waits to begin")
    assert child.index("begin.wait(") < child.index("HEAL_HOOK"), (
        "the child must not reach HEAL_HOOK until the parent releases it")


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


def test_db_rebuild_command_json_envelope(ns, capsys):
    jr, J = _jr(), _jlib()
    _seed_one_snapshot(jr, J)
    import argparse
    import json as _json
    rc = ns["cmd_db_rebuild"](argparse.Namespace(db="stats", json=True))
    assert rc == 0
    payload = _json.loads(capsys.readouterr().out)
    assert payload["schemaVersion"] == 1
    assert payload["db"] == "stats"
    assert payload["totalRows"] >= 1
    assert payload["segmentsRead"] >= 1
    assert "durationSeconds" in payload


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
    ("not-json", ("stranded", "invalid")),
    ("not-utf8", ("stranded", "invalid")),
    ("at-both", ("stranded", "unresumable")),
    ("at-neither", ("stranded", "unresumable")),
    ("unreadable", ("unverifiable", None)),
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


@pytest.mark.parametrize("store", ["present", "absent", "zero-byte"])
@pytest.mark.parametrize("evidence", ["marker", "invalid", "unresumable"])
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


def _split_sidecar(ns, *, restored=False, placeholder=False):
    """The record's incident holds only the WAL; the main file is still, or
    again (an older backup), beside the data. A read-only open of a WAL store
    leaves an empty ``placeholder`` where the WAL was."""
    import _cctally_core
    _seed_history(ns)
    incident = _cctally_core.APP_DIR / "quarantine" / "stats.db-20261222T000000Z"
    incident.mkdir(parents=True)
    (incident / "stats.db-wal").write_bytes(b"wal" * 40)
    if restored:
        os.utime(_cctally_core.DB_PATH, (1_700_000_000, 1_700_000_000))
        seed_invalid_pending()
    else:
        _pending_for(incident, ["stats.db-wal", "stats.db"])
    if placeholder:
        _cctally_core.DB_PATH.with_name("stats.db-wal").touch()


def _hidden_copy(ns, *, where="incident", zero=False):
    """stats.db missing, no usage reading in the journal, one preserved copy
    that is then the only copy of the history."""
    import shutil
    import _cctally_core
    _seed_history(ns)
    shutil.rmtree(_cctally_core.JOURNAL_DIR)
    if where == "incident":
        _move_family_to_incident()
    else:
        _cctally_core.DB_PATH.replace(
            _cctally_core.DB_PATH.with_name("stats.db.bak-20261222T000000Z"))
    if zero:
        _cctally_core.DB_PATH.touch()
    seed_dead_marker()


@pytest.mark.parametrize("seed,step,present", [
    pytest.param(_orphan_wal, "cp ", True, id="orphan-wal-copy-back"),
    pytest.param(_orphan_wal, "mv ", True, id="orphan-wal-move-away"),
    pytest.param(_split_sidecar, "mv -n ", True, id="split-wal-return"),
    pytest.param(lambda ns: _split_sidecar(ns, placeholder=True), "mv -f ",
                 True, id="split-wal-return-over-empty"),
    pytest.param(lambda ns: _split_sidecar(ns, restored=True), "mv ", True,
                 id="restored-backup-wal-away"),
    pytest.param(_hidden_copy, "cp ", True, id="only-copy-copy-back"),
    pytest.param(lambda ns: _hidden_copy(ns, zero=True), "cp ", True,
                 id="only-copy-over-zero-byte"),
    pytest.param(lambda ns: _hidden_copy(ns, where="backup"), "cp ", True,
                 id="only-backup-copy-back"),
    pytest.param(_hidden_copy, "mv ", False, id="only-copy-go-on"),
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


@pytest.mark.parametrize("failing", ["claim", "first-move"])
def test_a_failed_unblock_leaves_no_empty_evidence_folder(
        ns, capsys, monkeypatch, failing):
    """#1220 T4 (failure: every retry on a full disk leaves one more empty
    folder that nothing removes)."""
    import _cctally_core
    import _cctally_db
    _seed_history(ns)
    pending = seed_invalid_pending()

    def full_disk(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    if failing == "claim":
        monkeypatch.setattr(_cctally_db, "_claim_repair_marker", full_disk)
    else:
        monkeypatch.setattr(_cctally_db._StatsUnblock, "move", full_disk)
    rc, _out, err = _unblock(capsys)
    assert rc == 3 and "No space left on device" in err
    assert "moved aside" not in err
    assert pending.exists()
    evidence = _cctally_core.APP_DIR / _cctally_db._STATS_EVIDENCE_DIR_NAME
    assert list(evidence.iterdir()) == []


@pytest.mark.parametrize("record", ["invalid", "resumable"])
def test_unblock_clears_both_controls_without_moving_the_family(
        ns, capsys, record):
    """#1220 T4 (failures: a second leftover keeps the block; the command
    carries out the moves a resumable record lists)."""
    import _cctally_core
    rows = _seed_history(ns)
    seed_dead_marker()
    if record == "invalid":
        seed_invalid_pending()
    else:
        publish_pending_quarantine()
    before = _cctally_core.DB_PATH.read_bytes()
    rc, payload, err = _unblock(capsys)
    assert rc == 0, err
    assert {item["kind"] for item in payload["moved"]} == {
        "repair_marker", "pending_quarantine"}
    assert _cctally_core.DB_PATH.read_bytes() == before
    _cctally_core.open_db().close()
    assert keyed_rows(_cctally_core.DB_PATH) == rows


@pytest.mark.parametrize("damaged", [False, True],
                         ids=["intact-record", "damaged-record"])
@pytest.mark.parametrize("main", ["source", "incident"])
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


@pytest.mark.parametrize("shape", ["bytes", "empty-directory", "directory"])
def test_unblock_archives_a_marker_of_any_shape(ns, capsys, shape):
    """#1220 T4 (failure: a marker that no reader decodes blocks forever, or
    is deleted instead of kept)."""
    import _cctally_core
    _seed_history(ns)
    marker = _stats_marker()
    if shape == "bytes":
        marker.write_bytes(b"\xff\xfe\x00bad")
    else:
        marker.mkdir()
        if shape == "directory":
            (marker / "owner").write_bytes(b"\xff\xfe\x00bad")
    rc, payload, err = _unblock(capsys)
    assert rc == 0, err
    kept = pathlib.Path(payload["evidenceDir"]) / marker.name
    if shape == "bytes":
        assert kept.read_bytes() == b"\xff\xfe\x00bad"
    elif shape == "directory":
        assert (kept / "owner").read_bytes() == b"\xff\xfe\x00bad"
    else:
        assert payload["moved"] == [], "an empty directory holds nothing"
    assert not marker.exists()
    _cctally_core.open_db().close()


def test_a_repair_that_takes_the_marker_over_keeps_it(
        ns, capsys, monkeypatch):
    """#1220 T4 (failure: the last step removes the marker of a `db repair`
    that claimed it while the command worked)."""
    import _cctally_core
    import _cctally_db
    _seed_history(ns)
    seed_dead_marker()
    pending = seed_invalid_pending()
    real = _cctally_db._owner_record_removal_lock

    def taken_over(marker):
        write_repair_owner(marker, "live")
        return real(marker)

    monkeypatch.setattr(_cctally_db, "_owner_record_removal_lock", taken_over)
    rc, _out, err = _unblock(capsys)
    assert rc == 3 and "repair is in progress" in err
    assert _cctally_db.inspect_stats_repair_marker().state == "live"
    assert not pending.exists(), "the rest of the recovery is complete"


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


def test_unblock_replays_a_journal_that_holds_only_a_cost_row(ns, capsys):
    """#1220 T4 (failure: a journal without a usage reading is taken for an
    empty one, and its cost history is dropped)."""
    import _cctally_core
    from tests.test_cutover import _JOURNAL_TABLES, _build_legacy_install
    db = _cctally_core.DB_PATH
    _build_legacy_install(ns)
    conn = sqlite3.connect(db)
    for table in _JOURNAL_TABLES:
        if table != "weekly_cost_snapshots":
            conn.execute(f"DELETE FROM {table}")
    conn.commit()
    conn.close()
    _cctally_core.open_db().close()
    rows = keyed_rows(db)
    assert rows["weekly_cost_snapshots"]
    assert not rows["weekly_usage_snapshots"]
    remove_stats_family()
    seed_dead_marker()
    rc, payload, err = _unblock(capsys)
    assert rc == 0, err
    assert payload["rebuilt"] is True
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
    _stop_after_moving("family_member"),
    ("_cctally_db", "_run_stats_rebuild_locked"),
    ("_cctally_journal", "_stamp_replace_scratch"),
    ("_cctally_db", "_owner_record_removal_lock"),
], ids=["record-moved", "leftover-moved", "before-rebuild",
        "before-publication", "before-the-marker-clears"])
@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError])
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


def test_unblock_reports_a_failure_after_publication(
        ns, capsys, monkeypatch):
    """#1220 T4 (failures: a published index stays blocked because of a lost
    follow-up record; the failure is reported as success)."""
    import _cctally_completion
    import _cctally_core
    import _cctally_journal
    rows = _seed_history(ns)
    remove_stats_family()
    seed_dead_marker()
    real = _cctally_journal.rebuild_stats_index

    def published_then_lost(**kwargs):
        real(**kwargs)
        raise _cctally_completion.ResidualObligationNotDurable("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(
            _cctally_journal, "rebuild_stats_index", published_then_lost)
        rc, _out, err = _unblock(capsys)
    assert rc == 3 and "disk full" in err
    assert not _stats_marker().exists()
    _cctally_core.open_db().close()
    assert keyed_rows(_cctally_core.DB_PATH) == rows


def test_unblock_keeps_a_failed_publication_verdict(
        ns, capsys, monkeypatch):
    """#1220 T4 (failure: an index that failed its check after publication is
    opened as a healthy one because the command cleared the block)."""
    import _cctally_core
    import _cctally_db
    import _cctally_journal
    _seed_history(ns)
    remove_stats_family()
    seed_dead_marker()
    real = _cctally_journal.validate_published_stats_index

    def failing(destination, high_water, **kwargs):
        if kwargs.get("expected_record_path"):
            return "forced verdict"
        return real(destination, high_water, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(
            _cctally_journal, "validate_published_stats_index", failing)
        rc, _out, err = _unblock(capsys)
    assert rc == 3 and "forced verdict" in err
    with pytest.raises(_cctally_db.StatsPublicationFailedError):
        _cctally_core.open_db()


def test_a_killed_unblock_leaves_its_own_claim_as_the_blocker(ns, tmp_path):
    """#1220 T4 (failure: after a SIGKILL during the rebuild nothing blocks
    the missing store, and the next command publishes an empty index). The
    only control is a record, so the command's own claim becomes the dead
    marker."""
    import json
    import signal
    import subprocess
    import sys
    import _cctally_core
    import _cctally_db
    from tests.test_cmd_doctor import CCTALLY, _cli_env
    from tests.test_stats_rebuild_cutover_388 import _await_marker
    rows = _seed_history(ns)
    remove_stats_family()
    pending = seed_invalid_pending()
    paused = tmp_path / "paused.pid"
    env = _cli_env(tmp_path)
    command = [sys.executable, str(CCTALLY), "db", "unblock", "--db", "stats",
               "--json"]
    child = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**env,
             "CCTALLY_TEST_STATS_REBUILD_PAUSE_AT": "rebuild_before_cutover",
             "CCTALLY_TEST_STATS_REBUILD_MARKER": str(paused)})
    try:
        _await_marker(paused, child)
    finally:
        os.kill(child.pid, signal.SIGKILL)
        child.communicate(timeout=30)
    assert not pending.exists()
    assert _cctally_db.inspect_stats_repair_marker().state == "stranded"
    report = subprocess.run(
        [sys.executable, str(CCTALLY), "report"], env=env,
        capture_output=True, text=True, timeout=300)
    assert report.returncode == 3
    assert not _cctally_core.DB_PATH.exists()
    second = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=300)
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout)["rebuilt"] is True
    assert keyed_rows(_cctally_core.DB_PATH) == rows


_UNBLOCK = "cctally db unblock --db stats"
_REPAIR_RUNNING = "stats.db repair is in progress"


@pytest.mark.parametrize("seed", [seed_dead_marker, seed_invalid_pending])
def test_a_blocked_command_names_the_command_that_ends_it(
        ns, tmp_path, capsys, seed):
    """#1220 T5 (failures: a command tells the user to wait for a repair that
    no longer runs; with stats.db missing, `config set` says that no account
    was ever observed). `config set` keeps its own usage exit."""
    import socket
    import subprocess
    import sys
    import _cctally_core
    from tests.test_cmd_doctor import CCTALLY, _cli_env
    _seed_history(ns)
    control = seed()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = str(probe.getsockname()[1])
    for args, code in (
            (["report"], 3),
            (["db", "backup", "--db", "stats"], 3),
            (["dashboard", "--port", port, "--no-browser"], 3),
            (["config", "set", "budget.accounts", '{"work": 50}'], 2)):
        run = subprocess.run(
            [sys.executable, str(CCTALLY), *args], env=_cli_env(tmp_path),
            capture_output=True, text=True, timeout=120)
        assert run.returncode == code, (args, run.stderr)
        assert _UNBLOCK in run.stderr, (args, run.stderr)

    def config_set():
        capsys.readouterr()
        assert ns["main"](args) == 2
        return capsys.readouterr().err

    remove_stats_family()
    assert _UNBLOCK in config_set()
    with held_exclusive(_cctally_core.STATS_LOCK_MAINTENANCE_PATH):
        held = config_set()
    assert "maintenance is in progress" in held and _UNBLOCK not in held
    control.unlink()
    assert "no accounts observed yet" in config_set()
    write_repair_owner(_stats_marker(), "live")
    assert "maintenance is in progress" in config_set()


@pytest.mark.parametrize("control,says", [
    ("dead", _UNBLOCK), ("resumable", _UNBLOCK), ("live", _REPAIR_RUNNING)])
def test_an_old_index_beside_a_control_is_not_deferred(
        ns, monkeypatch, control, says):
    """#1220 T5 (failure: every open starts a rebuild worker that the control
    blocks, so the deferral never ends)."""
    import _cctally_core
    import _cctally_db
    import _cctally_store
    _seed_history(ns)
    conn = sqlite3.connect(_cctally_core.DB_PATH)
    conn.execute("PRAGMA user_version = 1024")
    conn.close()
    if control == "resumable":
        publish_pending_quarantine()
    else:
        write_repair_owner(_stats_marker(), control)

    def no_worker():
        raise AssertionError("a rebuild worker was started")

    monkeypatch.setattr(
        _cctally_store, "defer_stats_epoch_rebuild", no_worker)
    before = _tree()
    with pytest.raises(_cctally_db.StatsDbMaintenanceError, match=says):
        _cctally_core.open_db()
    assert _tree() == before


@pytest.mark.parametrize("seed", [seed_dead_marker, seed_invalid_pending])
def test_a_running_command_is_not_reported_as_a_leftover(ns, capsys, seed):
    """#1220 T5 (failure: during the long rebuild of `db unblock`, which keeps
    the leftover in place, other commands tell the user to run it again)."""
    import _cctally_core
    import _cctally_db
    _seed_history(ns)
    seed()
    corrections = [
        ["db", "rederive", "--family", "claude-usage", "--yes"],
        ["db", "journal-repair", "--violation", "0" * 64, "--yes"],
    ]

    def says(argv):
        capsys.readouterr()
        assert ns["main"](argv) == 3, argv
        return capsys.readouterr().err

    with held_exclusive(_cctally_core.STATS_LOCK_MAINTENANCE_PATH):
        for argv in corrections:
            err = says(argv)
            assert "maintenance is in progress" in err, (argv, err)
            assert _UNBLOCK not in err, (argv, err)
        conn = sqlite3.connect(_cctally_core.DB_PATH)
        conn.execute("PRAGMA user_version = 1024")
        conn.close()
        with pytest.raises(_cctally_db.StatsDbMaintenanceError,
                           match="maintenance is in progress"):
            _cctally_core.open_db()
        remove_stats_family()
        err = says(["db", "repair", "--db", "stats", "--yes"])
        assert "maintenance is in progress" in err and _UNBLOCK not in err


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


def test_a_dashboard_request_never_looks_up_the_marker_owner(
        ns, monkeypatch):
    """#1220 T5 (failure: a request thread starts `ps`, or is answered with
    an authority error, because the refusal inspects the marker)."""
    import _cctally_core
    import _cctally_db
    import _cctally_store
    import _cctally_store_access
    _seed_history(ns)
    seed_dead_marker()
    monkeypatch.setattr(
        _cctally_db, "_repair_marker_is_live",
        lambda _marker: pytest.fail("the owner was looked up"))
    refusal = _cctally_core.StoreUnavailable(
        store="stats", reason="maintenance")
    refusal.maintenance_source = "repair_marker"
    with _cctally_core.establish_authority("query"):
        mapped = _cctally_store_access._command_unavailable(refusal)
    assert str(mapped) == (
        _cctally_store._stats_open_maintenance_timeout_message())


def _write_state():
    """What a refused command must leave as it was."""
    import _cctally_core
    return {name: data for name, data in _tree().items()
            if name.startswith(("journal", "quarantine", "stats.db"))
            and not name.startswith("journal/.")}, (
        _cctally_core.DB_PATH.exists())


@pytest.mark.parametrize("store", ["present", "absent"])
@pytest.mark.parametrize("seed", [seed_dead_marker, seed_invalid_pending])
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


@pytest.mark.parametrize("seed", [seed_dead_marker, seed_invalid_pending])
def test_a_control_that_appears_later_stops_the_corrections_rebuild(
        ns, monkeypatch, capsys, seed):
    """#1220 T5 (failure: a correction that passed its entry check replaces
    stats.db after a repair or a quarantine began)."""
    import json
    import _cctally_core
    import _cctally_journal_repair
    from tests.test_derivation_completion import _append_divergent_batch
    monkeypatch.setenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER", "1")
    jr, J = _jr(), _jlib()
    _seed_one_snapshot(jr, J)
    _append_divergent_batch(J, "2026-01-04T09:00:00Z")
    assert ns["main"](["db", "journal-repair", "--json"]) == 0
    [violation] = json.loads(capsys.readouterr().out)[
        "unacknowledgedViolations"]
    before = _cctally_core.DB_PATH.read_bytes()
    monkeypatch.setattr(
        _cctally_journal_repair, "_call_rebuild_error_hook", seed)
    assert ns["main"](["db", "journal-repair", "--violation",
                       violation["fingerprint"], "--yes"]) == 3
    assert _UNBLOCK in capsys.readouterr().err
    assert _cctally_core.DB_PATH.read_bytes() == before


@pytest.mark.parametrize("journal", ["none", "partial"])
@pytest.mark.parametrize("mode", ["delete", "wal"])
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
