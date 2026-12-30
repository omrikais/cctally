"""#797/#823/#840 T12 and T13 — the five-hour credit generation and
projection fills (spec 4.9; D3, D6, D11, D12; section 6 T12, T13).

T12. The `(prior_percent, post_percent)` pair check is replaced, for
observations recorded under `detector_policy: 2`, by causal retry identity
plus a per-account, per-window credit generation: the selected effective
five-hour credit's stable event identity and its content revision, with the
no-credit sentinel ``"none"``. The confirmation state records the generation
its baseline and its pending descent were established under, and the
confirmation rechecks it, so

* a genuine same-pair second credit in a distinct ten-minute slot is minted;
* two sources armed from the old generation confirm the descent once;
* a source keeping a pre-credit high cannot arm another credit with it;
* D11: growth observed between arming and a delayed confirmation survives as
  the new generation's baseline (`20 -> 5`, then `10 -> 0`);
* a correction or tombstone of the generation's event makes dependent state
  obsolete;
* two credits in one ten-minute slot stay one;
* #943: every credit records its exact boundary (the arming observation's
  capture second) in a `five_hour_credit_boundaries` companion that does not
  move its generation, a same-slot collision installs no second companion,
  the confirmation state carries the arming capture with its pending
  descent, and a crash between the companion and credit appends or between
  the appends and the commit converges on the credit, its companion and the
  exact-band suppression;
* an observation without `detector_policy` keeps the pair check, and an
  unsupported or malformed value withholds that observation's detector step.

T13. A projection-filled axis of a status-line publication is not a reading
of its source: the whole source-local step is skipped for it (both axes, the
weekly debounce included), while a genuine candidate still cancels.

Every trace is compared live, rebuilt, rederived and completed (the
completing rebuild of a deleted index replays every admitted input through
its scratch), by `collections.Counter` and against literal expected outcomes.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import sys
import time

import pytest

import _outcome_quarantine_trace as T
from conftest import load_script, redirect_paths

NOW = 1791417600  # 2026-10-08T00:00:00Z, a ten-minute boundary
WEEK_END = NOW + 3 * 86400
FIVE_END = NOW + 3 * 3600
MISSING = object()
UTC = dt.timezone.utc


def _iso(epoch: int) -> str:
    return dt.datetime.fromtimestamp(int(epoch), UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _slot(offset: int) -> str:
    """The `effective_reset_at_utc` spelling of a ten-minute slot."""
    return dt.datetime.fromtimestamp(NOW + offset, UTC).isoformat(
        timespec="seconds")


@pytest.fixture
def app(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("CCTALLY_TEST_PIN_CAPTURE", "1")
    monkeypatch.setattr(time, "time", lambda: float(NOW))
    monkeypatch.setenv("CCTALLY_AS_OF", _iso(NOW))
    cctally = sys.modules["cctally"]
    monkeypatch.setattr(cctally, "_nudge_dashboard_repaint", lambda: None)
    cctally.open_db().close()
    T.retain_session_input(cctally, "A")
    T.identity("A")
    return cctally


def _key(name="A"):
    import _lib_accounts
    return _lib_accounts.account_key("claude", name)


def _five_key(app):
    return int(app._canonical_5h_window_key(FIVE_END))


def _week_key():
    import _cctally_core as core
    return int(core._normalize_week_boundary_dt(
        dt.datetime.fromtimestamp(WEEK_END, UTC)).timestamp())


def _plan(app, at, *, weekly, five, weekly_kind="candidate",
          five_kind="candidate", detector=2, fold=1):
    """A frozen status-line publication plan (the fields
    `record_usage_bound` reads), with per-axis provenance kinds."""
    account = _key()

    def axis(kind, window):
        doc = {"kind": kind, "account": account, "window": window}
        if kind == "candidate":
            doc["token"] = "t" * 8
        elif kind == "projection":
            doc["logicalResetGeneration"] = "none"
        else:
            doc["controlGeneration"] = 1
        return doc

    provenance = {"sevenDay": axis(weekly_kind, _week_key())}
    if five is not None:
        provenance["fiveHour"] = axis(five_kind, _five_key(app))
    plan = {"capturedAt": NOW + at, "fiveHourWindowKey": None,
            "provenance": provenance}
    if fold is not MISSING:
        plan["foldPolicy"] = fold
    if detector is not MISSING:
        plan["detectorPolicy"] = detector
    plan["publicationId"] = hashlib.sha256(json.dumps(
        [at, weekly, five, weekly_kind, five_kind, repr(detector)]
    ).encode()).hexdigest()
    return plan


def _tick(app, monkeypatch, at, five, *, weekly=40.0, source="api",
          plan=None, ingest=True):
    """One bound reading at ``NOW + at``. ``plan`` (a dict of `_plan`
    keyword arguments) records it as a status-line publication."""
    import _cctally_journal as jr
    import _cctally_statusline as sl
    monkeypatch.setattr(time, "time", lambda: float(NOW + at))
    monkeypatch.setenv("CCTALLY_AS_OF", _iso(NOW + at))
    T.identity("A")
    args = argparse.Namespace(
        percent=weekly, resets_at=str(WEEK_END), five_hour_percent=five,
        five_hour_resets_at=None if five is None else str(FIVE_END),
        source=source)
    publication = None
    if plan is not None:
        publication = _plan(app, at, weekly=weekly, five=five, **plan)
    with monkeypatch.context() as patch:
        if not ingest:
            patch.setattr(jr, "run_stats_ingest", lambda **_kw: jr.IngestResult(
                ran=False, consumed=0, malformed=0, events_emitted=0,
                alerts=[]))
        rc = app.record_usage_bound(
            args, binding=sl._capture_binding(), nudge_dashboard=False,
            publication=publication)
    assert rc == 0, rc


def _run(app, monkeypatch, steps, **kwargs):
    for step in steps:
        at, five, source = step[:3]
        extra = dict(step[3]) if len(step) > 3 else {}
        _tick(app, monkeypatch, at, five, source=source, **extra, **kwargs)


def _credits(app) -> collections.Counter:
    rows = T._rows(app, "SELECT account_key, prior_percent, post_percent, "
                        "effective_reset_at_utc FROM five_hour_reset_events")
    return collections.Counter(
        (r["account_key"], round(r["prior_percent"], 1),
         round(r["post_percent"], 1), r["effective_reset_at_utc"])
        for r in rows)


def _boundaries(app) -> collections.Counter:
    rows = T._rows(app, "SELECT account_key, effective_reset_at_utc, "
                        "boundary_at_utc FROM five_hour_credit_boundaries")
    return collections.Counter(
        (r["account_key"], r["effective_reset_at_utc"], r["boundary_at_utc"])
        for r in rows)


def _credits_and_boundaries(app):
    return _credits(app), _boundaries(app)


def _state(app, source):
    rows = T._rows(
        app, "SELECT baseline_pct, pending_low_pct, pending_at_utc, "
             "pending_observation_id, baseline_observation_id, "
             "baseline_generation, pending_generation, pending_position, "
             "pending_captured_at_utc "
             "FROM five_hour_credit_confirmation_state "
             f"WHERE source = '{source}'")
    return rows[0] if rows else None


def _worlds(app, read=_credits):
    """Live, rebuilt, rederived and completed outcome multisets."""
    import _cctally_core as core
    worlds = {"live": read(app)}
    T.rebuild(app)
    worlds["rebuilt"] = read(app)
    T.rederive(app)
    worlds["rederived"] = read(app)
    for suffix in ("", "-journal", "-wal", "-shm"):
        path = core.DB_PATH.with_name(core.DB_PATH.name + suffix)
        if path.exists():
            path.unlink()
    T.rebuild(app)
    worlds["completed"] = read(app)
    return worlds


def _assert_worlds(worlds, expected):
    for name, found in worlds.items():
        assert found == expected, (name, found)


def _expected(*credits):
    return collections.Counter((_key(),) + c for c in credits)


# --------------------------------------------------------------------------
# detector policy (D12)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("payload, policy", [
    ({}, "historical"),
    ({"detector_policy": 2}, "v2"),
    ({"detector_policy": 3}, "unsupported"),
    ({"detector_policy": "2"}, "unsupported"),
    ({"detector_policy": True}, "unsupported"),
    ({"detector_policy": 2.0}, "unsupported"),
    ({"detector_policy": None}, "unsupported"),
    ({"detector_policy": 1}, "unsupported"),
])
def test_detector_policy_of(payload, policy):
    import _cctally_journal as jr
    assert jr.DETECTOR_POLICY_KEY == "detector_policy"
    assert jr.PLAN_DETECTOR_POLICY_KEY == "detectorPolicy"
    assert jr.DETECTOR_POLICY == 2
    assert jr.detector_policy_of(payload) == policy


def _usage_payloads():
    return [rec["payload"] for rec in T.journal_records()
            if rec.get("t") == "obs" and rec.get("src") == "record-usage"]


def test_new_observations_carry_detector_policy_2_beside_fold_policy_1(
        app, monkeypatch):
    _tick(app, monkeypatch, 0, 20.0)
    (payload,) = _usage_payloads()
    assert payload["fold_policy"] == 1
    assert payload["detector_policy"] == 2


def _valid_plan_document(app):
    import _cctally_statusline as sl
    binding = sl._capture_binding()
    week = _week_key()
    return {
        "publicationId": "a" * 64, "capturedAt": NOW,
        "binding": binding.document(),
        "sevenDay": {"percent": 40.0, "rawResetsAt": WEEK_END,
                     "canonicalKey": week},
        "fiveHour": None, "fiveHourWindowKey": None,
        "provenance": {"sevenDay": {"kind": "candidate", "account": _key(),
                                    "window": week}},
        "control": None, "journalHighWater": None, "intakeSequence": 0,
    }, binding.account_key


@pytest.mark.parametrize("extra", [
    {}, {"foldPolicy": 1, "detectorPolicy": 2}])
def test_the_strict_plan_validator_accepts_the_detector_policy(app, extra):
    import _cctally_statusline as sl
    doc, account = _valid_plan_document(app)
    doc.update(extra)
    assert sl._validate_publication(doc, account_key=account) == doc


@pytest.mark.parametrize("value", [3, True])
def test_the_strict_plan_validator_rejects_another_detector_policy(app, value):
    import _cctally_statusline as sl
    import _lib_statusline_candidates as candidates
    doc, account = _valid_plan_document(app)
    doc.update({"foldPolicy": 1, "detectorPolicy": value})
    with pytest.raises(candidates.StateValidationError):
        sl._validate_publication(doc, account_key=account)


# --------------------------------------------------------------------------
# the generation-aware kernel
# --------------------------------------------------------------------------

def _plan_kernel(**kwargs):
    import _lib_record as R
    base = dict(baseline_pct=20.0, pending_low_pct=None,
                pending_observation_id=None, new_pct=5.0,
                observation_id="o:new", drop_threshold=5.0, window_live=True)
    base.update(kwargs)
    return R.plan_five_hour_source_local_credit(**base)


def test_kernel_obsolete_baseline_sets_a_new_baseline_instead_of_arming():
    import _lib_record as R
    decision = _plan_kernel(generation="g2", baseline_generation="g1")
    assert decision.action == R.FIVE_HOUR_SET_BASELINE
    assert decision.baseline_pct == 5.0


def test_kernel_obsolete_pending_descent_cannot_confirm():
    import _lib_record as R
    decision = _plan_kernel(
        pending_low_pct=5.0, pending_observation_id="o:arm", new_pct=6.0,
        generation="g2", baseline_generation="g1", pending_generation="g1")
    assert decision.action == R.FIVE_HOUR_SET_BASELINE
    assert decision.baseline_pct == 6.0


def test_kernel_current_generation_and_unstamped_state_keep_their_rules():
    import _lib_record as R
    assert _plan_kernel(generation="g1", baseline_generation="g1"
                        ).action == R.FIVE_HOUR_ARM
    assert _plan_kernel(generation="g1").action == R.FIVE_HOUR_ARM
    confirm = _plan_kernel(
        pending_low_pct=5.0, pending_observation_id="o:arm", new_pct=6.0,
        generation="g1", baseline_generation="g1", pending_generation="g1")
    assert (confirm.action, confirm.credit_prior_pct, confirm.credit_post_pct
            ) == (R.FIVE_HOUR_CONFIRM, 20.0, 5.0)
    # The historical detector passes no generation at all.
    assert _plan_kernel(baseline_generation="g1").action == R.FIVE_HOUR_ARM


def test_generation_is_event_identity_at_content_revision(app, monkeypatch):
    import _cctally_record as rec
    import _lib_journal as J
    conn = app.open_db()
    try:
        assert rec.five_hour_credit_generation(
            conn, _five_key(app), account_key=_key()) == "none"
    finally:
        conn.close()
    _run(app, monkeypatch, [(0, 20.0, "api"), (60, 5.0, "api"),
                            (120, 6.0, "api")])
    conn = app.open_db()
    try:
        generation = rec.five_hour_credit_generation(
            conn, _five_key(app), account_key=_key())
        identity = J.evt_id("fhc", _key(), _five_key(app), _slot(0))
        assert generation.startswith(identity + "@")
        # #943: the companion is not part of the generation. Detects a
        # boundary write (or its absence) re-labelling the credit, which
        # would make every source's dependent state obsolete.
        assert conn.execute(
            "SELECT COUNT(*) FROM five_hour_credit_boundaries").fetchone()[0] == 1
        conn.execute("UPDATE five_hour_credit_boundaries "
                     "SET boundary_at_utc = '2026-10-08T00:05:00+00:00'")
        assert rec.five_hour_credit_generation(
            conn, _five_key(app), account_key=_key()) == generation
        conn.execute("DELETE FROM five_hour_credit_boundaries")
        assert rec.five_hour_credit_generation(
            conn, _five_key(app), account_key=_key()) == generation
        conn.execute("UPDATE five_hour_reset_events SET post_percent = 4")
        changed = rec.five_hour_credit_generation(
            conn, _five_key(app), account_key=_key())
        assert changed.startswith(identity + "@") and changed != generation
    finally:
        conn.close()


# --------------------------------------------------------------------------
# T12 traces
# --------------------------------------------------------------------------

def test_t12_genuine_same_pair_second_credit_is_minted(app, monkeypatch):
    """RED on the parent: its pair check absorbs the second `20 -> 5`."""
    _run(app, monkeypatch, [
        (0, 20.0, "api"), (60, 5.0, "api"), (120, 6.0, "api"),
        (300, 20.0, "api"), (660, 5.0, "api"), (720, 6.0, "api")])
    # #943: each stacked credit gets its own companion, bounded at its own
    # arming capture (detects a second credit sharing or lacking one).
    _assert_worlds(_worlds(app, _credits_and_boundaries), (
        _expected((20.0, 5.0, _slot(0)), (20.0, 5.0, _slot(600))),
        collections.Counter({(_key(), _slot(0), _slot(60)): 1,
                             (_key(), _slot(600), _slot(660)): 1})))


def test_t12_a_pre_credit_high_cannot_arm_another_credit(app, monkeypatch):
    """RED on the parent: statusline's obsolete 20 arms `20 -> 6`."""
    _run(app, monkeypatch, [
        (0, 20.0, "api"), (30, 20.0, "statusline"), (60, 5.0, "api"),
        (120, 6.0, "api"), (660, 6.0, "statusline"),
        (720, 5.5, "statusline")])
    _assert_worlds(_worlds(app), _expected((20.0, 5.0, _slot(0))))


# --------------------------------------------------------------------------
# T13 projection fills
# --------------------------------------------------------------------------

CANDIDATE = {"plan": {}}
FIVE_FILLED = {"plan": {"five_kind": "projection"}, "weekly": 41.0}


def test_t13_completion_executes_the_same_policy(app, monkeypatch):
    """Every reading appended without its ingest: the completing rebuild
    derives them all under their own recorded policy."""
    import _cctally_core as core
    _run(app, monkeypatch, [(0, 20.0, "statusline", CANDIDATE),
                            (60, 5.0, "statusline", CANDIDATE),
                            (180, 20.0, "statusline", FIVE_FILLED),
                            (240, 6.0, "statusline",
                             {"plan": {}, "weekly": 41.0})], ingest=False)
    for suffix in ("", "-journal", "-wal", "-shm"):
        path = core.DB_PATH.with_name(core.DB_PATH.name + suffix)
        if path.exists():
            path.unlink()
    T.rebuild(app)
    assert _credits(app) == _expected((20.0, 5.0, _slot(0)))


# --------------------------------------------------------------------------
# #943: the arming capture and the exact boundary
# --------------------------------------------------------------------------

def test_943_the_arming_capture_travels_with_the_pending_descent(
        app, monkeypatch):
    """Detects the new `pending_captured_at_utc` column dropped or split
    from `pending_at_utc` / `pending_position` by a state rewrite: the
    historical contributor's pending descent is carried across a v2 credit
    by the mixed rebase (it was recorded without a generation, so it is
    stamped with the old one), and a later confirmation of it would then
    have no boundary and be withheld as no pending descent at all."""
    historical = {"plan": {"detector": MISSING}}
    _run(app, monkeypatch, [
        (0, 20.0, "statusline", historical), (30, 20.0, "api"),
        (60, 5.0, "statusline", historical), (90, 4.0, "api")])
    armed = _state(app, "statusline")
    assert armed["pending_low_pct"] == 5.0
    assert armed["pending_captured_at_utc"] == _slot(60)
    assert _state(app, "api")["pending_captured_at_utc"] == _slot(90)
    _run(app, monkeypatch, [(150, 5.0, "api")])
    assert _credits(app) == _expected((20.0, 4.0, _slot(0)))
    carried = _state(app, "statusline")
    for column in ("pending_low_pct", "pending_at_utc", "pending_position",
                   "pending_captured_at_utc"):
        assert carried[column] == armed[column], column
    # The rebase's second branch ran: the generation-less historical state
    # was stamped with the old generation (the no-credit sentinel).
    assert armed["baseline_generation"] is None
    assert carried["baseline_generation"] == "none"
    confirmed = _state(app, "api")
    assert (confirmed["pending_at_utc"], confirmed["pending_position"],
            confirmed["pending_captured_at_utc"]) == (None, None, None)


def _snapshot_rows(app):
    return {
        int(dt.datetime.fromisoformat(
            r["captured_at_utc"].replace("Z", "+00:00")).timestamp()) - NOW:
        (r["five_hour_percent"], r["journal_id"])
        for r in T._rows(app, "SELECT captured_at_utc, five_hour_percent, "
                              "journal_id FROM weekly_usage_snapshots")}


def _credit_suppressions():
    return [(r.get("payload") or {}).get("suppression") or []
            for r in T.journal_records() if r.get("t") == "evt"
            and (r.get("payload") or {}).get("kind") == "five_hour_credit"]


def _crash_between_companion_and_credit(jr):
    """Raise as the credit's evt is about to be appended, after its `fhcb`
    companion (order 29) was appended and fsync'd."""
    original = jr._emit_harvest_row

    def emit(ctx, spec, row):
        if spec.kind == "five_hour_credit":
            raise RuntimeError("simulated crash between fhcb and fhc")
        return original(ctx, spec, row)
    return "_emit_harvest_row", emit


def _crash_between_appends_and_commit(jr):
    """Raise at the cursor advance, after every harvest evt was appended and
    before the cycle commits."""
    def boom(conn, segment, offset):
        raise RuntimeError("simulated crash before commit")
    return "_write_cursor", boom


@pytest.mark.parametrize("crash", [
    _crash_between_companion_and_credit, _crash_between_appends_and_commit,
], ids=["fhcb-then-crash", "appends-then-crash"])
def test_943_a_crashed_confirm_converges_on_credit_companion_and_band(
        app, monkeypatch, crash):
    """Detects a crash of the confirming cycle losing the companion, minting
    a second one, or replaying a suppression that is not the exact band.

    Trace: a genuine 38 at +60 inside the slot, a descent armed at +240
    (its reading clamped to 38, a stale replica), confirmed at +360. Only
    the +240 row is in the exact band; the +60 peak is kept. The confirm's
    cycle crashes (rolled back), then an ordinary ingest recovers: step 4a
    folds the orphaned `fhcb` (and in the second case the `fhc` with its
    suppression), and the re-run confirm either inserts the credit (first
    case) or finds it already folded, when its rowcount gate runs no cleanup
    (second case)."""
    import _cctally_journal as jr
    _run(app, monkeypatch, [(0, 30.0, "api", {"weekly": 10.0}),
                            (60, 38.0, "api", {"weekly": 11.0}),
                            (240, 2.0, "api", {"weekly": 12.0})])
    before = _snapshot_rows(app)
    assert before[60][0] == 38.0 and before[240][0] == 38.0, before
    peak_ref, replica_ref = before[60][1], before[240][1]
    _tick(app, monkeypatch, 360, 3.0, weekly=12.5, ingest=False)
    name, broken = crash(jr)
    original = getattr(jr, name)
    setattr(jr, name, broken)
    try:
        with pytest.raises(RuntimeError, match="simulated crash"):
            T.ingest(app)
    finally:
        setattr(jr, name, original)
    assert _credits(app) == collections.Counter()
    T.ingest(app)

    expected = (_expected((38.0, 2.0, _slot(0))),
                collections.Counter({(_key(), _slot(0), _slot(240)): 1}))

    def check(label):
        assert _credits_and_boundaries(app) == expected, label
        rows = _snapshot_rows(app)
        assert rows[60] == (38.0, peak_ref), (label, rows)
        assert rows.get(240, (None,))[0] is None, (label, rows)
        assert rows[360][0] == 3.0, (label, rows)
        suppressions = _credit_suppressions()
        assert suppressions and all(
            s == [replica_ref] for s in suppressions), (label, suppressions)

    check("recovered")
    T.rebuild(app)
    check("rebuilt")
