"""Record write-path decision kernels for cctally.

Pure-fn leaf (stdlib only, no I/O at import time): values in, decisions
out. Every DB read, config load, accessor reach (``c.<constant>``,
``c._is_reset_drop``, ``c._floor_to_ten_minutes``), SQL statement, file
write, and ``eprint`` stays in the I/O glue in ``bin/_cctally_record.py``
— this module never touches the ``cctally`` namespace. That single rule
is what preserves the entire ns-patch surface of ``cmd_record_usage`` /
``maybe_record_projected_alert`` while their decision cores move here.

Each kernel mirrors the exact comparison operators of the fragment it was
lifted from (``round(x, 1)`` on the HWM clamp, ``+ 1e-9`` snap on every
percent/threshold crossing, inclusive band bounds) so behavior is
byte-identical. Glue call site is named in each kernel's docstring.

Spec: docs/superpowers/specs/2026-07-09-279-s4-record-kernelization-design.md
"""
from __future__ import annotations

import math
from dataclasses import dataclass


# ── Fragment 1: --resets-at / --five-hour-resets-at plausibility band ──────
def check_resets_at_plausibility(
    epoch: int, now_epoch: int, *, past_slack_s: int, future_band_s: int
) -> bool:
    """Return True when ``epoch`` sits inside the inclusive plausibility band
    ``[now_epoch - past_slack_s, now_epoch + future_band_s]``.

    Glue call sites (``cmd_record_usage``): the 7d leg (day-scale slack;
    out-of-band → eprint + exit 2) and the 5h leg (10-min-past / 6h-future;
    out-of-band → drop the 5h fields and continue). The two leg-specific
    eprint literals and the differing consequences stay in glue; only the
    raw second-granularity band check moves here.
    """
    return now_epoch - past_slack_s <= epoch <= now_epoch + future_band_s


# ── Fragment 2: weekly in-place-credit / reset-to-zero debounce ────────────
FIRE_IMMEDIATE = "fire_immediate"
CONFIRM_RESET = "confirm_reset"
CLEAR_MARKER = "clear_marker"
ARM_MARKER = "arm_marker"
NO_ACTION = "none"


@dataclass(frozen=True)
class WeeklyDebounceDecision:
    """Which weekly credit/reset-to-zero action ``cmd_record_usage``'s
    same-week (``prior_end == cur_end``) branch should take. ``action`` is one
    of the module constants FIRE_IMMEDIATE / CONFIRM_RESET / CLEAR_MARKER /
    ARM_MARKER / NO_ACTION — mirroring the branch outcomes at the glue site."""
    action: str


def plan_weekly_credit_debounce(
    prev_pct, new_pct, *, drop_threshold, zero_floor_pct, zero_min_drop_pct,
    marker_armed, marker_baseline,
):
    """Classify the same-window weekly-credit debounce decision (glue call
    site: ``cmd_record_usage`` under ``prior_end_canon == cur_end_canon`` and
    ``prior_end_dt > now_utc and prior_pct is not None``).

    Mirrors the branch structure exactly:
      - ``big_drop`` (drop >= drop_threshold) → FIRE_IMMEDIATE (>=25pp goodwill
        credit; fires now, never debounced; glue also clears any pending arm).
      - else, marker armed for this window:
          - ``new_pct <= marker_baseline / 2.0`` → CONFIRM_RESET (stayed low).
          - else → CLEAR_MARKER (recovered toward baseline → transient zero).
      - else, ``zero_only`` (not big_drop AND new_pct <= zero_floor_pct AND
        drop >= zero_min_drop_pct) → ARM_MARKER (first ~0).
      - else → NO_ACTION.

    Glue reads the ``c._RESET_*`` constants + the marker file, computes
    ``marker_armed`` (window-key match) and passes ``marker_baseline``
    (marker[2] when armed), then executes the decided I/O.
    """
    drop = float(prev_pct) - float(new_pct)
    big_drop = drop >= drop_threshold
    zero_only = (
        (not big_drop)
        and float(new_pct) <= zero_floor_pct
        and drop >= zero_min_drop_pct
    )
    if big_drop:
        return WeeklyDebounceDecision(FIRE_IMMEDIATE)
    if marker_armed:
        if float(new_pct) <= marker_baseline / 2.0:
            return WeeklyDebounceDecision(CONFIRM_RESET)
        return WeeklyDebounceDecision(CLEAR_MARKER)
    if zero_only:
        return WeeklyDebounceDecision(ARM_MARKER)
    return WeeklyDebounceDecision(NO_ACTION)


def weekly_drop_starts(percents, **thresholds) -> "list[int]":
    """The indexes at which ``percents``, one week's readings in order, start
    a drop (#1238), by the detector's own debounce over the highest value
    since the latest drop: an immediate credit starts one, and so does the
    first of two confirming zeros. A zero that does not last starts none."""
    starts: list = []
    peak = armed = None        # armed: (index, the percent it fell from)
    for index, pct in enumerate(percents):
        if peak is None:
            peak = pct
            continue
        action = plan_weekly_credit_debounce(
            peak, pct, marker_armed=armed is not None,
            marker_baseline=None if armed is None else armed[1],
            **thresholds).action
        if action == ARM_MARKER:
            armed = (index, peak)
            continue
        if action == CONFIRM_RESET:
            starts.append(armed[0])
            peak = max(percents[armed[0]], pct)
        elif action == FIRE_IMMEDIATE:
            starts.append(index)
            peak = pct
        else:
            peak = max(peak, pct)
        armed = None
    return starts


# ── Fragment 2b: stale weekly replays in retained history (#1238) ──────────
#: A replay stands at least this far above the provider's low, and the next
#: provider reading at least this far below the replay.
STALE_CLIMB_MIN_PCT = 3.0
#: Genuine use is assumed never to climb faster than this, over the elapsed
#: time plus the lag a status line can add.
STALE_CLIMB_MAX_PCT_PER_MINUTE = 10.0
STALE_CLIMB_LAG_SECONDS = 60.0

#: A provider reading this close to the highest one since the drop is still
#: trusted: the provider's own readings lag each other by a point.
_TRUSTED_LOW_BAND_PCT = 1.0
#: Two raw five-hour resets closer than this name one window.
_SAME_WINDOW_SECONDS = 600
#: The two sources spell one percentage as different floats (0.58 * 100).
PCT_EPSILON = 1e-9


@dataclass(frozen=True)
class WeeklyReading:
    """One raw weekly observation as `StaleWeeklyReplayFold` reads it."""
    observation_id: str
    at: float                      # capture instant, epoch seconds
    provider: bool
    weekly_pct: float
    five_hour_pct: "float | None"
    five_hour_reset: "int | None"  # raw reset, epoch seconds
    holdable: bool


@dataclass(frozen=True)
class WeeklyHoldBasis:
    """The accepted weekly value a held reading carries, and its capture
    instant (epoch seconds)."""
    weekly_pct: float
    at: float


def _same_five_hour_window(one, other) -> bool:
    return (one is not None and other is not None
            and abs(one - other) < _SAME_WINDOW_SECONDS)


class StaleWeeklyReplayFold:
    """Which readings of one account's week replay a percentage from before a
    drop (#1238 spec D1). ``offer`` every reading in journal order, then
    ``finish`` once: ``{observation id: WeeklyHoldBasis}``.

    Only provider readings establish a drop, through the detector's own
    debounce. A reading of another source is judged between the provider
    reading before it and the one after it, so only that stretch is kept.
    Everything not named stale is admitted, and only admitted readings feed
    the maxima later readings are judged by."""

    def __init__(self, *, drop_threshold, zero_floor_pct, zero_min_drop_pct):
        self._thresholds = {
            "drop_threshold": drop_threshold,
            "zero_floor_pct": zero_floor_pct,
            "zero_min_drop_pct": zero_min_drop_pct,
        }
        self._baseline = None      # latest reading before any provider one
        self._provider = None      # latest provider reading
        self._armed = None         # the percent an unconfirmed zero fell from
        self._peak = None          # highest provider percent since the drop
        self._trusted = False      # whether `_provider` is a trusted low
        self._between: list = []   # readings after `_provider`
        # Highest admitted reading and admitted (weekly, five-hour) pairs:
        # since the latest drop, and before it.
        self._high = None
        self._pairs: dict = {}
        self._high_before = None
        self._pairs_before: dict = {}
        self._stale: dict = {}

    def offer(self, reading: WeeklyReading) -> None:
        if not reading.provider:
            if self._provider is None:
                self._baseline = reading
                self._admit(reading)
            else:
                self._between.append(reading)
            return
        low = self._provider
        action = self._classify(low or self._baseline, reading)
        if action == CONFIRM_RESET:
            # The first zero is the drop, and a trusted low.
            self._start_segment()
            self._admit(low)
            self._peak = low.weekly_pct
            self._trusted = True
        self._judge(reading)
        if action == FIRE_IMMEDIATE:
            self._start_segment()
            self._peak = reading.weekly_pct
        self._trusted = (
            self._peak is not None and reading.weekly_pct
            >= self._peak - _TRUSTED_LOW_BAND_PCT - PCT_EPSILON)
        if self._peak is not None:
            self._peak = max(self._peak, reading.weekly_pct)
        self._provider = reading
        self._admit(reading)

    def finish(self) -> "dict[str, WeeklyHoldBasis]":
        self._judge(None)
        return self._stale

    def _classify(self, base, reading) -> str:
        if base is None:
            return NO_ACTION
        action = plan_weekly_credit_debounce(
            base.weekly_pct, reading.weekly_pct,
            marker_armed=self._armed is not None,
            marker_baseline=self._armed, **self._thresholds).action
        if action == FIRE_IMMEDIATE and not base.provider:
            # A drop from another source's reading waits for the provider's
            # next one.
            action = ARM_MARKER
        self._armed = base.weekly_pct if action == ARM_MARKER else None
        return action

    def _start_segment(self) -> None:
        if (self._high is not None
                and (self._high_before is None
                     or self._high.weekly_pct > self._high_before)):
            self._high_before = self._high.weekly_pct
        for pair, resets in self._pairs.items():
            self._pairs_before.setdefault(pair, set()).update(resets)
        self._high = None
        self._pairs = {}

    @staticmethod
    def _pair(reading):
        return (round(reading.weekly_pct, 6), round(reading.five_hour_pct, 6))

    def _admit(self, reading) -> None:
        if (self._high is None
                or reading.weekly_pct > self._high.weekly_pct):
            self._high = reading
        if (reading.five_hour_pct is not None
                and reading.five_hour_reset is not None):
            self._pairs.setdefault(self._pair(reading), set()).add(
                reading.five_hour_reset)

    def _judge(self, after) -> None:
        between, self._between = self._between, []
        for reading in between:
            if (self._trusted and reading.holdable
                    and self._is_stale(self._provider, reading, after)):
                self._stale.setdefault(
                    reading.observation_id, WeeklyHoldBasis(
                        self._high.weekly_pct, self._high.at))
            else:
                self._admit(reading)

    def _is_stale(self, low, reading, after) -> bool:
        climb = reading.weekly_pct - low.weekly_pct
        if (climb < STALE_CLIMB_MIN_PCT - PCT_EPSILON
                or reading.weekly_pct > self._high_before + PCT_EPSILON):
            return False
        if (after is not None and after.weekly_pct
                > reading.weekly_pct - STALE_CLIMB_MIN_PCT + PCT_EPSILON):
            return False  # the provider confirms the climb
        if self._shows_fresh_use(reading, low if after is None else after):
            return False
        return (self._beyond_five_hour_growth(low, reading, after, climb)
                or climb > STALE_CLIMB_MAX_PCT_PER_MINUTE * (
                    reading.at - low.at + STALE_CLIMB_LAG_SECONDS) / 60.0
                + PCT_EPSILON)

    def _shows_fresh_use(self, reading, reference) -> bool:
        """A five-hour percentage above the provider's for the same window is
        use the provider's end points no longer show (a five-hour credit
        hides it), unless this exact pair was already seen before the drop."""
        if (reading.five_hour_pct is None or reference.five_hour_pct is None
                or not _same_five_hour_window(
                    reading.five_hour_reset, reference.five_hour_reset)
                or reading.five_hour_pct
                <= reference.five_hour_pct + PCT_EPSILON):
            return False
        return not any(
            _same_five_hour_window(reset, reading.five_hour_reset)
            for reset in self._pairs_before.get(self._pair(reading), ()))

    @staticmethod
    def _beyond_five_hour_growth(low, reading, after, climb) -> bool:
        """Weekly use never outgrows five-hour use inside one window, so a
        climb above that growth did not happen. Needs all three five-hour
        percentages; the reading's own window may be an older one, as an idle
        session's is."""
        if (after is None or low.five_hour_pct is None
                or reading.five_hour_pct is None
                or after.five_hour_pct is None
                or not _same_five_hour_window(
                    low.five_hour_reset, after.five_hour_reset)):
            return False
        growth = after.five_hour_pct - low.five_hour_pct
        return (growth >= -PCT_EPSILON
                and climb >= growth + STALE_CLIMB_MIN_PCT - PCT_EPSILON)


# ── Fragment 3: 5h in-place-credit detection guard ─────────────────────────
def plan_five_hour_credit(
    prior_pct: float, new_pct: float, *, drop_threshold: float,
    prior_resets_in_future: bool,
) -> bool:
    """Return True when a 5h in-place credit is detected (glue call site:
    ``cmd_record_usage``'s 5h-detection block).

    Mirrors the one-line guard ``prior_5h_resets_dt > now_utc and
    (prior_5h_pct - five_hour_percent) >= threshold``. ``is_dup`` is NOT an
    input (gate P3-7): it gates only the glue INSERT, while the pivots
    (hwm-5h force-write, stale-replica DELETE) fire unconditionally once a
    credit is detected — all of that stays in glue.
    """
    return prior_resets_in_future and (prior_pct - new_pct) >= drop_threshold


# ── Fragment 3b: 5h source-local confirmation state machine (#769 S2 §3) ───
FIVE_HOUR_HOLD = "hold"
FIVE_HOUR_SET_BASELINE = "set_baseline"
FIVE_HOUR_ARM = "arm"
FIVE_HOUR_CONFIRM = "confirm"
FIVE_HOUR_CANCEL = "cancel"


@dataclass(frozen=True)
class FiveHourSourceDecision:
    """What one contributor's observation does to that contributor's own
    five-hour credit state.

    ``action`` is one of the FIVE_HOUR_* constants above. ``baseline_pct`` is
    the baseline to persist afterwards, and is ``None`` exactly when the action
    writes no baseline (FIVE_HOUR_HOLD).

    ``credit_prior_pct`` and ``credit_post_pct`` are set only on
    FIVE_HOUR_CONFIRM and are the two ends of the credit this decision found:
    the pre-drop baseline and the armed low that dropped away from it. They are
    what the credit event records as ``prior_percent`` and ``post_percent``.
    Both belong to the ARMING observation, because that is the observation that
    saw the drop; the confirming observation only establishes that the drop was
    not a single stale reading, and its own percent is not one end of the
    credit. Binding ``post_percent`` to the confirming percent instead records
    a drop that can be arbitrarily smaller than the eligibility threshold the
    arming leg required — down to nothing at all, since confirmation asks only
    for a reading below the baseline — which is what `R-5HC1` in
    ``bin/cctally-reconcile-test`` forbids.
    """
    action: str
    baseline_pct: float | None = None
    credit_prior_pct: float | None = None
    credit_post_pct: float | None = None


def plan_five_hour_source_local_credit(
    *, baseline_pct, pending_low_pct, pending_observation_id,
    new_pct, observation_id, drop_threshold, window_live,
    generation=None, baseline_generation=None, pending_generation=None,
):
    """Classify one observation against ONE contributor's own five-hour state
    (glue call site: ``detect_reset_and_credit``'s 5h branch).

    The rule this implements (#769 S2 §3, issue #751): a credit needs a
    same-source observed descent followed by a distinct same-source
    confirmation that is still below that source's own pre-drop baseline,
    inside one physical window. Detection used to compare an incoming reading
    against the latest accepted snapshot whatever contributor produced it, so a
    single stale ``source=statusline`` sample below an ``source=api`` baseline
    fabricated a credit with no confirmation from any source.

    All inputs are that ONE source's own state; the caller selects the row by
    ``(account_key, five_hour_window_key, source)`` and therefore cannot pass
    another contributor's evidence in. ``baseline_pct is None`` means the
    source has no state for this window — a fresh window, or state a rebuild
    dropped.

    ``drop_threshold`` stays ELIGIBILITY only. It decides whether a decrease is
    large enough to be worth arming; it is not evidence of freshness, and there
    is deliberately no maximum gap, no maximum climb and no confirmation-value
    band, because observations arrive at an unbounded interval and every finite
    threshold on the change between two of them has a legitimate crossing.

    ``generation`` (#797/#823/#840 spec 4.9, D3/D11) is the account and
    window's current five-hour credit generation, passed only by the v2
    detector; the historical detector passes None and keeps every rule above
    unchanged. ``baseline_generation`` and ``pending_generation`` are the
    generations the source's baseline and its pending descent were
    established under. A state established under another generation is
    OBSOLETE: a credit has been recorded, corrected or tombstoned since, so
    its baseline may be a pre-credit high and its descent may be one another
    source already confirmed. It can neither arm nor confirm, and it is not
    relabelled into the new generation; this observation re-establishes the
    baseline instead. A state recorded without a generation (the historical
    detector, an earlier binary, or a seeded fixture) is not obsolete by
    this rule.
    """
    new_pct = float(new_pct)

    if baseline_pct is not None and generation is not None and (
            (baseline_generation is not None
             and baseline_generation != generation)
            or (pending_low_pct is not None and pending_generation is not None
                and pending_generation != generation)):
        return FiveHourSourceDecision(FIVE_HOUR_SET_BASELINE, new_pct)

    if baseline_pct is None:
        # No state for this source in this window. Establish the baseline and
        # emit nothing: a first reading is not a descent, whatever any other
        # contributor has already reported.
        return FiveHourSourceDecision(FIVE_HOUR_SET_BASELINE, new_pct)

    baseline_pct = float(baseline_pct)

    if pending_low_pct is not None:
        # An armed descent from this source.
        if (
            observation_id is not None
            and pending_observation_id is not None
            and observation_id == pending_observation_id
        ):
            # The arming observation replayed. It cannot confirm itself, so
            # leave the state armed and write nothing — the same rule the
            # weekly debounce applies at `first_zero_observation_id`.
            return FiveHourSourceDecision(FIVE_HOUR_HOLD)
        if window_live and new_pct < baseline_pct:
            # A distinct same-source observation, still below the pre-drop
            # baseline, inside the live window. This is the confirmation. The
            # baseline to persist afterwards is this observation's own percent
            # — the source's current level — while the credit itself is the
            # arming observation's descent from `baseline_pct` to
            # `pending_low_pct`.
            return FiveHourSourceDecision(
                FIVE_HOUR_CONFIRM, new_pct, baseline_pct,
                float(pending_low_pct))
        # Back at or above the baseline (or the window is no longer live):
        # the descent was not sustained, so the candidate is cancelled.
        return FiveHourSourceDecision(
            FIVE_HOUR_CANCEL, max(baseline_pct, new_pct))

    if plan_five_hour_credit(
        baseline_pct, new_pct,
        drop_threshold=drop_threshold, prior_resets_in_future=window_live,
    ):
        return FiveHourSourceDecision(FIVE_HOUR_ARM, baseline_pct)

    if new_pct > baseline_pct:
        return FiveHourSourceDecision(FIVE_HOUR_SET_BASELINE, new_pct)

    # Equal, or a decrease too small to be eligible. The baseline is this
    # source's running maximum inside the window, which is what the write-time
    # MAX clamp already makes the accepted snapshots behave like, so a
    # sub-threshold dip does not lower it and a later cumulative drop past the
    # threshold still arms.
    return FiveHourSourceDecision(FIVE_HOUR_HOLD)


# ── Fragment 4: reset-aware HWM clamp comparison ───────────────────────────
def hwm_clamp_applies(incoming_pct: float, recorded_max_pct) -> bool:
    """Return True when ``incoming_pct`` is below the reset-aware recorded MAX
    at tenths granularity (``round(x, 1)`` on both sides), i.e. the clamp fires.

    Glue call sites (``cmd_record_usage``), each with a DISTINCT consequence
    the glue keeps: the 7d leg sets ``should_insert = False`` (suppresses the
    row); the 5h leg — NESTED inside the 7d ``else:`` — clamps the value up
    (``five_hour_percent = float(max_5h_row["v"])``) and never touches
    ``should_insert``. ``recorded_max_pct`` is the MAX cell (may be ``None``
    when there is no in-window row); the SELECTs (including
    ``_reset_aware_floor``) stay in glue verbatim.
    """
    if recorded_max_pct is None:
        return False
    return round(incoming_pct, 1) < round(float(recorded_max_pct), 1)


# ── Fragment 5 (residue): self-heal milestone-coverage predicate ───────────
def milestone_coverage_owes(existing_max_threshold, floor: int) -> bool:
    """Return True when the milestone ledger for the ACTIVE segment owes a
    heal — no rows yet (``existing_max_threshold is None``) or the highest
    recorded threshold sits below the latest floor.

    The load-bearing decision repeated at BOTH self-heal milestone-coverage
    probes in ``cmd_record_usage``'s dedup self-heal block (weekly Probe 1 and
    the 5h probe's milestone-coverage else-leg). Glue runs the DB probes,
    reduces each to ``existing_max_threshold`` (int or None), and OR-s the
    result into ``need_milestone_heal`` / ``need_5h_heal``. The broader
    ``assess_self_heal`` aggregate stays glue-only (gate P3-5): its need-flags
    are thin residues interleaved with four nesting levels of DB probes and
    the staleness checks (``block_row is None`` / ``last_observed <
    captured``), which are not cleanly separable without moving I/O.
    """
    return existing_max_threshold is None or existing_max_threshold < floor


# ── Fragment 6: hwm-7d / hwm-5h monotonic file step ────────────────────────
def hwm_file_next(existing, incoming: float):
    """Return the value to write to the HWM file, or ``None`` when the write
    should be skipped (glue call sites: ``cmd_record_usage``'s hwm-7d and
    hwm-5h writers).

    Mirrors the real ``>=`` operator: write when ``incoming >= existing``
    (equality rewrites the same bytes — the code writes, so this returns the
    value, not None). ``existing is None`` (no prior value) always writes. The
    file read/parse and the actual ``write_text`` stay in glue.
    """
    if existing is None or incoming >= existing:
        return incoming
    return None


# ── Fragment 7: projected-pace alert threshold crossings ───────────────────
def projected_crossings(value: float, levels) -> list:
    """Return the threshold labels crossed by ``value`` at the ``+ 1e-9`` snap.

    ``levels`` is a list of ``(threshold_label, comparand)`` pairs — glue
    pre-scales each comparand per leg (weekly_pct: ``(t, float(t))``; the two
    budget legs: ``(t, (t / 100.0) * float(target))``), so this kernel never
    rescales. A label crosses when ``value + 1e-9 >= comparand``. Glue maps
    the returned labels back into the per-leg ``pending.append(dict(...))``
    bodies; the leg-level ``_projected_levels_already_latched`` pre-gate stays
    in glue (gate P2-2 — it is a per-leg gate BEFORE the loop, not a
    per-threshold filter).
    """
    return [t for (t, comparand) in levels if value + 1e-9 >= comparand]


# ── Fragment 8: usage-snapshot fold outcome classification ─────────────────
#: RETAINED LEGACY SPELLINGS with no live consumer (#769 S11, #824).
#:
#: These were the three outcomes of ``_usage_snapshot_fold_decision`` while it
#: returned a positional ``(skip, adjusted, reason)`` tuple. It now returns
#: ``UsageSnapshotFoldResult``, which states the weekly and five-hour axes
#: separately, and the weekly milestone gate reads that result's held flag
#: rather than comparing a reason string. Nothing outside this module and its
#: own test reads these names today.
#:
#: They are kept rather than deleted because an out-of-tree reader could still
#: import them, and because the distinction they encode is still true of the
#: system: a dedup outcome means the incoming observation AGREES with the stored
#: row, while a clamp outcome means it CONTRADICTS it, and only the second must
#: suppress a weekly milestone. Deleting them is a behaviour-neutral cleanup,
#: not part of this change.
SNAPSHOT_ACCEPT = "accept"
SNAPSHOT_SKIP_CLAMP = "clamp"
SNAPSHOT_SKIP_DEDUP = "dedup"


# ── Fragment 9: post-reset milestone-ladder seeding evidence ───────────────
def post_reset_seed_has_climb_evidence(lowest_in_epoch_pct, current_floor: int) -> bool:
    """Return True when a post-reset epoch may seed its milestone ladder at
    ``current_floor``.

    ``lowest_in_epoch_pct`` is the smallest ``weekly_percent`` stored for this
    week and account at-or-after the governing reset event's effective instant
    (``None`` when the epoch holds no observation at all). The seed is allowed
    only when some in-epoch observation floors STRICTLY below the threshold
    being recorded — the observable evidence that the counter climbed from the
    reset to here.

    Glue call site: ``maybe_record_milestone`` (bin/_cctally_record.py), on the
    ``reset_event_id != 0 and max_existing is None`` branch only. The ``+ 1e-9``
    snap matches the one the glue applies to ``current_floor`` itself, so a
    percent one ULP below an integer classifies the same on both sides.

    The ``None`` leg is the kernel's own contract for an empty epoch, not a
    frequently-taken branch: at that call site the triggering capture's own row
    usually sits inside the query window and makes the ``MIN`` non-NULL. It is
    still reachable, because the window's upper bound falls back to ``as_of``
    when ``saved`` carries no ``capturedAt``, and because the stale-replica
    DELETE can remove the row between the snapshot write and this read. An
    epoch holding no stored observation has observed no climb, so it refuses.
    """
    if lowest_in_epoch_pct is None:
        return False
    return math.floor(float(lowest_in_epoch_pct) + 1e-9) < current_floor
