"""Direct unit tests for bin/_lib_record.py (#279 S4 F3).

Decision-table coverage for the nine record write-path kernels lifted out
of cmd_record_usage / maybe_record_projected_alert / maybe_record_milestone.
Each kernel mirrors the exact comparison operators of its source fragment;
the tests pin the inclusive band bounds, the round(x, 1) clamp granularity,
the `+ 1e-9` percent/threshold snap, and every branch of the weekly-debounce
classifier.
"""
from __future__ import annotations

import pytest

# conftest puts bin/ on sys.path.
from _lib_record import (
    ARM_MARKER,
    CLEAR_MARKER,
    CONFIRM_RESET,
    FIRE_IMMEDIATE,
    NO_ACTION,
    SNAPSHOT_ACCEPT,
    SNAPSHOT_SKIP_CLAMP,
    SNAPSHOT_SKIP_DEDUP,
    StaleWeeklyReplayFold,
    WeeklyReading,
    check_resets_at_plausibility,
    hwm_clamp_applies,
    hwm_file_next,
    weekly_drop_starts,
    milestone_coverage_owes,
    plan_five_hour_credit,
    plan_weekly_credit_debounce,
    post_reset_seed_has_climb_evidence,
    projected_crossings,
)


# Real reset constants (bin/_cctally_weekrefs.py): drop 25.0, zero floor 1.0,
# zero min-drop 3.0, 5h drop 5.0.
DROP = 25.0
ZERO_FLOOR = 1.0
ZERO_MIN_DROP = 3.0
FIVE_H_DROP = 5.0


# ── Fragment 1: plausibility band (inclusive both bounds) ──────────────────
def test_plausibility_band_inclusive_bounds():
    now = 1_750_000_000
    past = 30 * 86400
    fut = 8 * 86400
    assert check_resets_at_plausibility(now, now, past_slack_s=past, future_band_s=fut)
    # inclusive lower + upper
    assert check_resets_at_plausibility(now - past, now, past_slack_s=past, future_band_s=fut)
    assert check_resets_at_plausibility(now + fut, now, past_slack_s=past, future_band_s=fut)
    # one second past either bound is out of band
    assert not check_resets_at_plausibility(now - past - 1, now, past_slack_s=past, future_band_s=fut)
    assert not check_resets_at_plausibility(now + fut + 1, now, past_slack_s=past, future_band_s=fut)


def test_plausibility_5h_band_second_granularity():
    now = 1_750_000_000
    past = 600           # 10 min
    fut = 6 * 3600       # 6h
    assert check_resets_at_plausibility(now - 600, now, past_slack_s=past, future_band_s=fut)
    assert not check_resets_at_plausibility(now - 601, now, past_slack_s=past, future_band_s=fut)
    assert check_resets_at_plausibility(now + 6 * 3600, now, past_slack_s=past, future_band_s=fut)
    assert not check_resets_at_plausibility(now + 6 * 3600 + 1, now, past_slack_s=past, future_band_s=fut)


# ── Fragment 2: weekly credit / reset-to-zero debounce (every branch) ──────
def _debounce(prev, new, *, armed=False, baseline=None):
    return plan_weekly_credit_debounce(
        prev, new, drop_threshold=DROP, zero_floor_pct=ZERO_FLOOR,
        zero_min_drop_pct=ZERO_MIN_DROP, marker_armed=armed, marker_baseline=baseline,
    ).action


def test_debounce_big_drop_fires_immediately():
    assert _debounce(46.0, 10.0) == FIRE_IMMEDIATE          # drop 36 >= 25
    assert _debounce(25.0, 0.0) == FIRE_IMMEDIATE           # drop exactly 25 (>=)


def test_debounce_big_drop_wins_even_when_armed():
    assert _debounce(46.0, 10.0, armed=True, baseline=46.0) == FIRE_IMMEDIATE


def test_debounce_armed_confirm_when_stays_low():
    # drop 1 (< 25); armed; new 0 <= baseline/2 (10) -> confirm
    assert _debounce(16.0, 0.0, armed=True, baseline=20.0) == CONFIRM_RESET
    # boundary: new exactly == baseline/2 confirms (<=)
    assert _debounce(16.0, 10.0, armed=True, baseline=20.0) == CONFIRM_RESET


def test_debounce_armed_clear_when_recovers():
    # armed; new 15 > baseline/2 (10) -> recovery clear
    assert _debounce(16.0, 15.0, armed=True, baseline=20.0) == CLEAR_MARKER


def test_debounce_arm_on_first_zero():
    # not big, not armed, new <= floor (1.0) AND drop (4.5) >= min-drop (3) -> arm
    assert _debounce(5.0, 0.5) == ARM_MARKER


def test_debounce_none_when_not_reset_shape():
    # drop 2 < min-drop 3 -> not zero_only, not armed -> none
    assert _debounce(10.0, 8.0) == NO_ACTION
    # new above zero floor -> not zero_only
    assert _debounce(20.0, 15.0) == NO_ACTION


# ── Fragment 3: 5h in-place credit guard ───────────────────────────────────
def test_five_hour_credit_requires_future_reset_and_threshold_drop():
    assert plan_five_hour_credit(46.0, 20.0, drop_threshold=FIVE_H_DROP,
                                 prior_resets_in_future=True)
    # drop 26 >= 5 but window already over -> no credit
    assert not plan_five_hour_credit(46.0, 20.0, drop_threshold=FIVE_H_DROP,
                                     prior_resets_in_future=False)
    # future reset but drop 3 < 5 -> no credit
    assert not plan_five_hour_credit(46.0, 43.0, drop_threshold=FIVE_H_DROP,
                                     prior_resets_in_future=True)
    # drop exactly == threshold fires (>=)
    assert plan_five_hour_credit(10.0, 5.0, drop_threshold=FIVE_H_DROP,
                                 prior_resets_in_future=True)


# ── Fragment 4: reset-aware HWM clamp (round to tenths) ────────────────────
def test_hwm_clamp_rounds_to_tenths():
    assert hwm_clamp_applies(56.94, 57.0)          # 56.9 < 57.0 -> clamp
    assert not hwm_clamp_applies(56.96, 57.0)      # 57.0 == 57.0 -> no clamp
    assert not hwm_clamp_applies(50.0, None)       # no recorded max -> no clamp
    assert not hwm_clamp_applies(60.0, 57.0)       # above max -> no clamp


# ── Fragment 5: self-heal milestone coverage predicate ─────────────────────
def test_milestone_coverage_owes():
    assert milestone_coverage_owes(None, 3)        # no rows -> owes
    assert milestone_coverage_owes(2, 3)           # highest 2 < floor 3 -> owes
    assert not milestone_coverage_owes(3, 3)       # 3 == floor -> covered
    assert not milestone_coverage_owes(5, 3)       # 5 > floor -> covered


# ── Fragment 6: hwm-file monotonic step (>= semantics) ─────────────────────
def test_hwm_file_next_monotonic():
    assert hwm_file_next(None, 42.0) == 42.0       # no prior -> write
    assert hwm_file_next(41.9, 42.0) == 42.0       # higher -> write
    assert hwm_file_next(42.0, 42.0) == 42.0       # equal -> write (>= operator)
    assert hwm_file_next(50.0, 42.0) is None        # lower -> skip
    assert hwm_file_next(0.0, 0.0) == 0.0           # 0 >= 0 -> write


# ── Fragment 7: projected-pace crossings (prescaled + 1e-9 snap) ───────────
def test_projected_crossings_prescaled_pairs():
    # weekly leg shape: comparand == raw threshold
    assert projected_crossings(90.0, [(90, 90.0), (100, 100.0)]) == [90]
    # budget leg shape: comparand == (t/100)*target -- kernel never rescales
    assert projected_crossings(45.0, [(90, 45.0), (100, 50.0)]) == [90]
    # both cross
    assert projected_crossings(100.0, [(90, 90.0), (100, 100.0)]) == [90, 100]
    # none cross
    assert projected_crossings(10.0, [(90, 90.0), (100, 100.0)]) == []


def test_projected_crossings_1e9_snap():
    # a float sitting one ULP under the comparand still crosses (+ 1e-9)
    assert projected_crossings(89.99999999999999, [(90, 90.0)]) == [90]


# ── Fragment 8: usage-snapshot fold outcome classification ─────────────────
def test_snapshot_fold_reasons_are_three_distinct_values():
    # These are retained legacy spellings with no live consumer since #769 S11
    # (#824): the fold returns `UsageSnapshotFoldResult` and the weekly
    # milestone gate reads its held flag, not a reason string. This test is
    # therefore a pin on the exported names and their values, so that an
    # out-of-tree reader that still imports them keeps getting what it got —
    # NOT a statement about how the pipeline routes a skip today.
    assert len({SNAPSHOT_ACCEPT, SNAPSHOT_SKIP_CLAMP, SNAPSHOT_SKIP_DEDUP}) == 3
    assert (SNAPSHOT_ACCEPT, SNAPSHOT_SKIP_CLAMP, SNAPSHOT_SKIP_DEDUP) == (
        "accept", "clamp", "dedup")


# ── Fragment 9: post-reset milestone-ladder seeding evidence ───────────────
def test_post_reset_seed_requires_a_strictly_lower_observation():
    # An in-epoch observation flooring BELOW the threshold is the observable
    # evidence that the counter climbed from the reset onto it.
    assert post_reset_seed_has_climb_evidence(0.4, 13)
    assert post_reset_seed_has_climb_evidence(12.9, 13)
    # Flooring EQUAL is not below (strict `<`): the epoch's lowest reading is
    # already at the threshold, so nothing observed the climb onto it.
    assert not post_reset_seed_has_climb_evidence(13.0, 13)
    assert not post_reset_seed_has_climb_evidence(13.7, 13)
    # Above the threshold cannot be evidence either.
    assert not post_reset_seed_has_climb_evidence(20.0, 13)


def test_post_reset_seed_refused_on_an_empty_epoch():
    # `None` is what `SELECT MIN(weekly_percent)` yields for an epoch holding
    # no observation in the window at all. The glue's sole call site usually
    # puts the triggering capture's own row inside that window, but not
    # always: the window's upper bound falls back to `as_of` when `saved`
    # carries no `capturedAt`, and the stale-replica DELETE can remove the row
    # between the snapshot write and this read. The kernel therefore decides
    # the empty case rather than assuming it away, and it refuses — an epoch
    # with nothing stored in it has observed no climb.
    assert not post_reset_seed_has_climb_evidence(None, 13)
    assert not post_reset_seed_has_climb_evidence(None, 1)


def test_post_reset_seed_1e9_snap():
    # The status line delivers percents as fraction-times-100, so 58% arrives
    # as `0.58 * 100 == 57.99999999999999`. Without the `+ 1e-9` snap a stored
    # replica of that value floors to 57, reads as "below 58", and WRONGLY
    # licenses a fresh post-reset epoch to seed its ladder at 58 from a
    # pre-credit reading — the exact fabrication this kernel exists to refuse.
    assert not post_reset_seed_has_climb_evidence(57.99999999999999, 58)
    # The snap must not swallow a whole percent: a genuine reading one percent
    # lower is still evidence.
    assert post_reset_seed_has_climb_evidence(56.99999999999999, 58)


# ── Fragment 10: stale weekly replays in a previous release's history ──────
def _reading(name, source, minute, weekly, five=None, reset=18_000, *,
             holdable=True):
    return WeeklyReading(
        observation_id=name, at=minute * 60.0, provider=source == "api",
        weekly_pct=weekly, five_hour_pct=five,
        five_hour_reset=None if five is None else reset,
        holdable=holdable and source != "api")


_DROP_63 = (_reading("high", "api", 0, 63.0, 10.0),
            _reading("low", "api", 10, 0.0, 10.0))


def _between(p, *, y5=10.0, y_reset=18_000, y=0.0, before=_DROP_63,
             y_minute=60):
    """`p` between a drop's trusted low and the next provider reading."""
    return (*before, p, _reading("next", "api", y_minute, y, y5, y_reset))


_AT_LOW = {"p": (0.0, 600.0)}

#: name -> (readings, {held id: (basis percent, basis instant)})
_STALE_REPLAYS = {
    "replay after a confirmed low": (
        (_reading("a", "api", 0, 63.0), _reading("b", "api", 10, 0.0),
         _reading("c", "api", 11, 0.0), _reading("p", "line", 11.5, 63.0),
         _reading("d", "api", 12, 0.0)), _AT_LOW),
    "climb of exactly three": (
        _between(_reading("p", "line", 50, 3.0, 10.0)), _AT_LOW),
    "climb under three": (
        _between(_reading("p", "line", 50, 2.9, 10.0)), {}),
    "above the old maximum": (
        _between(_reading("p", "line", 50, 64.0, 10.0)), {}),
    "the old maximum in the other source's float spelling": (
        (_reading("high", "api", 0, 57.99999999999999, 10.0), _DROP_63[1],
         _reading("p", "line", 50, 58.0, 10.0),
         _reading("next", "api", 60, 0.0, 10.0)), _AT_LOW),
    "the maximum of an earlier segment of the week": (
        (*_DROP_63, _reading("climb", "api", 100, 14.0, 10.0),
         _reading("zero", "api", 110, 0.0, 10.0),
         _reading("zero2", "api", 111, 0.0, 10.0),
         _reading("p", "line", 150, 63.0, 10.0),
         _reading("next", "api", 160, 0.0, 10.0)), {"p": (0.0, 6600.0)}),
    "the provider confirms the climb": (
        _between(_reading("p", "line", 50, 63.0, 10.0), y=61.0), {}),
    "five-hour growth at the bound": (
        _between(_reading("p", "line", 50, 10.0, 10.0), y5=17.0), _AT_LOW),
    "five-hour growth above the bound": (
        _between(_reading("p", "line", 50, 10.0, 10.0), y5=18.0), {}),
    "resets 599 s apart name one window": (
        _between(_reading("p", "line", 50, 10.0, 10.0), y_reset=18_599),
        _AT_LOW),
    "resets 600 s apart do not": (
        _between(_reading("p", "line", 50, 10.0, 10.0), y_reset=18_600), {}),
    "ten points per minute": (
        (*_DROP_63, _reading("p", "line", 11, 20.0)), {}),
    "above ten points per minute": (
        (*_DROP_63, _reading("p", "line", 11, 20.1)), _AT_LOW),
    "fresh five-hour use": (
        _between(_reading("p", "line", 50, 4.0, 32.0)), {}),
    "the same pair was seen before the drop": (
        _between(_reading("p", "line", 50, 4.0, 32.0), before=(
            _reading("old", "line", -5, 4.0, 32.0), *_DROP_63)), _AT_LOW),
    "the same pair of another window": (
        _between(_reading("p", "line", 50, 4.0, 32.0), before=(
            _reading("old", "line", -5, 4.0, 32.0, 600), *_DROP_63)), {}),
    "the same five-hour value beside another weekly value": (
        _between(_reading("p", "line", 50, 4.0, 32.0), before=(
            _reading("old", "line", -5, 5.0, 32.0), *_DROP_63)), {}),
    "no five-hour value": (
        _between(_reading("p", "line", 50, 10.0)), {}),
    "a transient first zero, then a genuine new maximum": (
        (_reading("a", "line", 0, 14.0), _reading("z1", "api", 1, 0.0),
         _reading("p", "line", 2, 15.0), _reading("z2", "api", 3, 0.0),
         _reading("z3", "api", 4, 0.0)), {}),
    "a status-line baseline the next provider reading confirms": (
        (_reading("a", "line", 0, 63.0), _reading("b", "api", 10, 0.0),
         _reading("p", "line", 10.5, 63.0), _reading("c", "api", 11, 0.0)),
        _AT_LOW),
    "a status-line baseline the provider refutes": (
        (_reading("a", "line", 0, 63.0), _reading("b", "api", 10, 0.0),
         _reading("p", "line", 10.5, 63.0), _reading("c", "api", 11, 60.0)),
        {}),
    "a status-line baseline nothing confirms": (
        (_reading("a", "line", 0, 63.0), _reading("b", "api", 10, 0.0),
         _reading("p", "line", 10.5, 63.0)), {}),
    "a reading that may not be held": (
        _between(_reading("p", "line", 50, 63.0, 10.0, holdable=False)), {}),
    "the low is not the highest since the drop": (
        (*_DROP_63, _reading("climb", "api", 100, 9.0, 10.0),
         _reading("lag", "api", 110, 5.0, 10.0),
         _reading("p", "line", 110.5, 63.0, 10.0)), {}),
    "the basis is the highest admitted since the drop": (
        (*_DROP_63, _reading("climb", "api", 100, 9.0, 10.0),
         _reading("lag", "api", 110, 8.0, 10.0),
         _reading("p", "line", 110.5, 63.0, 10.0)), {"p": (9.0, 6000.0)}),
    "of two equal maxima the first is the basis": (
        (*_DROP_63, _reading("climb", "api", 100, 9.0, 10.0),
         _reading("again", "api", 110, 9.0, 10.0),
         _reading("p", "line", 110.5, 63.0, 10.0)), {"p": (9.0, 6000.0)}),
    "an admitted status-line climb is the basis, a held one is not": (
        (*_DROP_63, _reading("two", "line", 20, 2.0, 10.0),
         _reading("p", "line", 50, 63.0, 10.0),
         _reading("q", "line", 51, 48.0, 10.0),
         _reading("next", "api", 60, 0.0, 10.0)),
        {"p": (2.0, 1200.0), "q": (2.0, 1200.0)}),
}


@pytest.mark.parametrize("case", sorted(_STALE_REPLAYS))
def test_stale_weekly_replay_fold(case):
    """#1238, detects a wrong classification of a previous release's
    status-line reading: a replay admitted as use turns one real drop into a
    weekly reset per repeat, and genuine use held as a replay loses the drop
    after it."""
    readings, held = _STALE_REPLAYS[case]
    fold = StaleWeeklyReplayFold(
        drop_threshold=DROP, zero_floor_pct=ZERO_FLOOR,
        zero_min_drop_pct=ZERO_MIN_DROP)
    for reading in readings:
        fold.offer(reading)
    assert {name: (basis.weekly_pct, basis.at)
            for name, basis in fold.finish().items()} == held


@pytest.mark.parametrize("percents, starts", [
    ((63.0, 38.0), [1]), ((63.0, 38.1), []),
    # A small fall to zero needs a second reading that stays low.
    ((4.0, 1.0, 0.0), [1]), ((3.9, 1.0, 0.0), []), ((4.0, 1.0), []),
    ((14.0, 0.0, 9.0, 0.0, 0.0), [3]),
    # Use after a drop starts no other one, a fall from it does.
    ((63.0, 0.0, 3.0, 8.0, 9.0), [1]), ((63.0, 0.0, 8.0, 0.0, 0.0), [1, 3]),
    # The fall is measured from the highest value since the drop.
    ((63.0, 60.0, 0.0), [2]), ((63.0, 30.0, 29.0, 5.0), [1, 3])])
def test_weekly_drops_start_where_the_detector_acts(percents, starts):
    """#1238, detects a week split into other drops than the reset detector
    sees, so that a retained reset answers for none or for two of them."""
    assert weekly_drop_starts(
        percents, drop_threshold=DROP, zero_floor_pct=ZERO_FLOOR,
        zero_min_drop_pct=ZERO_MIN_DROP) == starts