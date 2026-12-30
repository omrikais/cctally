"""#825/#832 case F17 — the bounded world-enumeration oracle (spec section 9;
section 5.6; constraint C5). The harness is `tests/_world_enumeration.py`.

Four named histories (`HISTORIES`) of at most eight readings with fixed causal
roles and two excluded slots run through the real pipeline. Each mixed trace is
checked against its 16 reference worlds (each excluded reading absent, A, B or
`unattributed`) at every processed prefix, across a real rebuild and a real
rederive each followed by another reading. Representative values come from
repository constants, never hand-copied thresholds.

Every reference world runs the mixed trace's real rebuild and rederive at the
same positions (fix round O4, review CD5-O01).

Non-vacuity: every history's no-exclusion world (both slots read as the
primary account's current readings) mints its genuine outcomes over the
uninterrupted schedule (`_uninterrupted_no_exclusion`), and the
certified-recovery case's MIXED trace must mint the genuine post-recovery
credit, so an implementation that withholds everything fails there. #1249 cut
the full enumeration (13 families, 8 variants) to these.
"""
from __future__ import annotations

import collections
import json
import pytest

import _cctally_weekrefs as W
import _lib_outcome_quarantine as Q
import _outcome_quarantine_trace as T
import _world_enumeration as WE

#: Threshold and tolerance constants, read from the repository.
FIRE = W._RESET_PCT_DROP_THRESHOLD
FIVE_DROP = W._FIVE_HOUR_RESET_PCT_DROP_THRESHOLD
def _record_constants():
    import _cctally_record as R
    return (R._RECORD_USAGE_WEEK_PAST_SLACK_S, R._RECORD_USAGE_WEEK_FUTURE_BAND_S,
            R._RECORD_USAGE_5H_FUTURE_BAND_S)


DAY = "2026-10-09"
E0 = "2026-10-12T12:00:00Z"
E1 = "2026-10-13T12:00:00Z"
E2 = "2026-10-14T12:00:00Z"
F14 = f"{DAY}T14:00:00Z"
F17 = f"{DAY}T17:00:00Z"


def at(hhmm: str) -> str:
    return f"{DAY}T{hhmm}:00Z"


def r(role, hhmm, weekly, *, end=E0, five=None, five_end=F14, **extra):
    values = dict(at=at(hhmm), weekly=weekly, week_end=end, **extra)
    if five is not None:
        values.update(five=five, five_end=five_end)
    return (role, values)


def _families():
    week_past, week_future, five_future = _record_constants()
    ten = at("10:00")
    return [
        WE.Skeleton(
            "five-hour-credit",
            ("baseline", "arm", "legacy", "confirm", "legacy", "continue"),
            (r("P", "10:00", 5, five=70), r("P", "10:10", 5, five=20),
             r("X", "10:15", 5, five=20), r("P", "10:20", 5, five=20),
             r("X", "10:25", 5, five=20), r("P", "10:30", 6, five=25)),
            ({}, {"five": 70}, {"five": 20 - FIVE_DROP},
             {"weekly": 80, "five": 95}),
            (r("P", "11:00", 6, five=25), r("P", "11:10", 6, five=25)),
            genuine=1),
        WE.Skeleton(
            "weekly-fire-edge",
            ("baseline", "legacy", "fire", "legacy", "continue", "continue"),
            (r("P", "10:00", 70), r("X", "10:05", 70),
             r("P", "10:10", 70 - FIRE), r("X", "10:15", 70 - FIRE),
             r("P", "10:20", 70 - FIRE + 1), r("P", "10:30", 70 - FIRE + 2)),
            ({}, {"weekly": 70 - FIRE + 0.5}, {"weekly": 0}, {"weekly": 95}),
            (r("P", "10:40", 70 - FIRE + 2), r("P", "10:50", 70 - FIRE + 2)),
            genuine=1),
        WE.Skeleton(
            "moved-week-end",
            ("baseline", "legacy", "transition", "legacy", "continue",
             "continue"),
            (r("P", "10:00", 70), r("X", "10:05", 70), r("P", "10:10", 10, end=E1),
             r("X", "10:15", 10, end=E1), r("P", "10:20", 11, end=E1),
             r("P", "10:30", 12, end=E1)),
            ({}, {"weekly": 40, "week_end": E1}, {"weekly": 10, "week_end": E2},
             {"weekly": 90, "week_end": E0}),
            (r("P", "10:40", 12, end=E1), r("P", "10:50", 12, end=E1)),
            genuine=1),
        WE.Skeleton(
            "second-account-live-window",
            ("baseline", "other-account", "legacy", "arm", "legacy", "confirm"),
            (r("P", "10:00", 5, five=70), r("Q", "10:05", 9, five=70),
             r("X", "10:10", 5, five=70), r("Q", "10:20", 9, five=20),
             r("X", "10:25", 9, five=20), r("Q", "10:30", 9, five=20)),
            ({}, {"weekly": 9}, {"weekly": 9, "five": 20},
             {"weekly": 60, "five": 95}),
            (r("Q", "10:40", 9, five=20), r("Q", "10:50", 9, five=20)),
            genuine=1),
    ]


FAMILIES = {skel.name: skel for skel in _families()}


# --------------------------------------------------------------------------
# the named histories (#1249)
# --------------------------------------------------------------------------
#
# One case per kind of history whose numbers a user sees: a five-hour credit,
# an in-place weekly credit, a weekly reset that moves the week end, and a
# switch to a second account while the first one's window is live. Each runs
# through a real rebuild and a real rederive. `half0` in the ids is the pair of
# excluded values the case runs: (0, 0), which is the no-exclusion trace, and
# (2, 3).
HISTORIES = (
    ("five-hour-credit", WE.Variant(0, "api", 0)),
    ("weekly-fire-edge", WE.Variant(0, "api", 0)),
    ("moved-week-end", WE.Variant(0, "statusline", 0)),
    ("second-account-live-window", WE.Variant(1, "statusline", 0)),
)
PAIRS = (WE.GATE_PAIRS[0], WE.GATE_PAIRS[2])


def _vid(variant):
    return f"o{variant.order}-{variant.source}-{'jitter' if variant.offset else 'aligned'}"


@pytest.fixture
def store(monkeypatch, tmp_path):
    return WE.Store(monkeypatch, tmp_path)


def _uninterrupted_no_exclusion(store, mixed_steps, variant):
    """The no-exclusion world (both slots read as the primary account's
    current readings) with its rebuild and rederive positions left empty.

    Fix round O4 (review CD5-O01): the oracle's reference worlds run the
    mixed trace's maintenance, but a family's positive control is its
    genuine outcome over the UNINTERRUPTED schedule. The rebuild drops the
    disposable detector state (the admitted five-hour cold-start gap), and
    `cross-window-predecessor`'s only genuine credit in this world is armed
    by a reading after the rebuild, so the maintained world holds none."""
    primary = "A" if variant.order == 0 else "B"
    seq = [("skip", {}) if kind in ("rebuild", "rederive") else (kind, values)
           for kind, values in WE.world_steps(mixed_steps, (primary, primary))]
    [result] = store.run_all([seq])
    return result


@pytest.mark.parametrize("family, variant", [
    pytest.param(family, variant, id=f"{family}-{_vid(variant)}-half0")
    for family, variant in HISTORIES])
def test_f17_family(store, family, variant):
    skel = FAMILIES[family]
    traces = WE.mixed_traces(skel, variant, pairs=PAIRS)
    WE.run_and_check(store, traces)
    label = next(label for label in traces if label.endswith("/00"))
    reference = _uninterrupted_no_exclusion(store, traces[label], variant)
    assert WE.outcome_total(reference[-1]) >= skel.genuine, (
        f"non-vacuity: {family} mints its genuine outcomes without exclusion",
        reference[-1])


@pytest.mark.parametrize("family, variant, pair, first", [
    pytest.param("five-hour-credit", WE.Variant(0, "api", 0), WE.GATE_PAIRS[2], "B",
                 id="five-hour-credit-o0-api-aligned-half1-first-B")])
def test_f17_certified_recovery_mints_the_genuine_outcome(store, family, variant, pair, first):
    """The mixed trace, quarantined by its first excluded reading, recovers at
    the idle-gap witness and then mints the genuine credit — which every
    reference world mints too (`check`). A case checks the reference worlds of
    one interpretation of the first excluded reading (`first`)."""
    skel = FAMILIES[family]
    traces = WE.mixed_traces(skel, variant, recovery=True, pairs=(pair,))
    results = WE.run_and_check(store, traces, first=first)
    recovery_start = len(skel.steps)
    for label, (mixed, _worlds) in results.items():
        before = collections.Counter(mixed[recovery_start - 1]["five_hour"])
        after = collections.Counter(mixed[-1]["five_hour"])
        assert sum((after - before).values()) == WE.RECOVERY_GENUINE, (
            label, mixed[recovery_start - 1], mixed[-1])


# ==========================================================================
# #948 — the real-reducer oracle (spec section 10, oracle contract; D4 C5-V)
# ==========================================================================
#
# Every case below runs `_world_enumeration.run_reducer_oracle`: the mixed
# schedule and every reference world, each through the REAL statusline
# reducer in its own store, compared at every input position — exact C5 for
# what the mixed world mints while its (account, axis) is paused, the D4 (2)
# value keys with `Counter` multiplicity for everything (`check_c5v`). A
# legacy render is absent or a current candidate bound to A, B,
# `unattributed` or C (an account first seen there).

import json
DAY_S = 86400
FIVE_S = 5 * 3600
WEEK_S = 7 * DAY_S
def period_end(t: int, anchor: int, length: int) -> int:
    """The end of the period of ``length`` seconds containing ``t``, for
    periods ending at ``anchor`` (a reading at an end names the next one)."""
    return anchor + length * ((t - anchor) // length + 1)


class Sched:
    """A schedule under construction: each method appends one step at epoch
    ``t`` and returns its index."""

    def __init__(self, account="A"):
        self.steps = []
        self.account = account

    def _add(self, kind, t, values, *, account=True):
        values = {key: (T.iso(value) if key in ("week_end", "five_end")
                        and isinstance(value, int) else value)
                  for key, value in values.items() if value is not None}
        values["at"] = T.iso(t)
        if account:
            values.setdefault("account", self.account)
        self.steps.append((kind, values))
        return len(self.steps) - 1

    def render(self, t, session="one", **values):
        return self._add("render", t, dict(values, session=session))

    def oauth(self, t, **values):
        return self._add("oauth", t, values)

    def current(self, t, **values):
        values.setdefault("source", "statusline")
        return self._add("current", t, values)

    def tick(self, t):
        return self._add("tick", t, {}, account=False)

    def legacy_render(self, t, session="legacy", **values):
        return self._add("legacy_render", t, dict(values, session=session),
                         account=False)

    def legacy(self, t, **values):
        return self._add("legacy", t, values, account=False)

    def lose_selected(self, t):
        return self._add("lose_selected", t, {}, account=False)


@pytest.fixture
def reducer_store(monkeypatch, tmp_path):
    return WE.ReducerStore(monkeypatch, tmp_path)


def _key(name):
    return T.account_key_of(name)


def _axis_keys(counter, axis):
    """The value keys of the ``axis`` outcomes of one snapshot."""
    return WE.value_keys(collections.Counter(
        {item: count for item, count in counter.items() if item[0] == axis}))


def _assert_released_axis_equal(mixed, worlds, account, axis):
    """Review finding F3: C5-V is a sub-multiset check, so a mixed world
    that mints nothing after its release passes it. The recovered outcomes
    of ``axis`` the mixed world minted after its release are non-empty and
    are exactly — key and multiplicity — what every reference world mints
    on that axis from the release position on. Returns them."""
    step = mixed.release_positions()[(account, axis)]
    want = _axis_keys(mixed.post[-1], axis)
    assert want, ("non-vacuity: nothing minted after the release",
                  account, axis, mixed.snapshots[-1])
    for world, run in worlds.items():
        have = _axis_keys(run.snapshots[-1] - run.snapshots[step - 1], axis)
        assert have == want, (world, sorted(want), sorted(have))
    return want


def _kinds(keys):
    return sorted(json.loads(key)[0] for key, count in keys.items()
                  for _ in range(count))


# --------------------------------------------------------------------------
# T1 — finite continuous recovery (spec 10 T1; Codex Q20)
# --------------------------------------------------------------------------
#
# Legacy activity at 2026-11-01 00:00 UTC: an older process renders 90/90
# while A's current sessions report 70/70, every minute; an automatic OAuth
# reconciliation completes at 00:02 and repeats every 30 minutes (:15 and
# :45). Five-hour windows end 01/06/11/16:00; weekly periods end Saturdays
# 00:00, with a delayed rollover at B = Nov 14 (renders at B and B+60 still
# name end B). A second session renders around the two genuine descents so
# drop consensus can publish them: five-hour 70 -> 20 at 12:01 on Nov 1,
# weekly 70 -> 20 at B+240.

def _index(steps, kind, t, session=None):
    for index, (k, values) in enumerate(steps):
        if (k == kind and values.get("at") == T.iso(t)
                and (session is None or values.get("session") == session)):
            return index
    raise AssertionError((kind, T.iso(t), session))


# --------------------------------------------------------------------------
# T6 / T2 BV1 — excluded-only recovery, then selected state lost everywhere
# --------------------------------------------------------------------------

def _t6_excluded_only_then_selected_state_lost():
    """The A1 schedule (an excluded write, no spool activity) through an
    actual weekly release at the Nov 14 week's first entry; then every
    local selected-state document is lost — the same fault in every world —
    then a genuine 60 -> 20 weekly drop through two sessions' renders, and
    an OAuth reading of the lower value. Returns the schedule and the step
    of the loss."""
    s = Sched()
    t0 = T.epoch("2026-11-06T23:00:00Z")
    week = T.epoch("2026-11-07T00:00:00Z")
    anchor = t0 + 2 * 3600

    def ends(t):
        return dict(week_end=period_end(t, week, WEEK_S),
                    five_end=period_end(t, anchor, FIVE_S))

    base = dict(weekly=60, five=50)
    s.current(t0, **base, **ends(t0))
    for t in (t0 + 30, t0 + 90):
        s.render(t, **base, **ends(t))
    s.legacy(t0 + 240, weekly=62, five=55, **ends(t0 + 240))
    s.tick(t0 + 270)
    s.oauth(t0 + 360, **base, **ends(t0 + 360))
    for t in range(t0 + 390, week + 330, 60):
        s.render(t, **base, **ends(t))
    lost = s.lose_selected(week + 360)
    low = dict(base, weekly=20)
    for t in range(week + 420, week + 420 + 600, 60):
        s.render(t, **low, **ends(t))
        s.render(t, "two", **low, **ends(t))
    s.oauth(week + 1200, **low, **ends(week + 1200))
    for t in range(week + 1260, week + 1500, 60):
        s.render(t, **low, **ends(t))
    return s, lost


def test_t6_excluded_only_recovery_survives_selected_state_loss(reducer_store):
    """Detects A1 and BV1 (spec 10 T2, T6): after an excluded-only trigger
    the weekly axis releases at its fresh period's first entry; with every
    local selected-state document lost after the release in every world,
    the genuine drop and its credit mint in the mixed world with exactly
    the references' value keys and multiplicity, and nothing is minted
    before the release that a reference lacks."""
    s, lost = _t6_excluded_only_then_selected_state_lost()
    mixed, worlds = WE.run_reducer_oracle(reducer_store, s.steps, label="T6")
    a = _key("A")
    release = mixed.release_positions()[(a, WE.WEEKLY)]
    assert release == _index(s.steps, "render", T.epoch("2026-11-07T00:00:30Z"))
    assert release < lost
    keys = _assert_released_axis_equal(mixed, worlds, a, WE.WEEKLY)
    assert {"drop", "weekly-credit"} <= set(_kinds(keys)), keys
