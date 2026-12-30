"""#948 — per-axis automatic recovery from the outcome quarantine through the
real writers (spec 6.4, 6.6–6.10; T2 and T6 of spec 10). Rewritten from the
#825/#832 F14 certificate cases.

Recovery of one (account, axis) needs, in journal order after the trigger:
an `outcome_authority_completion` the authoritative OAuth writer appends once
its reconciliation committed (coverage), a qualifying first entry of a fresh
period (the witness), and the `outcome_axis_release` the writer of that
witness appends in the same selected-state critical section. Outcomes and
drop consensus of that axis open at the release position, in live ingest and
in every replay.

(a) A full recovery mints exactly what the no-exclusion reference mints, and
    the state is identical after ingest, rebuild and rederive (T6: the A1
    excluded-only schedule recovers outcomes and drops at one position).
(b) No completed authority, an incomplete reconciliation, an implausible
    OAuth reading, a stale witness and a renewed trigger release nothing.
(c) A weekly-only OAuth reading covers weekly only; a later two-axis reading
    supplements five-hour, which recovers on its own fresh period.
(d) A crash between the witness and its release is resumed by the next
    writer before its own append.
(e) Revocation after a release: a backdated reading, a renewed trigger, a
    legacy spool change, a manual `record-credit`, a real `db rederive`
    correction and a non-inert fallback.

The witness predicates themselves (each clause, capture order, X7, C7,
retained lows, reviewed holds) are pinned in tests/test_outcome_quarantine_kernel.py.
"""
import json

import pytest

import _outcome_quarantine_trace as T

E0 = "2026-10-12T12:00:00Z"
F0 = "2026-10-09T14:00:00Z"
W_END = "2026-10-19T13:00:00Z"
W_FIVE = "2026-10-12T18:00:00Z"
WEEKLY, FIVE = "sevenDay", "fiveHour"


def cur(at, weekly, *, end=W_END, five=None, five_end=W_FIVE, account="A",
        **extra):
    values = dict(at=at, weekly=weekly, week_end=end, account=account, **extra)
    if five is not None:
        values.update(five=five, five_end=five_end)
    return ("current", values)


def oauth(at, weekly, *, end=E0, five=None, five_end=F0, account="A", **extra):
    values = dict(at=at, weekly=weekly, week_end=end, account=account, **extra)
    if five is not None:
        values.update(five=five, five_end=five_end)
    return ("oauth", values)


PREFIX = [cur("2026-10-09T10:00:00Z", 30, end=E0, five=40, five_end=F0)]
TRIGGER = ("legacy", dict(at="2026-10-09T10:05:00Z", weekly=50, week_end=E0,
                          five=60, five_end=F0, account="B"))
#: The automatic OAuth reconciliation after the trigger: covers both axes.
COVER = oauth("2026-10-09T10:10:00Z", 31, five=41)
WITNESS = cur("2026-10-12T13:00:00Z", 20, five=70)
#: Every automatic outcome class after the witness, with a held row inside.
GENUINE = [
    cur("2026-10-12T13:10:00Z", 20, five=20),   # five-hour arm
    cur("2026-10-12T13:20:00Z", 20, five=20),   # five-hour credit
    cur("2026-10-12T13:30:00Z", 0, five=20),    # reset-to-zero arm
    cur("2026-10-12T13:40:00Z", 0, five=20),    # reset-to-zero confirm
    cur("2026-10-12T13:50:00Z", 60, five=20),
    cur("2026-10-12T13:55:00Z", 55, five=25),   # weekly held, five-hour grew
    cur("2026-10-12T14:00:00Z", 30, five=25),   # >=25 pp fire
    cur("2026-10-12T14:10:00Z", 70, five=25),
    cur("2026-10-12T14:20:00Z", 10, end="2026-10-20T14:00:00Z", five=25),
]
FURTHER = (cur("2026-10-12T14:30:00Z", 12, end="2026-10-20T14:00:00Z", five=26),
           cur("2026-10-12T14:40:00Z", 13, end="2026-10-20T14:00:00Z", five=27))


@pytest.fixture
def app(monkeypatch, tmp_path):
    return T.make_app(monkeypatch, tmp_path)


def _reference_outcomes(monkeypatch, tmp_path, steps):
    ref = T.make_app(monkeypatch, tmp_path / "reference")
    T.run_steps(ref, monkeypatch, steps)
    return T.outcomes(ref)


def _releases(name="A"):
    key = T.account_key_of(name)
    return [(op["payload"]["axis"], op["payload"]["witness"])
            for op in T.ops_of_kind("outcome_axis_release")
            if op["payload"]["account"] == key]


def _completions(name="A"):
    key = T.account_key_of(name)
    return [tuple(op["payload"]["axes"])
            for op in T.ops_of_kind("outcome_authority_completion")
            if op["payload"]["account"] == key]


def _report_axes(app, name="A"):
    key = T.account_key_of(name)
    for row in T.quarantine_report(app)["accounts"]:
        if row["account"] == key:
            return row["axes"]
    raise AssertionError((name, T.quarantine_report(app)))


def _obs_id_captured_at(at):
    for rec in T.journal_records():
        if (rec.get("t") == "obs"
                and (rec.get("payload") or {}).get("captured_at") == at):
            return rec["id"]
    raise AssertionError(at)


def _descent(base, five_end):
    """A genuine same-source five-hour descent and confirmation in a fresh
    window (the first reading's changed weekly value makes it materialize)."""
    return [
        cur(T.iso(base), 80, five=70, five_end=five_end),
        cur(T.iso(base + 60), 80, five=10, five_end=five_end),
        cur(T.iso(base + 120), 80, five=10, five_end=five_end),
    ]


def _five_hour_withheld_after(app, monkeypatch, start):
    """Whether a genuine five-hour descent after ``start`` mints nothing."""
    base = T.epoch(start)
    before = T.outcomes(app)
    T.run_steps(app, monkeypatch, _descent(base, T.iso(base + 4 * 3600)))
    return T.outcomes(app)["five_hour"] == before["five_hour"]


def _assert_withheld_after(app, monkeypatch, start):
    assert _five_hour_withheld_after(app, monkeypatch, start)
    assert T.axis_allowed(app, "A")[FIVE] is False


def _recovered(app, monkeypatch):
    T.run_steps(app, monkeypatch, PREFIX + [TRIGGER, COVER, WITNESS])
    assert T.axis_allowed(app, "A") == {WEEKLY: True, FIVE: True}


# --------------------------------------------------------------------------
# (a) a full recovery, through maintenance (T2 endpoint, T6)
# --------------------------------------------------------------------------

def test_a_recovery_mints_exactly_what_the_reference_mints(app, monkeypatch, tmp_path):
    T.run_trace(app, monkeypatch, PREFIX + [TRIGGER])
    assert T.axis_allowed(app, "A") == {WEEKLY: False, FIVE: False}
    T.run_steps(app, monkeypatch, [COVER])
    assert _completions() == [(WEEKLY, FIVE)], "one op covers both axes"
    assert T.account_quarantined(app, "A"), "coverage alone releases nothing"
    T.run_steps(app, monkeypatch, [WITNESS])
    witness = _obs_id_captured_at(WITNESS[1]["at"])
    assert sorted(_releases()) == [(FIVE, witness), (WEEKLY, witness)]
    assert T.axis_allowed(app, "A") == {WEEKLY: True, FIVE: True}
    assert T.account_quarantined(app, "B"), "recovery is account-local"
    axes = _report_axes(app)
    assert {a: axes[a]["state"] for a in axes} == {
        WEEKLY: "recovered", FIVE: "recovered"}
    T.run_steps(app, monkeypatch, GENUINE)
    result = T.continue_through_maintenance(app, monkeypatch, further=FURTHER)
    assert result["live_state"] == result["rebuilt_state"]
    assert result["after_rebuild_state"] == result["rederived_state"]
    assert T.axis_allowed(app, "A") == {WEEKLY: True, FIVE: True}
    # The no-exclusion reference run of the same readings, in its own store
    # (built last: building it re-points the module paths).
    reference = _reference_outcomes(
        monkeypatch, tmp_path,
        PREFIX + [COVER, WITNESS] + GENUINE + list(FURTHER))
    assert T.outcome_count(reference) == 4, reference  # non-vacuous
    assert result["after_rederive"] == reference
    assert result["live"]["five_hour"] and result["live"]["in_place"]
    assert result["live"]["transitions"]


def test_876_a_paused_five_hour_axis_holds_its_closes_until_the_release(
        app, monkeypatch):
    """Detects a five-hour block closed for good while its account's
    five-hour axis is paused, and one that never closes because a released
    trigger is still on record: the reading that witnesses the recovery still
    runs closed, and the next one through the real record path closes the
    block with the usage after its last reading."""
    import argparse
    T.identity("A")
    T.retain_session_input(app, "A")
    cache = app.open_cache_db()
    cache.execute("UPDATE session_entries SET timestamp_utc = ?",
                  ("2026-10-09T12:00:00Z",))
    cache.commit()
    cache.close()

    def block():
        conn = app.open_db()
        try:
            return conn.execute(
                "SELECT is_closed, total_output_tokens, "
                "       json_extract(pricing_provenance_json, '$.costBasis') "
                "  FROM five_hour_blocks WHERE account_key = ? "
                "   AND five_hour_window_key = ?",
                (T.account_key_of("A"), T.epoch(F0))).fetchone()
        finally:
            conn.close()

    _recovered(app, monkeypatch)
    assert tuple(block()) == (0, 0, None)
    T.set_clock(monkeypatch, "2026-10-12T13:10:00Z")
    assert app.cmd_record_usage(argparse.Namespace(
        percent=21, resets_at=str(T.epoch(W_END)), five_hour_percent=71,
        five_hour_resets_at=str(T.epoch(W_FIVE)), source="statusline"),
        nudge_dashboard=False) == 0
    assert T.quarantine_report(app)["accounts"], "non-vacuity: still on record"
    assert tuple(block()) == (1, 10, "windowEnd")


# --------------------------------------------------------------------------
# (b) nothing releases without completed authority and a fresh witness
# --------------------------------------------------------------------------

def test_b_a_witness_without_completed_authority_releases_nothing(
        app, monkeypatch):
    T.run_steps(app, monkeypatch, PREFIX + [TRIGGER, WITNESS])
    assert _releases() == []
    axes = _report_axes(app)
    assert {a: axes[a]["waitingFor"] for a in axes} == {
        WEEKLY: "usage-refresh", FIVE: "usage-refresh"}
    _assert_withheld_after(app, monkeypatch, "2026-10-12T19:00:00Z")


def test_b_a_stale_witness_keeps_its_axis_paused(app, monkeypatch):
    """A reading naming the old week is no weekly witness, while it is the
    first entry of a fresh five-hour window: only five-hour releases."""
    T.run_steps(app, monkeypatch, PREFIX + [TRIGGER, COVER])
    T.run_steps(app, monkeypatch, [cur("2026-10-09T15:00:00Z", 32, end=E0,
                                       five=10,
                                       five_end="2026-10-09T20:00:00Z")])
    assert [axis for axis, _ in _releases()] == [FIVE]
    assert T.axis_allowed(app, "A") == {WEEKLY: False, FIVE: True}


# --------------------------------------------------------------------------
# (d) a crash between the witness and its release
# --------------------------------------------------------------------------

def test_d_the_next_writer_resumes_a_release_lost_to_a_crash(
        app, monkeypatch, tmp_path):
    import _cctally_quarantine as G
    T.run_steps(app, monkeypatch, PREFIX + [TRIGGER, COVER])
    real = G.run_release_step
    calls = []

    def crash_after_witness(account_key):
        # The record path runs the step before each append (resume) and
        # after it (live); the process dies before the live release.
        calls.append(account_key)
        if len(calls) % 2 == 0:
            return []   # the process died before the release append
        return real(account_key)

    monkeypatch.setattr(G, "run_release_step", crash_after_witness)
    T.run_steps(app, monkeypatch, [WITNESS])
    assert _releases() == []
    axes = _report_axes(app)
    witnessed = WITNESS[1]["at"]
    assert all(axes[a]["notBefore"] is None or axes[a]["notBefore"] <= witnessed
               for a in axes), (
        "a witness awaiting its resumed release shows no future notBefore",
        axes)
    monkeypatch.setattr(G, "run_release_step", real)
    T.run_steps(app, monkeypatch, GENUINE[:2])
    witness = _obs_id_captured_at(WITNESS[1]["at"])
    assert sorted(_releases()) == [(FIVE, witness), (WEEKLY, witness)]
    # The release precedes the resuming writer's own observation.
    ids = [rec["id"] for rec in T.journal_records()]
    release_at = max(ids.index(op["id"])
                     for op in T.ops_of_kind("outcome_axis_release"))
    assert release_at < ids.index(_obs_id_captured_at(GENUINE[0][1]["at"]))
    assert len(T.outcomes(app)["five_hour"]) == 1
    reference = _reference_outcomes(
        monkeypatch, tmp_path, PREFIX + [COVER, WITNESS] + GENUINE[:2])
    assert T.outcomes(app)["five_hour"] == reference["five_hour"]


# --------------------------------------------------------------------------
# (e) revocation after a release
# --------------------------------------------------------------------------

def test_e_a_backdated_weekly_reading_revokes(app, monkeypatch):
    _recovered(app, monkeypatch)
    # Weekly ingress admits resets up to 30 days in the past.
    T.run_steps(app, monkeypatch, [cur("2026-10-12T13:05:00Z", 30, end=E0,
                                       five=70)])
    assert T.axis_allowed(app, "A")[WEEKLY] is False
    assert _report_axes(app)[WEEKLY]["revocation"] == "backward-key"


def test_e_a_manual_record_credit_revokes_weekly(app, monkeypatch):
    _recovered(app, monkeypatch)
    T.set_clock(monkeypatch, "2026-10-12T13:05:00Z")
    T.identity("A")
    args = app.build_parser().parse_args(["record-credit", "--to", "5", "--yes"])
    assert args.func(args) == 0
    assert T.axis_allowed(app, "A")[WEEKLY] is False
    assert _report_axes(app)[WEEKLY]["revocation"] == "manual-credit"


# --------------------------------------------------------------------------
# T8 write bound
# --------------------------------------------------------------------------

def test_t8_an_append_without_a_trigger_checks_the_index_once(
        app, monkeypatch):
    """Review finding F13: with no trigger an observation append opens the
    stats index for the quarantine once (the resume step), not again after
    the append; with a trigger both steps run. Detects a doubled read-only
    open on every status-line append of an install that never had a
    trigger."""
    import _cctally_quarantine as G
    real = G._with_covered_index
    calls = []

    def counting(action):
        calls.append(1)
        return real(action)

    monkeypatch.setattr(G, "_with_covered_index", counting)
    T.run_steps(app, monkeypatch, PREFIX)
    assert len(calls) == 1, calls
    T.run_steps(app, monkeypatch, [TRIGGER, COVER])
    calls.clear()
    T.run_steps(app, monkeypatch, [WITNESS])
    assert len(_releases()) == 2, "the live step still releases the witness"
    assert len(calls) >= 2, calls


# --------------------------------------------------------------------------
# T5 replay agreement: completion windows and the 1022 -> 1023 transition
# --------------------------------------------------------------------------

def test_t5_the_1022_to_1023_transition_reconstructs_releases(
        app, monkeypatch):
    """Detects an epoch transition that loses recovery facts: a store whose
    index is still the 1022 shape (certificates and envelope, no axis
    state) and epoch rebuilds to the current `STATS_INDEX_EPOCH` with the
    one-axis and two-axis
    releases, coverage and outcomes live ingest held."""
    import sqlite3
    import _cctally_core as core
    import _cctally_store as store
    T.run_steps(app, monkeypatch, PREFIX + [TRIGGER,
                                            oauth("2026-10-09T10:10:00Z", 31)])
    T.run_steps(app, monkeypatch, [WITNESS])
    assert [axis for axis, _ in _releases()] == [WEEKLY], "one-axis release"
    T.run_steps(app, monkeypatch, [oauth("2026-10-12T13:05:00Z", 21,
                                         end=W_END, five=71, five_end=W_FIVE)])
    assert not _five_hour_withheld_after(app, monkeypatch,
                                         "2026-10-12T19:00:00Z")
    assert T.axis_allowed(app, "A") == {WEEKLY: True, FIVE: True}
    live_state, live_outcomes = T.quarantine_state(app), T.outcomes(app)
    assert live_outcomes["five_hour"], "non-vacuity: a recovered outcome"
    conn = sqlite3.connect(core.DB_PATH)
    try:
        for table in ("outcome_quarantine_axis_state",
                      "outcome_quarantine_bounds",
                      "outcome_quarantine_episodes"):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("CREATE TABLE outcome_quarantine_envelope "
                     "(scope TEXT PRIMARY KEY, envelope_json TEXT)")
        conn.execute("CREATE TABLE outcome_quarantine_certificates "
                     "(account_key TEXT, kind TEXT, certificate_json TEXT)")
        conn.execute("PRAGMA user_version = 1022")
        conn.commit()
    finally:
        conn.close()
    store.resolve_stats_epoch_mismatch().close()
    conn = sqlite3.connect(core.DB_PATH)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == core.STATS_INDEX_EPOCH
    finally:
        conn.close()
    assert T.quarantine_state(app) == live_state
    assert T.outcomes(app) == live_outcomes
