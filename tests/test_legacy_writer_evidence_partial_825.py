"""#825/#832 fix round A (review P3-13): durable legacy-writer evidence is
recorded only from a COMPLETE admission summary.

An admission summary first created mid-journal (`complete_through` NULL)
describes only the exclusions it saw. Recording legacy-writer evidence from it
would store a partial population; the next full rebuild then computes the
whole population, finds it "new", and restarts the seven-day warning age —
against case F9, under which only a genuinely new excluded write re-raises it.
"""
from contextlib import closing
import datetime as dt
import json
import os
import sqlite3

import pytest

import _cctally_core
from conftest import load_script, redirect_paths

T0 = dt.datetime(2026, 10, 9, 12, 0, tzinfo=dt.timezone.utc)


def _sidecar():
    path = _cctally_core.LEGACY_WRITER_EVIDENCE_PATH
    return json.loads(path.read_text()) if path.exists() else None


def _raw_append(segment, records):
    import _lib_journal as J
    with open(_cctally_core.JOURNAL_DIR / segment, "ab") as fh:
        for record in records:
            fh.write(J.encode_line(record))


def _legacy_obs(J, at, pct):
    return J.unstamped_record(J.make_obs(
        at=at, src="statusline", provider="claude",
        payload={"weekly_percent": pct}))


def test_a_mid_journal_summary_records_no_evidence(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_db as db
    import _cctally_journal as jr
    import _cctally_statusline as sl
    import _cctally_store as store
    import _lib_journal as J

    def covered_through(conn, summary):
        row = conn.execute(
            "SELECT segment, offset, applied_segment, applied_offset "
            "FROM journal_cursor WHERE id = 1").fetchone()
        return sl._index_side_covered(
            row, summary, jr.read_derivation_proof(conn), sl._journal_extents())

    def capture_launch(command, launch_id):
        monkeypatch.setenv(store.REBUILD_LAUNCH_ENV, launch_id)
        return os.getpid()

    clock = {"now": T0}
    monkeypatch.setattr(jr, "_evidence_now", lambda: clock["now"])
    jr.append_record(J.make_obs(at="2026-10-09T09:00:00Z", src="statusline",
                                provider="claude",
                                payload={"weekly_percent": 1.0}))
    jr.run_stats_ingest(mode="authoritative")
    seg = jr.journal_high_water()[0]
    # Start with a partial summary so consuming the first exclusion does
    # not already publish evidence. The cursor still has its real witness.
    with closing(sqlite3.connect(_cctally_core.DB_PATH)) as conn:
        conn.execute("UPDATE journal_admission_summary SET complete_through = NULL")
        conn.commit()
    _raw_append(seg, [_legacy_obs(J, "2026-10-09T10:00:00Z", 70.0)])
    jr.run_stats_ingest(mode="authoritative")
    assert _sidecar() is None

    # Losing the row entirely also loses the cursor witness (#1244).
    # Ordinary ingestion must defer without consuming the next exclusion.
    with closing(sqlite3.connect(_cctally_core.DB_PATH)) as conn:
        cursor = jr._read_cursor(conn)
        boundary = jr._read_admission_summary(conn).boundary
        conn.execute("DELETE FROM journal_admission_summary")
        conn.commit()
    _raw_append(seg, [_legacy_obs(J, "2026-10-09T11:00:00Z", 71.0)])
    monkeypatch.setattr(store, "_spawn_rebuild_worker", capture_launch)
    with pytest.raises(db.StatsRebuildDeferred):
        jr.run_stats_ingest(mode="authoritative")
    assert store.journal_tail_recovery_pending()
    assert _sidecar() is None

    # Model an index that already has a bound mid-journal summary at
    # that cursor. Only the second legacy write will be in its population.
    with closing(sqlite3.connect(_cctally_core.DB_PATH)) as conn:
        assert jr._read_cursor(conn) == cursor
        assert jr._read_admission_summary(conn) is None
        assert jr.read_derivation_proof(conn) is None
        jr._advance_admission_summary(conn, boundary, (), cursor, cursor)
        conn.commit()
    assert store._stats_epoch_rebuild_worker(None) == "success"
    assert not store.journal_tail_recovery_pending()
    jr.run_stats_ingest(mode="authoritative")
    with closing(sqlite3.connect(_cctally_core.DB_PATH)) as conn:
        partial = jr._read_admission_summary(conn)
        assert partial.complete_through is None
        end = jr.journal_safe_high_water()
        assert partial.scanned_high_water == jr._read_cursor(conn) == end
        assert covered_through(conn, partial) is None
        assert partial.excluded_total == 1
    assert _sidecar() is None, "evidence recorded from a partial population"

    # A full rebuild sees the whole population and records it once; the
    # unchanged population then keeps its age.
    def rebuild():
        args = ns["build_parser"]().parse_args(["db", "rebuild", "--db", "stats"])
        assert args.func(args) == 0
        with closing(sqlite3.connect(_cctally_core.DB_PATH)) as conn:
            full = jr._read_admission_summary(conn)
            end = jr.journal_safe_high_water()
            assert full.excluded_total == 2
            assert end is not None and covered_through(conn, full) == end

    rebuild()
    first = _sidecar()
    assert first["excludedCount"] == 2
    clock["now"] = T0 + dt.timedelta(days=3)
    rebuild()
    assert _sidecar() == first
