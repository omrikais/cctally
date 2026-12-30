"""#661 S2 Task C2 — the rate-change journal event and its transaction (§6.5).

`_apply_quota_threshold_event` only FOLDS an already-journaled event; it does
not claim a latch, append or dispatch. `run_stats_ingest` is the sole stats
writer and it enforces journal-first, then commit, then notify. So this family
is journaled the same way: the descriptor is decided under the calibration
file's leaf lock (§6.5 step 1), that lock is released before any stats lock
(step 2), the descriptor is passed through `run_stats_ingest` (step 3), the
event is appended and applied inside the stats transaction (step 4), a
notification is queued only when the insert actually created a row (step 5),
and dispatch happens after the commit (step 6). #695 moved step 6 for this ONE
family: the payload comes back on `IngestResult.deferred_alerts` and
`cmd_quota` dispatches it after winning its delivery ledger's compare-and-set,
so a notification the cycle lost can be retried. Invariant (iv) is unchanged —
step-4a replay still has no `IngestContext` and still cannot reach either
sink.

The key comes from an UNJOURNALED file, which is exactly why the payload must
be self-sufficient: a later deletion or quarantine of `quota-calibrations.json`
cannot affect what a rebuild reconstructs.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import sys

import pytest

import _cctally_core
from conftest import load_script, redirect_paths

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 8, 29, 12, 0, 0, tzinfo=UTC)
BOUNDARY = "2026-08-25T00:00:00+00:00"


@pytest.fixture
def ns(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    return ns


def _mrc(ns):
    return ns["_load_sibling"]("_lib_meter_rate_change")


def _regime(**over):
    base = {
        "effectiveFrom": "2026-07-25T00:00:00+00:00",
        "effectiveUntil": None,
        "unitsPerPoint": 2_442_620.0,
        "status": "ok",
        "fingerprint": "FP",
    }
    base.update(over)
    return base


def _transition(ns, **over):
    mrc = _mrc(ns)
    fields = dict(
        provider="claude", account_key="unattributed",
        effective_from=BOUNDARY, previous_units_per_point=2_442_620.0,
        new_units_per_point=1_685_000.0, severity="alarm",
        detected_at=NOW.isoformat())
    fields.update(over)
    return mrc.RateChangeTransition(**fields)


def _events(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT provider, account_key, effective_from FROM "
        "meter_rate_change_events ORDER BY effective_from")]


def _seed_journal():
    import _cctally_journal as jr
    import _lib_journal as J
    jr.append_record(
        J.make_obs(at="2026-08-29T09:00:00Z", src="record-usage",
                   provider="claude",
                   payload={"weekly_percent": 12.0, "source": "statusline"}),
        now_utc=NOW)


def _ingest_context(ns, conn):
    """A minimal `IngestContext` for driving the emitter directly.

    The real cycle builds this at `bin/_cctally_journal.py:6231`; here only
    the fields the emitter touches matter. `batch` has no default on the
    dataclass, so it is passed explicitly — a stand-in object would make
    these tests pass for the wrong reason, because the emitter reads
    `ctx.conn`, `ctx.events_emitted`, `ctx.deferred_alerts` and
    `ctx.conflicts_dropped`.
    """
    import _cctally_journal as jr
    _seed_journal()
    return jr.IngestContext(conn=conn, batch=[])


def _mrc_evt(ns, transition, *, created_at):
    """The evt the emitter builds, assembled the same way it does."""
    import _lib_journal
    mrc = _mrc(ns)
    return _lib_journal.make_evt(
        kind=mrc.EVT_KIND,
        id=_lib_journal.evt_id(mrc.EVT_ID_PREFIX, *transition.identity()),
        at=created_at,
        payload=mrc.event_payload(transition, created_at=created_at))


def _journal_line_count(ns) -> int:
    """Total decoded journal lines across every segment."""
    import _cctally_core
    total = 0
    for path in sorted((_cctally_core.APP_DIR / "journal").glob("*.jsonl")):
        total += sum(1 for line in path.read_text().splitlines() if line.strip())
    return total


def _record(ns, transition, *, notify=False, notification_owed=False):
    import _cctally_journal as jr
    return jr.run_stats_ingest(
        mode="authoritative",
        meter_rate_change={"transition": transition, "notify": notify,
                           "created_at": NOW.isoformat(),
                           "notification_owed": notification_owed})


# --------------------------------------------------------------------------
# The pure detector (§6.3)
# --------------------------------------------------------------------------
def test_c2_the_initial_regime_never_fires(ns):
    """A new user's first fit has no predecessor to be adjacent to."""
    mrc = _mrc(ns)
    assert mrc.detect_transitions(
        [], [_regime()], provider="claude", account_key="unattributed",
        detected_at=NOW.isoformat()) == ()


def test_c2_a_confirmed_predecessor_to_successor_transition_fires(ns):
    """The discriminating twin of every negative case in this section."""
    mrc = _mrc(ns)
    after = [_regime(effectiveUntil=BOUNDARY),
             _regime(effectiveFrom=BOUNDARY, unitsPerPoint=1_685_000.0,
                     status="insufficient-history")]
    transitions = mrc.detect_transitions(
        [_regime()], after, provider="claude", account_key="unattributed",
        detected_at=NOW.isoformat())
    assert len(transitions) == 1
    transition = transitions[0]
    assert transition.identity() == ("claude", "unattributed", BOUNDARY)
    assert transition.previous_units_per_point == pytest.approx(2_442_620.0)
    assert transition.new_units_per_point == pytest.approx(1_685_000.0)
    assert transition.severity == "alarm", (
        "a 31% drop in units per point is the direction a user must act on")


def test_c2_a_detection_only_successor_still_fires(ns):
    """§1.1: the rate-change axis reads that regime pair DELIBERATELY,
    because detection is exactly what a detection-grade fit is for. The
    prediction gate suppresses PREDICTING from it, not detecting it."""
    mrc = _mrc(ns)
    after = [_regime(effectiveUntil=BOUNDARY),
             _regime(effectiveFrom=BOUNDARY, unitsPerPoint=1_685_000.0,
                     status="insufficient-history",
                     qualifications=["detection-only"])]
    assert len(mrc.detect_transitions(
        [_regime()], after, provider="claude", account_key="unattributed",
        detected_at=NOW.isoformat())) == 1


def test_c2_a_fingerprint_only_recalculation_never_fires(ns):
    """That path closes the open regime at `now` with `status: "stale"` and
    appends a fresh regime starting at the analysis start, so the two are
    neither adjacent nor a rate transition. Both guards are checked: the
    instants differ AND the predecessor is stale."""
    mrc = _mrc(ns)
    after = [_regime(effectiveUntil=NOW.isoformat(), status="stale"),
             _regime(effectiveFrom="2026-06-25T00:00:00+00:00",
                     unitsPerPoint=1_685_000.0, fingerprint="FP2")]
    assert mrc.detect_transitions(
        [_regime()], after, provider="claude", account_key="unattributed",
        detected_at=NOW.isoformat()) == ()


def test_c2_a_stale_predecessor_never_fires_even_when_adjacent(ns):
    """The status guard on its own, isolated from the instant guard."""
    mrc = _mrc(ns)
    after = [_regime(effectiveUntil=BOUNDARY, status="stale"),
             _regime(effectiveFrom=BOUNDARY, unitsPerPoint=1_685_000.0)]
    assert mrc.detect_transitions(
        [_regime()], after, provider="claude", account_key="unattributed",
        detected_at=NOW.isoformat()) == ()


def test_c2_an_already_recorded_transition_is_not_re_emitted(ns):
    """Present on BOTH sides, so a re-run of `cctally quota` appends no
    second journal line. The row's UNIQUE key is still the latch; this only
    keeps the journal from growing a line per invocation."""
    mrc = _mrc(ns)
    state = [_regime(effectiveUntil=BOUNDARY),
             _regime(effectiveFrom=BOUNDARY, unitsPerPoint=1_685_000.0)]
    assert mrc.detect_transitions(
        state, state, provider="claude", account_key="unattributed",
        detected_at=NOW.isoformat()) == ()


def test_c2_every_fresh_pair_is_reported_not_only_the_newest(ns):
    """The loss used to be permanent, not deferred (#661 S2 Stage C review).

    `fresh = [...]` then `start = max(fresh)` returned ONE descriptor, and on
    the next call both pairs were in `before`, so `fresh` was empty and the
    earlier transition was never recorded by anything. Spec section 6.3
    promises "once per exact key", which reads as at least once per key; that
    was at most one key per write. The durable row's UNIQUE key already
    dedups, so returning every fresh pair costs nothing and closes the gap.
    """
    mrc = _mrc(ns)
    first = "2026-07-25T00:00:00+00:00"
    after = [
        _regime(effectiveFrom="2026-06-01T00:00:00+00:00",
                effectiveUntil=first, unitsPerPoint=3_000_000.0),
        _regime(effectiveFrom=first, effectiveUntil=BOUNDARY,
                unitsPerPoint=2_442_620.0),
        _regime(effectiveFrom=BOUNDARY, unitsPerPoint=1_685_000.0),
    ]
    transitions = mrc.detect_transitions(
        [], after, provider="claude", account_key="unattributed",
        detected_at=NOW.isoformat())
    assert [t.effective_from for t in transitions] == [first, BOUNDARY], (
        "only the newest fresh pair was reported, and the earlier one is "
        "unrecoverable because the next call sees it in `before`")
    assert transitions[0].previous_units_per_point == pytest.approx(3_000_000.0)
    assert transitions[1].previous_units_per_point == pytest.approx(2_442_620.0)


def test_c2_a_pair_with_an_unusable_rate_is_dropped_without_dropping_the_rest(
        ns):
    """A pair whose rates are not both finite and positive describes no
    measurable transition, and skipping it must not stop the walk."""
    mrc = _mrc(ns)
    first = "2026-07-25T00:00:00+00:00"
    after = [
        _regime(effectiveFrom="2026-06-01T00:00:00+00:00",
                effectiveUntil=first, unitsPerPoint=0.0),
        _regime(effectiveFrom=first, effectiveUntil=BOUNDARY,
                unitsPerPoint=2_442_620.0),
        _regime(effectiveFrom=BOUNDARY, unitsPerPoint=1_685_000.0),
    ]
    transitions = mrc.detect_transitions(
        [], after, provider="claude", account_key="unattributed",
        detected_at=NOW.isoformat())
    assert [t.effective_from for t in transitions] == [BOUNDARY]


def test_c2_mixed_offset_spellings_are_one_transition(ns):
    """The store holds mixed UTC offset spellings, so the adjacency is over
    PARSED instants. Comparing the strings would miss the pair entirely."""
    mrc = _mrc(ns)
    after = [_regime(effectiveUntil="2026-08-25T00:00:00Z"),
             _regime(effectiveFrom="2026-08-25T02:00:00+02:00",
                     unitsPerPoint=1_685_000.0)]
    assert len(mrc.detect_transitions(
        [_regime()], after, provider="claude", account_key="unattributed",
        detected_at=NOW.isoformat())) == 1


def test_c2_enumerate_returns_every_qualified_pair_oldest_first(ns):
    """`enumerate_transitions` lists what IS persisted, with no freshness
    comparison — that is what makes recovery possible after the write."""
    mrc = _mrc(ns)
    first = "2026-08-01T00:00:00+00:00"
    second = "2026-08-25T00:00:00+00:00"
    regimes = [
        _regime(effectiveUntil=first, unitsPerPoint=3_000_000.0),
        _regime(effectiveFrom=first, effectiveUntil=second,
                unitsPerPoint=2_442_620.0),
        _regime(effectiveFrom=second, unitsPerPoint=1_665_000.0),
    ]
    got = mrc.enumerate_transitions(
        regimes, provider="claude", account_key="unattributed",
        detected_at=NOW.isoformat())
    assert [t.effective_from for t in got] == [first, second]
    assert all(t.withholding_status is None for t in got)


def test_c2_enumerate_applies_the_same_qualification_as_detection(ns):
    """One qualification, not two. A stale predecessor and an unusable rate
    must be excluded by BOTH, or recovery would record what detection
    refused."""
    mrc = _mrc(ns)
    boundary = BOUNDARY
    stale = [
        _regime(effectiveUntil=boundary, status="stale"),
        _regime(effectiveFrom=boundary, unitsPerPoint=1_665_000.0),
    ]
    unusable = [
        _regime(effectiveUntil=boundary, unitsPerPoint=0.0),
        _regime(effectiveFrom=boundary, unitsPerPoint=1_665_000.0),
    ]
    for regimes in (stale, unusable):
        assert mrc.enumerate_transitions(
            regimes, provider="claude", account_key="unattributed",
            detected_at=NOW.isoformat()) == ()
        assert mrc.detect_transitions(
            [], regimes, provider="claude", account_key="unattributed",
            detected_at=NOW.isoformat()) == ()


def test_c2_detection_subtracts_on_the_canonical_instant_not_the_spelling(ns):
    """The store holds mixed offset spellings of one instant, and the
    subtraction must resolve them to one key.

    BOTH orderings are asserted, and the pair is what makes the test
    discriminating. A descriptor's `effective_from` is already canonical, so
    comparing it against the raw `effectiveFrom` strings of the before state
    only diverges when the BEFORE side carries the non-UTC spelling — with the
    UTC spelling on that side the wrong comparison still matches and passes.
    The reverse ordering is what catches the other mistake, passing
    `_adjacent_pairs`' datetime keys through `_instant`: that returns None for
    a datetime, emptying the before set and re-emitting every transition on
    every run whichever way round the spellings fall.

    Neither mistake changes any other observable, so only this test catches
    them.
    """
    mrc = _mrc(ns)
    utc = "2026-08-25T00:00:00+00:00"
    offset = "2026-08-25T02:00:00+02:00"

    def _state(boundary):
        return [
            _regime(effectiveUntil=boundary),
            _regime(effectiveFrom=boundary, unitsPerPoint=1_665_000.0),
        ]

    for before_spelling, after_spelling in ((utc, offset), (offset, utc)):
        assert mrc.detect_transitions(
            _state(before_spelling), _state(after_spelling),
            provider="claude", account_key="unattributed",
            detected_at=NOW.isoformat()) == (), (
                f"the same instant spelled {before_spelling} before and "
                f"{after_spelling} after was treated as a fresh transition")


# --------------------------------------------------------------------------
# The transaction (§6.5)
# --------------------------------------------------------------------------
def test_c2_the_event_is_recorded_through_the_sole_stats_writer(ns):
    _seed_journal()
    result = _record(ns, _transition(ns))
    assert result.ran
    conn = ns["open_db"]()
    try:
        assert _events(conn) == [("claude", "unattributed", BOUNDARY)]
    finally:
        conn.close()


def test_c2_latch_survives_a_stats_rebuild_from_the_journal_alone(ns):
    """The key comes from an UNJOURNALED file, so the payload must be
    self-sufficient. The calibration file is deleted before the rebuild."""
    import _cctally_journal as jr
    _seed_journal()
    _record(ns, _transition(ns))
    calibration = _cctally_core.APP_DIR / "quota-calibrations.json"
    calibration.write_text("{}", encoding="utf-8")
    calibration.unlink()
    assert not calibration.exists()

    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    conn = ns["open_db"]()
    try:
        assert _events(conn) == [("claude", "unattributed", BOUNDARY)], (
            "the latch did not survive the rebuild, so the same transition "
            "would alert again")
    finally:
        conn.close()


def test_c2_a_rebuild_does_not_refire_the_notifier(ns, monkeypatch):
    """Invariant (iv): replay folds evt lines with NO `IngestContext`, so it
    is structurally unable to reach EITHER dispatch sink.

    #695 moved this family's payload from `ctx.pending_alerts` to
    `ctx.deferred_alerts`, which `cmd_quota` drains rather than step 6. The
    live recording below is therefore the positive control: it proves the
    fixture really does produce a notifiable transition, so the rebuild's
    silence on both channels afterwards is a fact about replay rather than
    about a fixture that never had anything to fire.
    """
    import _cctally_journal as jr
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    _seed_journal()
    result = _record(ns, _transition(ns), notify=True)
    assert len(result.deferred_alerts) == 1, result.deferred_alerts
    assert dispatched == [], "step 6 dispatched a payload it must defer"

    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    assert dispatched == [], (
        "the rebuild re-fired a notification for history")


def test_c2_a_second_recording_of_the_same_key_queues_nothing(ns, monkeypatch):
    """§6.5 step 5: a notification is queued only when the insert actually
    CREATED a row. `rowcount`, never `lastrowid`."""
    import _cctally_journal as jr
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    _seed_journal()
    first = _record(ns, _transition(ns), notify=True)
    second = _record(ns, _transition(ns), notify=True)
    assert len(first.deferred_alerts) == 1, first.deferred_alerts
    assert second.deferred_alerts == [], second.deferred_alerts
    assert dispatched == [], "step 6 dispatched a payload it must defer"
    conn = ns["open_db"]()
    try:
        assert len(_events(conn)) == 1
    finally:
        conn.close()


def test_c2_a_different_effective_instant_is_a_different_transition(ns,
                                                                   monkeypatch):
    """The non-vacuity twin: the latch must not swallow a real second
    transition."""
    import _cctally_journal as jr
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    _seed_journal()
    first = _record(ns, _transition(ns), notify=True)
    second = _record(
        ns, _transition(ns, effective_from="2026-09-08T00:00:00+00:00"),
        notify=True)
    assert len(first.deferred_alerts) == 1, first.deferred_alerts
    assert len(second.deferred_alerts) == 1, (
        "the latch swallowed a real second transition")
    assert dispatched == [], "step 6 dispatched a payload it must defer"


def test_c2_a_malformed_payload_folds_to_a_no_op_rather_than_raising(ns):
    """A record that raised here would prefix-stop the whole fold forever."""
    import _cctally_journal as jr
    _seed_journal()
    conn = ns["open_db"]()
    try:
        jr._apply_meter_rate_change(conn, {"payload": {"provider": "claude"}})
        jr._apply_meter_rate_change(conn, {"payload": None})
        jr._apply_meter_rate_change(conn, {})
        assert _events(conn) == []
    finally:
        conn.close()


def test_c2_a_duplicate_materializes_the_row_and_does_not_append(ns):
    """#689 review P1. An earlier draft appended here and relied on step-4a
    replay to insert the row. Replay does NOT: `_preflight_live_events` omits
    a same-rev/same-hash event from `to_apply`, and step 4a applies only what
    `_record_live_effective_event` returns True for, which is NEW alone. So
    the emitter materializes the row itself."""
    import _cctally_journal as jr
    conn = ns["open_db"]()
    try:
        ctx = _ingest_context(ns, conn)
        t = _transition(ns)
        jr.record_meter_rate_change(
            ctx, t, notify=False, created_at=NOW.isoformat())
        conn.execute("DELETE FROM meter_rate_change_events")
        lines = _journal_line_count(ns)
        assert jr.record_meter_rate_change(
            ctx, t, notify=True,
            created_at=NOW.isoformat()).row_created is False
        assert _journal_line_count(ns) == lines, "the duplicate was appended"
        assert len(_events(conn)) == 1, "the duplicate did not restore the row"
        assert ctx.deferred_alerts == [], (
            "a duplicate re-fired a notification for history")
    finally:
        conn.close()


def test_c2_a_tombstoned_prior_materializes_nothing(ns):
    """A tombstone is a TERMINAL negative latch. A correction saying this
    identity should have no row must not be undone by materializing one."""
    import _cctally_journal as jr
    conn = ns["open_db"]()
    try:
        ctx = _ingest_context(ns, conn)
        t = _transition(ns)
        jr.record_meter_rate_change(
            ctx, t, notify=False, created_at=NOW.isoformat())
        conn.execute("DELETE FROM meter_rate_change_events")
        conn.execute(
            "UPDATE journal_effective_events SET status = 'tombstone', "
            "event_json = NULL WHERE event_id LIKE 'mrc%'")
        assert jr.record_meter_rate_change(
            ctx, t, notify=True,
            created_at="2026-09-05T09:15:00+00:00").row_created is False
        assert _events(conn) == [], "a tombstoned identity was resurrected"
    finally:
        conn.close()


def test_c2_a_retry_at_a_later_clock_leaves_the_journal_bytes_unchanged(ns):
    """Spec test 6. The whole hazard is that the payload includes the command
    clock, so a re-emission is not byte-identical. Assert the BYTES, not just
    the line count: a second line under the same id with different timestamps
    is the divergent-hash quarantine candidate #688 kept the payload frozen to
    avoid."""
    import _cctally_core
    import _cctally_journal as jr
    conn = ns["open_db"]()
    try:
        ctx = _ingest_context(ns, conn)
        t = _transition(ns)
        jr.record_meter_rate_change(
            ctx, t, notify=False, created_at=NOW.isoformat())
        segments = sorted((_cctally_core.APP_DIR / "journal").glob("*.jsonl"))
        before = {p: p.read_bytes() for p in segments}
        jr.record_meter_rate_change(
            ctx, t, notify=False, created_at="2026-09-05T09:15:00+00:00")
        after = {p: p.read_bytes() for p in
                 sorted((_cctally_core.APP_DIR / "journal").glob("*.jsonl"))}
        assert after == before, (
            "a retry under a later command clock changed the journal bytes")
        assert ctx.conflicts_dropped == [], (
            "the retry reached the classifier and was withheld as a conflict; "
            "the natural-key recheck must return before anything is built")
        detected, created = conn.execute(
            "SELECT detected_at_utc, created_at_utc "
            "FROM meter_rate_change_events").fetchone()
        assert created == NOW.isoformat(), (
            "the retry's later clock overwrote the first event's created_at")
        assert detected == NOW.isoformat(), (
            "the retry's later clock overwrote the first event's detected_at")
    finally:
        conn.close()


# --------------------------------------------------------------------------
# The presence lookup (#689 §5.2)
# --------------------------------------------------------------------------
def test_c2_an_unanswerable_store_suppresses_every_candidate(ns, monkeypatch):
    """Unknown is treated as PRESENT, never absent. A store that cannot answer
    must not drive an ingest attempt on every run forever — which is what
    returning the candidates as unrecorded would do."""
    import _cctally_core
    from _cctally_db import StatsRebuildDeferred
    glue = ns["_load_sibling"]("_cctally_quota_model")
    candidates = (_transition(ns),)

    def _deferred():
        raise StatsRebuildDeferred("spawned")

    monkeypatch.setattr(_cctally_core, "open_db", _deferred)
    assert glue.unrecorded_rate_change_transitions(candidates) == ()

    def _no_table():
        raise sqlite3.OperationalError(
            "no such table: meter_rate_change_events")

    monkeypatch.setattr(_cctally_core, "open_db", _no_table)
    assert glue.unrecorded_rate_change_transitions(candidates) == ()


def test_c2_a_terminal_latch_suppresses_recovery(ns):
    """A tombstone or a higher revision is terminal. Without this axis the
    lookup re-selects the key every run, `_classify_live_effective_event`
    raises a non-recovery-eligible `CorrectionRebuildRequired`, and the
    command prints its failure line forever."""
    import _cctally_journal as jr
    glue = ns["_load_sibling"]("_cctally_quota_model")
    conn = ns["open_db"]()
    try:
        ctx = _ingest_context(ns, conn)
        t = _transition(ns)
        jr.record_meter_rate_change(
            ctx, t, notify=False, created_at=NOW.isoformat())
        conn.execute("DELETE FROM meter_rate_change_events")
        conn.commit()
        # Active at revision 0 with no row is NOT terminal: the emitter
        # materializes it from the identical event.
        assert glue.unrecorded_rate_change_transitions((t,)) == (t,)
        conn.execute("UPDATE journal_effective_events SET status = 'tombstone'"
                     " WHERE event_id LIKE 'mrc%'")
        conn.commit()
        assert glue.unrecorded_rate_change_transitions((t,)) == ()
        conn.execute(
            "UPDATE journal_effective_events SET status = 'active', rev = 1"
            " WHERE event_id LIKE 'mrc%'")
        conn.commit()
        assert glue.unrecorded_rate_change_transitions((t,)) == ()
    finally:
        conn.close()


# --------------------------------------------------------------------------
# The persistence trigger (§6.5 steps 1-2)
# --------------------------------------------------------------------------
def _frozen_lineage(previous=2_442_620.0, new=1_685_000.0):
    import _lib_quota_lineage as L
    return L.transition_lineage(
        windows=[L.window(None, NOW, until_inclusive=True)], scope="*",
        basis=[], descriptor={
            "provider": "claude", "account_key": "unattributed",
            "effective_from": BOUNDARY, "previous_units_per_point": previous,
            "new_units_per_point": new, "severity": "alarm",
            "detected_at": NOW.isoformat(), "withholding_status": None,
            "detector_input_causes": None, "composition_provenance": None,
            "baseline_withheld_days": None})


def test_c2_a_deferred_stats_rebuild_is_absorbed_rather_than_raised(ns,
                                                                   monkeypatch):
    """The recording path must never turn `cctally quota` into an error: the
    calibration is already persisted and the transition is re-derivable."""
    glue = ns["_load_sibling"]("_cctally_quota_model")
    import _cctally_db
    import _cctally_journal as jr

    def _deferred(**_kwargs):
        raise _cctally_db.StatsEpochRebuildDeferred("spawned")

    monkeypatch.setattr(jr, "run_stats_ingest", _deferred)
    assert glue.record_rate_change_transition(
        _transition(ns), now=NOW) is None


@pytest.mark.parametrize("signal", [KeyboardInterrupt, SystemExit])
def test_c2_an_interrupt_is_not_swallowed_by_the_recording_path(
        ns, monkeypatch, signal):
    """`except BaseException` swallowed `KeyboardInterrupt` and `SystemExit`
    along with the deferral signal it was widened for, so a Ctrl-C during the
    ingest printed "could not record the metering-rate change" and the
    command carried on. The two are different kinds of event: one says this
    store is busy, the other says this process is ending."""
    glue = ns["_load_sibling"]("_cctally_quota_model")
    import _cctally_journal as jr

    def _interrupt(**_kwargs):
        raise signal()

    monkeypatch.setattr(jr, "run_stats_ingest", _interrupt)
    with pytest.raises(signal):
        glue.record_rate_change_transition(_transition(ns), now=NOW)


def test_c2_an_ordinary_store_failure_is_still_absorbed(ns, monkeypatch):
    """The non-vacuity twin: narrowing the catch must not start propagating
    the store errors the docstring promises to absorb."""
    glue = ns["_load_sibling"]("_cctally_quota_model")
    import _cctally_journal as jr

    def _boom(**_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(jr, "run_stats_ingest", _boom)
    assert glue.record_rate_change_transition(
        _transition(ns), now=NOW) is None


# --- Every return path of `persist_and_detect` yields an ITERABLE ---------
#
# The #661 S2 review found the pre-F9 sentinel still in place: an unreadable
# calibration file returned `None, None`, while `cmd_quota` does
# `for transition in transitions:` over the second element. `load_calibrations`
# sets `unreadable=True` on any `OSError` — a permissions problem, an I/O
# error, or a concurrent quarantine rename removing the primary name between
# `exists()` and `read_text()`, which is the race this session's own status
# line port is written to survive. No test reached that path, so every green
# run stayed green over a `TypeError`.

def test_c2_an_unreadable_calibration_yields_an_iterable_second_element(
        ns, monkeypatch):
    glue = ns["_load_sibling"]("_cctally_quota_model")
    monkeypatch.setattr(
        glue, "load_calibrations",
        lambda **_k: glue.LoadedCalibrations(
            glue.empty_calibration_state(), unreadable=True))
    mode = glue.PersistMode(
        kind="automatic", account_key=None, now=NOW, fingerprint="FP",
        regime_start=NOW, coefficient_era="opus-5")
    quarantined, fresh, candidates = glue.persist_and_detect(object(), mode)
    assert quarantined is None
    # The literal consumer, spelled the way `cmd_quota` spells it — for BOTH
    # descriptor collections, because `cmd_quota` iterates both (#689).
    assert [t for t in fresh] == []
    assert [t for t in candidates] == []


def test_c2_an_unreadable_calibration_writes_nothing(ns, monkeypatch):
    """The non-vacuity twin: the early return must still be an early return.

    An iterable second element bought by removing the guard would pass the
    test above and start reducing state over an empty read, which is the
    write this refusal exists to prevent.
    """
    glue = ns["_load_sibling"]("_cctally_quota_model")
    monkeypatch.setattr(
        glue, "load_calibrations",
        lambda **_k: glue.LoadedCalibrations(
            glue.empty_calibration_state(), unreadable=True))
    saved: list = []
    monkeypatch.setattr(glue, "save_calibrations", saved.append)

    def _must_not_run(*_a, **_k):
        raise AssertionError("reduce_state ran over an unreadable file")

    monkeypatch.setattr(glue, "reduce_state", _must_not_run)
    mode = glue.PersistMode(
        kind="automatic", account_key=None, now=NOW, fingerprint="FP",
        regime_start=NOW, coefficient_era="opus-5")
    glue.persist_and_detect(object(), mode)
    assert saved == []


def test_c2_no_return_path_of_persist_and_detect_yields_a_bare_none():
    """Structural, and deliberately not parametrized over the paths a test
    happens to reach.

    A behavioural test proves the ONE path it drives. This reads every
    `return` in the function and refuses a literal `None` in either
    descriptor position, so a future early return added beside the unreadable
    one fails here rather than at a user's terminal. Both positions are
    checked because `cmd_quota` iterates both (#689): the fresh descriptors
    and the persisted candidates.
    """
    import ast
    import pathlib
    source = (pathlib.Path(_cctally_core.__file__).resolve().parent
              / "_cctally_quota_model.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    target = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name == "persist_and_detect")
    returns = [n for n in ast.walk(target) if isinstance(n, ast.Return)]
    assert returns, "persist_and_detect has no return statement"
    for node in returns:
        assert isinstance(node.value, ast.Tuple), (
            f"line {node.lineno}: persist_and_detect returns a non-tuple")
        assert len(node.value.elts) == 3, (
            f"line {node.lineno}: persist_and_detect returns "
            f"{len(node.value.elts)} values, not 3")
        for position, element in enumerate(node.value.elts[1:], start=2):
            assert not (isinstance(element, ast.Constant)
                        and element.value is None), (
                f"line {node.lineno}: persist_and_detect returns None in "
                f"position {position}; cmd_quota iterates it")


def test_c5_the_payload_is_deferred_and_step_six_does_not_dispatch_it(
        ns, monkeypatch):
    """#695: this family's dispatch is returned to the command, so the ledger
    can gate it. Invariant (iv) is untouched — the payload still originates in
    the live context, post-commit."""
    import _cctally_journal as jr
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    _seed_journal()
    result = _record(ns, _transition(ns), notify=True)
    assert dispatched == [], "step 6 dispatched a payload it must defer"
    assert result.alerts == []
    assert len(result.deferred_alerts) == 1
    assert result.deferred_alerts[0]["axis"] == "meter_rate_change"


def test_c5_an_owed_intent_queues_from_the_durable_row(ns, monkeypatch):
    """The #695 repair: the row exists, the notification does not."""
    import _cctally_journal as jr
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", lambda _a: None)
    _seed_journal()
    _record(ns, _transition(ns), notify=False)
    owed = _record(ns, _transition(ns), notify=True, notification_owed=True)
    assert owed.meter_rate_change_result.row_created is False
    assert owed.meter_rate_change_result.notification_queued is True
    assert owed.meter_rate_change_result.notification_decided is True
    payload = owed.deferred_alerts[0]
    assert payload["severity"] == "alarm"
    assert payload["withholding_status"] is None, (
        "a swept alert must not claim a disclosure it never observed")


def test_c5_the_owed_payload_is_rebuilt_from_the_row_not_the_descriptor(
        ns, monkeypatch):
    """The sweep's descriptor carries placeholder rates and an `info`
    severity, because only the IDENTITY is known before the row is read. A
    payload built from that descriptor would publish zeros under the wrong
    severity, so the emitter reads the durable row instead."""
    import _cctally_journal as jr
    mrc = _mrc(ns)
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", lambda _a: None)
    _seed_journal()
    _record(ns, _transition(ns), notify=False)
    placeholder = _transition(
        ns, previous_units_per_point=0.0, new_units_per_point=0.0,
        severity=mrc.SEVERITY_INFO)
    owed = _record(ns, placeholder, notify=True, notification_owed=True)
    payload = owed.deferred_alerts[0]
    assert payload["severity"] == "alarm", (
        "the placeholder severity reached the wire")
    assert payload["previous_units_per_point"] == 2_442_620.0
    assert payload["new_units_per_point"] == 1_685_000.0


def test_c5_an_owed_intent_with_notifications_off_still_decides(
        ns, monkeypatch):
    """Deciding NOT to notify is a decision. Leaving it undecided would make
    the identity owed forever and fire it the moment the toggle flips."""
    import _cctally_journal as jr
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", lambda _a: None)
    _seed_journal()
    _record(ns, _transition(ns), notify=False)
    owed = _record(ns, _transition(ns), notify=False, notification_owed=True)
    assert owed.meter_rate_change_result.notification_queued is False
    assert owed.meter_rate_change_result.notification_decided is True
    assert owed.deferred_alerts == []


# --------------------------------------------------------------------------
# #690 — cross-version authority and the asymmetric fold
# --------------------------------------------------------------------------
def _mrc_evt_v2(ns, transition, *, created_at):
    """The version-2 evt, assembled the way the emitter assembles it."""
    import _lib_journal
    mrc = _mrc(ns)
    return _lib_journal.make_evt(
        kind=mrc.EVT_KIND,
        id=_lib_journal.evt_id(mrc.EVT_ID_PREFIX_V2, *transition.identity()),
        at=created_at,
        payload=mrc.event_payload_v2(transition, created_at=created_at))


def _seed_effective_event(conn, event_id, *, status, rev, event_json):
    conn.execute(
        "INSERT INTO journal_effective_events "
        "(event_id, rev, status, content_hash, batch_id, event_json) "
        "VALUES (?, ?, ?, 'sha256:seeded', NULL, ?)",
        (event_id, rev, status, event_json))
    conn.commit()


@pytest.mark.parametrize("status,rev", [("tombstone", 0)])
def test_690_a_terminal_v1_latch_suppresses_recovery_under_the_v2_prefix(
        ns, status, rev):
    """A tombstone must be terminal for the IDENTITY, not for one prefix.

    Journal selection and correction are keyed on `event_id` alone, so two
    prefixes are two logical events unless the presence check asks about
    both. Without that, a transition an operator terminally suppressed under
    v1 is resurrected the first time a v2-capable binary runs — and the #689
    terminal-latch contract would hold only until the version boundary.
    """
    import _lib_journal
    glue = ns["_load_sibling"]("_cctally_quota_model")
    mrc = _mrc(ns)
    conn = ns["open_db"]()
    try:
        _seed_journal()
        t = _transition(ns)
        # Non-vacuity: with no metadata at all the candidate IS offered, so a
        # suppression below is the latch and not an empty store.
        assert glue.unrecorded_rate_change_transitions((t,)) == (t,)
        _seed_effective_event(
            conn, _lib_journal.evt_id(mrc.EVT_ID_PREFIX, *t.identity()),
            status=status, rev=rev,
            event_json=None if status == "tombstone" else "{}")
        assert glue.unrecorded_rate_change_transitions((t,)) == (), (
            f"a v1 identity terminally latched as status={status!r} rev={rev} "
            "was offered for recording under the v2 prefix")
    finally:
        conn.close()


def _live_v1_record(ns, conn, t):
    """One ACTIVE revision-0 v1 record with its payload retained, no row.

    This is exactly the state `unrecorded_rate_change_transitions` re-offers:
    a store that recorded the identity under a pre-#690 binary and then lost
    the physical row. Built through the real append and the real effective-
    metadata writer so the retained `event_json` is the record convergence
    materializes from, rather than a hand-written stand-in.
    """
    import _cctally_journal as jr
    evt = _mrc_evt(ns, t, created_at=NOW.isoformat())
    jr.append_record(evt, now_utc=NOW)
    jr._record_new_effective_event(conn, evt)
    conn.commit()
    assert _events(conn) == [], "the fixture wrote a physical row"
    return evt


def test_750_a_live_v1_identity_is_re_emitted_under_the_v1_prefix(ns, capsys):
    """#689's recovery route must survive the payload version boundary.

    The v2 id is a different logical event, so emitting under it for an
    identity the journal already holds at v1 appends a second line, leaves
    two active revision-0 records describing one natural key, never reaches
    `_converge_meter_rate_change_row` and prints no diagnostic. The prefix is
    therefore chosen by whether the key holds ANY v1 record, and this is the
    direction where that record is the live one the recovery converges from.
    """
    import _cctally_journal as jr
    import _lib_journal
    conn = ns["open_db"]()
    try:
        ctx = _ingest_context(ns, conn)
        t = _transition(ns)
        _live_v1_record(ns, conn, t)
        lines = _journal_line_count(ns)
        capsys.readouterr()
        assert jr.record_meter_rate_change(
            ctx, t, notify=True,
            created_at="2026-09-05T09:15:00+00:00").row_created is False
        assert _journal_line_count(ns) == lines, (
            "a second logical event was appended for an identity the journal "
            "already holds under the v1 prefix")
        assert len(_events(conn)) == 1, (
            "the missing row was not materialized from the retained event")
        created = conn.execute(
            "SELECT created_at_utc FROM meter_rate_change_events").fetchone()[0]
        assert created == NOW.isoformat(), (
            "the row was materialized from the recovery run's payload rather "
            "than from the RETAINED event")
        assert [d.event_id for d in ctx.conflicts_dropped] == [
            _lib_journal.evt_id(
                _mrc(ns).EVT_ID_PREFIX, *t.identity())], (
            "the withheld emission was not recorded against the v1 id")
        assert "converged the row" in capsys.readouterr().err, (
            "the #689 diagnostic was not printed")
        assert ctx.deferred_alerts == [], (
            "a recovery re-fired a notification for history")
    finally:
        conn.close()


def test_750_an_identity_with_no_record_is_emitted_under_the_v2_prefix(ns):
    """The other direction: a version applies to identities never recorded."""
    import _cctally_journal as jr
    import _lib_journal
    conn = ns["open_db"]()
    try:
        ctx = _ingest_context(ns, conn)
        t = _transition(ns)
        lines = _journal_line_count(ns)
        assert jr.record_meter_rate_change(
            ctx, t, notify=False,
            created_at=NOW.isoformat()).row_created is True
        assert _journal_line_count(ns) == lines + 1, (
            "a new identity did not append exactly one event")
        ids = [row[0] for row in conn.execute(
            "SELECT event_id FROM journal_effective_events "
            "WHERE event_id LIKE 'mrc%'")]
        assert ids == [_lib_journal.evt_id(
            _mrc(ns).EVT_ID_PREFIX_V2, *t.identity())], (
            "a never-recorded identity was not emitted under the v2 prefix")
    finally:
        conn.close()


def test_750_a_tombstoned_v1_identity_is_not_resurrected_under_v2(ns, capsys):
    """The DETECTION-time emit site is not gated by the presence check.

    `unrecorded_rate_change_transitions` files a tombstoned v1 record as
    recorded and never re-offers it, so through the owed sweep the prefix
    choice cannot resurrect anything. `cmd_quota` also calls the emitter
    directly for a freshly detected transition, and that call has no such
    gate. Choosing the prefix by whether the v1 record is LIVE would send
    that emission to the v2 id, where the terminal latch is invisible,
    classify it as new and append a row an operator had suppressed. The
    prefix is therefore chosen by whether ANY v1 record exists, which puts
    every non-live v1 state on the conflict path.

    The tombstone is constructed directly because no supported `db rederive`
    family can target this event kind today, so the state is unreachable
    through a supported operation — which is what makes this defense in
    depth rather than a live defect.
    """
    import _cctally_journal as jr
    import _lib_journal
    conn = ns["open_db"]()
    try:
        ctx = _ingest_context(ns, conn)
        t = _transition(ns)
        v1_eid = _lib_journal.evt_id(_mrc(ns).EVT_ID_PREFIX, *t.identity())
        _seed_effective_event(
            conn, v1_eid, status="tombstone", rev=0, event_json=None)
        lines = _journal_line_count(ns)
        capsys.readouterr()
        result = jr.record_meter_rate_change(
            ctx, t, notify=True, created_at=NOW.isoformat())
        assert result.row_created is False
        assert _events(conn) == [], (
            "a terminally suppressed transition was resurrected as a row")
        assert _journal_line_count(ns) == lines, (
            "a terminally suppressed transition appended a journal line")
        ids = sorted(row[0] for row in conn.execute(
            "SELECT event_id FROM journal_effective_events "
            "WHERE event_id LIKE 'mrc%'"))
        assert ids == [v1_eid], (
            "the emission minted a second logical event under the v2 prefix "
            "for a natural key the journal already holds at v1")
        assert [d.event_id for d in ctx.conflicts_dropped] == [v1_eid], (
            "the withheld emission was not recorded against the v1 id")
        assert ctx.deferred_alerts == [], (
            "a terminally suppressed transition queued a notification")
        assert "withheld a divergent emission" in capsys.readouterr().err, (
            "the withheld-emission diagnostic was not printed")
    finally:
        conn.close()


def _retained_v1_line(ns, t):
    """The encoded v1 record an effective-metadata row retains."""
    import _lib_journal
    return _lib_journal.encode_line(
        _mrc_evt(ns, t, created_at=NOW.isoformat())
    ).decode("utf-8").rstrip("\n")


def _emitter_raise(name):
    """The exception class a parametrized case expects, resolved at call time.

    This module reaches the binary's modules through in-function imports, so
    the classes cannot be named in a `parametrize` list without importing at
    collection time.
    """
    import _cctally_journal as jr
    import _lib_journal
    return {
        "CorrectionRebuildRequired": jr.CorrectionRebuildRequired,
        "JournalProtocolError": _lib_journal.JournalProtocolError,
    }[name]


@pytest.mark.parametrize(
    "status,rev,retained,expected",
    [("active", 1, True, "CorrectionRebuildRequired")],
    ids=["active-rev1"],
)
def test_750_a_non_live_v1_state_raises_rather_than_minting_a_v2_identity(
        ns, status, rev, retained, expected):
    """The two emitter states the prose reasons about but nothing pinned.

    `_v1_rate_change_identity_exists` tests EXISTENCE, so every v1 state that
    is not "active at revision 0 with a retained payload" reaches the emitter
    under the v1 id and raises there rather than being minted afresh under
    the v2 id. Two of those states had no test:

    - a revision ABOVE zero, under either status. `_classify_live_effective_
      event` compares revisions before it compares content, so the candidate's
      revision 0 against a stored revision 1 raises `CorrectionRebuildRequired`
      whatever the stored status is. That signal defaults to
      `recovery_eligible=False` and `run_stats_ingest` re-raises it.
    - ACTIVE at revision 0 with `event_json IS NULL`. The revisions match and
      the content hashes do not, because `_seed_effective_event` stores a
      fixed sentinel hash the candidate cannot reproduce; the emission is
      therefore withheld as a conflict and convergence is attempted, and
      `_effective_event_for_convergence` fails closed on metadata that
      retains no record, raising `JournalProtocolError`. Were the hashes to
      match, the call would classify as a DUPLICATE and insert a row, so the
      seeded hash is what makes this case the conflict it claims to be.

    Both states are constructed directly. The second is not reachable through
    any supported operation, which is precisely why only a test can build it.

    What each case pins is the ABSENCE of the v2 mint: no physical row, no
    appended journal line, no second logical event under the v2 prefix, and
    no queued notification. `CorrectionRebuildRequired` is re-raised in every
    mode and `JournalProtocolError` under `mode="authoritative"`, so both
    discard the whole ingest cycle with the cursor unmoved and nothing this
    emitter would have written survives.
    """
    import _cctally_journal as jr
    import _lib_journal
    conn = ns["open_db"]()
    try:
        ctx = _ingest_context(ns, conn)
        t = _transition(ns)
        v1_eid = _lib_journal.evt_id(_mrc(ns).EVT_ID_PREFIX, *t.identity())
        _seed_effective_event(
            conn, v1_eid, status=status, rev=rev,
            event_json=_retained_v1_line(ns, t) if retained else None)
        lines = _journal_line_count(ns)
        with pytest.raises(_emitter_raise(expected)):
            jr.record_meter_rate_change(
                ctx, t, notify=True, created_at=NOW.isoformat())
        assert _events(conn) == [], (
            "a non-live v1 state materialized a physical row")
        assert _journal_line_count(ns) == lines, (
            "a non-live v1 state appended a journal line")
        ids = sorted(row[0] for row in conn.execute(
            "SELECT event_id FROM journal_effective_events "
            "WHERE event_id LIKE 'mrc%'"))
        assert ids == [v1_eid], (
            "the emission minted a second logical event under the v2 prefix "
            "for a natural key the journal already holds at v1")
        assert ctx.deferred_alerts == [], (
            "a non-live v1 state queued a notification")
    finally:
        conn.close()


def _evidence_row(conn, t):
    return tuple(conn.execute(
        "SELECT withholding_status, detector_input_causes,"
        " composition_provenance, baseline_withheld_days"
        " FROM meter_rate_change_events"
        " WHERE provider=? AND account_key=? AND effective_from=?",
        t.identity()).fetchone())


def _v2_transition(ns):
    return _transition(
        ns, withholding_status="unsupported-model-mix",
        detector_input_causes="[]",
        composition_provenance='["forecast-aggregate"]',
        baseline_withheld_days=3)


EVIDENCE = ("unsupported-model-mix", "[]", '["forecast-aggregate"]', 3)


def test_690_a_v2_record_materializes_its_evidence(ns):
    import _cctally_journal as jr
    conn = ns["open_db"]()
    try:
        t = _v2_transition(ns)
        jr._insert_meter_rate_change(
            conn, _mrc_evt_v2(ns, t, created_at=NOW.isoformat()))
        assert _evidence_row(conn, t) == EVIDENCE
    finally:
        conn.close()


def test_690_the_backfill_never_re_fires_a_notification(ns):
    """The create predicate still means CREATED.

    `_insert_meter_rate_change` returns `cur.rowcount == 1` and that is what
    gates a notification. Written as an `ON CONFLICT DO UPDATE`, the backfill
    would report `rowcount == 1` for an UPDATE too and every replayed
    duplicate would re-fire.
    """
    import _cctally_journal as jr
    conn = ns["open_db"]()
    try:
        t = _v2_transition(ns)
        evt = _mrc_evt_v2(ns, t, created_at=NOW.isoformat())
        assert jr._insert_meter_rate_change(conn, evt) is True
        assert jr._insert_meter_rate_change(conn, evt) is False
        v1 = _mrc_evt(ns, _transition(ns), created_at=NOW.isoformat())
        assert jr._insert_meter_rate_change(conn, v1) is False
    finally:
        conn.close()


# --------------------------------------------------------------------------
# #1015 spec 5.7 — transition supersession: the event, its fold, the lineage
# column, and the handoff recheck
# --------------------------------------------------------------------------
def _supersede(ns, transition, *, at=NOW, corrections=(("op-1", 2),)):
    import _cctally_journal as jr
    return jr.run_stats_ingest(
        mode="authoritative",
        meter_rate_change={
            "supersessions": [{
                "provider": transition.provider,
                "account_key": transition.account_key,
                "effective_from": transition.effective_from,
                "target_event_id": None,
                "fit_lineage": {"legacy": True},
                "corrections": [{"opId": op, "observations": n}
                                for op, n in corrections],
                "superseded_at_utc": at.isoformat()}],
            "created_at": at.isoformat()})


def _supersession_rows(ns):
    conn = ns["open_db"]()
    try:
        return [tuple(r) for r in conn.execute(
            "SELECT provider, account_key, effective_from, reason, "
            "corrections, superseded_at_utc FROM "
            "meter_rate_change_supersessions")]
    finally:
        conn.close()


def _supersession_lines():
    import json
    total = []
    for path in sorted((_cctally_core.APP_DIR / "journal").glob("*.jsonl")):
        for line in path.read_text().splitlines():
            if '"meter_rate_change_supersession"' in line:
                total.append(json.loads(line))
    return total


def test_1015_a_supersession_is_journalled_once_and_survives_a_rebuild(ns):
    """Detects a supersession that is lost on rebuild (the applier is
    missing) or that grows a second line per invocation, and pins the
    one-id-per-identity rule (spec 5.7)."""
    import hashlib
    import _cctally_journal as jr
    _seed_journal()
    t = _transition(ns)
    _record(ns, t)
    _supersede(ns, t)
    _supersede(ns, t, at=NOW + dt.timedelta(hours=1),
               corrections=(("op-2", 1),))
    lines = _supersession_lines()
    assert len(lines) == 1
    digest = hashlib.sha256(
        f"claude|unattributed|{BOUNDARY}".encode()).hexdigest()[:16]
    assert lines[0]["id"] == f"mrcs:{digest}"
    expected = [("claude", "unattributed", BOUNDARY, "reviewed-correction",
                 '[{"observations":2,"opId":"op-1"}]', NOW.isoformat())]
    assert _supersession_rows(ns) == expected
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    assert _supersession_rows(ns) == expected
    # The transition row itself is retained, with its historical values.
    conn = ns["open_db"]()
    try:
        assert _events(conn) == [("claude", "unattributed", BOUNDARY)]
    finally:
        conn.close()


def test_1015_a_superseded_identity_is_never_emitted_or_owed(ns,
                                                              monkeypatch):
    """Detects enforcement holes: the emitter on the fresh and the owed
    route, the presence check and the owed sweep must all treat a
    superseded identity as terminal (spec 5.7)."""
    glue = ns["_load_sibling"]("_cctally_quota_model")
    _seed_journal()
    delivery = glue.seed_delivery_state()
    t = _transition(ns)
    _supersede(ns, t)
    # Fresh route: no row, no journal line.
    result = _record(ns, t, notify=True)
    assert result.meter_rate_change_result.row_created is False
    assert list(result.deferred_alerts) == []
    conn = ns["open_db"]()
    try:
        assert _events(conn) == []
    finally:
        conn.close()
    assert glue.unrecorded_rate_change_transitions((t,)) == ()
    # Owed route over a row recorded before the supersession: settled with
    # no notification queued.
    other = _transition(ns, effective_from="2026-08-26T00:00:00+00:00")
    _record(ns, other)
    assert [o.identity() for o in glue._owed_rate_change_transitions(
        ["unattributed"], delivery, now=NOW)] == [other.identity()]
    _supersede(ns, other)
    assert glue._owed_rate_change_transitions(
        ["unattributed"], delivery, now=NOW) == ()
    owed = _record(ns, other, notify=True, notification_owed=True)
    assert owed.meter_rate_change_result.notification_decided is True
    assert owed.meter_rate_change_result.notification_queued is False
    assert list(owed.deferred_alerts) == []


def test_1015_a_supersession_landing_before_handoff_suppresses_dispatch(
        ns, monkeypatch):
    """Detects a notification handed off for an identity superseded after
    its recording committed: the ledger is claimed, then supersession is
    rechecked, and the decision stays recorded (spec 5.7, R4)."""
    import _cctally_journal as jr
    glue = ns["_load_sibling"]("_cctally_quota_model")
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    monkeypatch.setattr(glue, "rate_change_notifications_enabled",
                        lambda: True)
    _seed_journal()
    delivery = glue.seed_delivery_state()
    t = _transition(ns)
    outcome = glue.record_rate_change_transition(t, now=NOW)
    assert outcome[1], "the recording queued nothing; the test is vacuous"
    _supersede(ns, t)
    claim = glue._settle_rate_change(t, outcome, delivery)
    assert claim == glue._rate_change_delivery().CLAIM_WON
    assert dispatched == []
    assert t.identity() in {tuple(i) for i in glue._rate_change_delivery()
                            .decided_set(glue.load_delivery_state().state)}


def test_1015_a_handoff_under_maintenance_defers_and_stays_owed(
        ns, monkeypatch):
    """Detects a notification handed off without its supersession recheck
    (spec 5.7): while a maintenance owner holds the stats maintenance lock
    exclusively the recheck cannot take its read guard, so the handoff is
    deferred — nothing is dispatched and the identity stays owed — and a
    later run with the lock free and no supersession dispatches it."""
    import fcntl
    import pathlib
    import _cctally_core
    import _cctally_journal as jr
    glue = ns["_load_sibling"]("_cctally_quota_model")
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    monkeypatch.setattr(glue, "rate_change_notifications_enabled",
                        lambda: True)
    _seed_journal()
    delivery = glue.seed_delivery_state()
    t = _transition(ns)
    outcome = glue.record_rate_change_transition(t, now=NOW)
    assert outcome[1], "the recording queued nothing; the test is vacuous"
    lock_path = pathlib.Path(_cctally_core.STATS_LOCK_MAINTENANCE_PATH)
    with open(lock_path, "a+") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        glue._settle_rate_change(t, outcome, delivery)
    assert dispatched == []
    # Owed on the ledger as it now stands on disk, not a stale snapshot.
    owed = glue._owed_rate_change_transitions(
        ["unattributed"], glue.load_delivery_state(), now=NOW)
    assert [o.identity() for o in owed] == [t.identity()]
    # The owed sweep's later run, the lock free: dispatched once, decided.
    [descriptor] = owed
    later = glue.load_delivery_state()
    glue._settle_rate_change(
        descriptor, glue.record_rate_change_transition(
            descriptor, now=NOW, notification_owed=True), later)
    assert len(dispatched) == 1
    assert glue._owed_rate_change_transitions(
        ["unattributed"], glue.load_delivery_state(), now=NOW) == ()


def test_1015_the_lineage_is_folded_and_never_erased(ns):
    """Detects a v2 payload whose frozen lineage is not projected, or a v1
    replay that erases it (spec 5.7: `fit_lineage` column)."""
    import json
    import _cctally_journal as jr
    _seed_journal()
    lineage = _frozen_lineage()
    t = _transition(ns, fit_lineage=lineage)
    conn = ns["open_db"]()
    try:
        ctx = _ingest_context(ns, conn)
        jr.record_meter_rate_change(ctx, t, notify=False,
                                    created_at=NOW.isoformat())
        # A v1 replay of the same identity carries no lineage.
        jr._insert_meter_rate_change(
            conn, _mrc_evt(ns, t, created_at=NOW.isoformat()))
        [(stored,)] = conn.execute(
            "SELECT fit_lineage FROM meter_rate_change_events").fetchall()
    finally:
        conn.close()
    assert json.loads(stored) == lineage
    payload = _mrc(ns).event_payload_v2(t, created_at=NOW.isoformat())
    assert payload["fit_lineage"] == lineage
    assert "fit_lineage" not in _mrc(ns).event_payload(
        t, created_at=NOW.isoformat())
