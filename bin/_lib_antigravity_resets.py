"""How Antigravity quota readings are understood: which of them count, which
percents they cross, and where a quota started again (#1260).

One meter is answered by two views that lag behind each other by up to an
hour, so a lower reading alone proves nothing. The two detectors decide what a
reset is and the walk decides what the readings between two resets mean. Both
use the same rules, so a detector and a view never disagree about a reading.

Pure: no I/O, no SQL and only the standard library. A reading is any object
with ``receipt_id``, ``captured_at``, ``used_percent`` and ``raw_reset``, and
every sequence of readings is in ``(captured_at, receipt_id)`` order.
``docs/antigravity-gotchas.md`` has the evidence behind the limits.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import math

Position = tuple  # (journal segment, byte offset)

ZERO, PARTIAL, MOVED = "zero", "partial", "moved"
#: The version of the rules an event was found under.
RULES_VERSION = 1

#: A fall to below 1%, from the highest level: the views differ by one point
#: and the 5-hour meter often starts at 1.0003%, so one point is not enough.
ZERO_MIN_DROP = 1.05
#: A fall to 1% or more, from the level, by window length: the limits this
#: program uses for Claude's own credits.
PARTIAL_MIN_DROP = {10080: 25.0, 300: 5.0}
#: What makes several readings more than one late view.
SUSTAINED_CAPTURES = 3
SUSTAINED_SPAN = dt.timedelta(minutes=15)
#: How long after a reset a view can still show the value from before it.
SETTLING = dt.timedelta(hours=2)
#: A reading this far above the level in that time may be such a value.
HELD_RISE = 5.0
#: Members of one window differ by at most this much in their reset time.
RESET_TOLERANCE = dt.timedelta(seconds=600)
_EPS = 1e-9


@dataclasses.dataclass(frozen=True)
class Found:
    """What a detector found. ``confirming`` is the reading that proved it,
    ``high_percent`` the highest level before the fall, and
    ``previous_reset`` the reset time that a moved one replaced."""

    kind: str
    prior: object
    first: object
    confirming: object
    high_percent: float
    previous_reset: "dt.datetime | None" = None


@dataclasses.dataclass(frozen=True)
class Reset:
    """One stored reset with its corrections. ``added`` says that somebody
    recorded it by hand, ``found`` where the journal first proved it (None
    when only added), ``revision`` its newest correction (0 without one)."""

    id: str
    kind: str
    effective_at: dt.datetime
    resets_at: dt.datetime
    previous_resets_at: "dt.datetime | None"
    prior_receipt_id: str
    prior_at: dt.datetime
    prior_percent: float
    high_percent: float
    first_receipt_id: str
    first_percent: float
    confirming_receipt_id: "str | None"
    confirmed_at: "dt.datetime | None"
    found: "Position | None" = None
    added: bool = False
    removed: bool = False
    revision: int = 0

    def counts(self, at: dt.datetime) -> bool:
        """Whether a view of the instant ``at`` knows this reset."""
        if self.removed:
            return False
        since = self.effective_at if self.added else self.confirmed_at
        return since is not None and at >= since

    def covers(self, at: dt.datetime) -> bool:
        """Whether a first lower reading at ``at`` is this same fall."""
        until = self.confirmed_at or self.effective_at + SUSTAINED_SPAN
        return self.prior_at < at <= until


@dataclasses.dataclass(frozen=True)
class Crossing:
    """One percent of one segment. ``reading`` is where the meter crossed it
    and ``support`` the reading that made it count, at or after that one."""

    percent: int
    segment: int
    reading: object
    support: object


@dataclasses.dataclass(frozen=True)
class Segment:
    """The part of a window between two resets. ``base_percent`` is what the
    meter showed at its start and ``start_percent`` the highest percent that
    it does not cross again; the rest comes from readings that count."""

    index: int
    reset: "Reset | None"
    base_percent: float
    start_percent: int
    peak_percent: "float | None"
    first: object
    last: object


@dataclasses.dataclass(frozen=True)
class Walk:
    """``current`` is the newest reading that counts, and ``waiting`` the
    newest reading when it does not."""

    segments: "tuple[Segment, ...]"
    crossings: "tuple[Crossing, ...]"
    current: object
    waiting: object
    counted: "frozenset[str]"


def whole_percent(used: float) -> int:
    return math.floor(used + _EPS)


def _key(reading) -> tuple:
    return (reading.captured_at, reading.receipt_id)


def _boundary(reset: Reset) -> tuple:
    return (reset.effective_at, reset.first_receipt_id)


def _is_evidence(reading) -> bool:
    """Its own reset time decides, never the window's end, which a later
    receipt can move."""
    return reading.captured_at < reading.raw_reset


class _Run:
    """Distinct capture times of successive readings."""

    __slots__ = ("start", "last", "count")

    def __init__(self, when: dt.datetime):
        self.start = self.last = when
        self.count = 1

    def add(self, when: dt.datetime) -> None:
        if when != self.last:
            self.last = when
            self.count += 1

    @property
    def sustained(self) -> bool:
        return (self.count >= SUSTAINED_CAPTURES
                and self.last - self.start >= SUSTAINED_SPAN)


class _Meter:
    """One segment, reading by reading. A later reading never changes what an
    earlier one gave."""

    def __init__(self, index: int = 0, reset: "Reset | None" = None,
                 ceiling: float = 0.0, *, in_place: bool = False):
        self.index = index
        self.reset = reset
        self.start = 0 if reset is None else whole_percent(reset.first_percent)
        self.reached = self.start  # the highest percent that counts
        self.ceiling = ceiling     # the highest level of the earlier segments
        self.high = 0.0            # the highest level of this one
        self.level = None          # the newest reading that counts and is evidence
        self.counted: list = []
        self.crossings: "list[Crossing]" = []
        self.newest = None
        self._until = reset.effective_at + SETTLING if in_place else None
        self._waiting: list = []
        self._pending: "dict[int, tuple]" = {}  # percent: (opening, its run)
        self._above: "_Run | None" = None
        # What a further fall is measured from, after the settling time.
        self.proof_level = None
        self.proof_high = 0.0
        self._top = 0.0
        #: The highest level that already lay under an earlier one.
        self.proof_second = 0.0

    def feed(self, reading) -> None:
        used = reading.used_percent
        whole = whole_percent(used)
        self.newest = reading
        if self._held(reading):
            self._waiting.append(reading)
            return
        for percent in [p for p in self._pending if p > whole]:
            del self._pending[percent]
        # At or under the earlier high a value may be one from before the
        # reset, so its percents wait for support.
        trusted = self.index == 0 or used > self.ceiling
        before = self.reached
        for _opening, run in self._pending.values():
            run.add(reading.captured_at)
        supported = []
        for percent in sorted(self._pending):
            opening, run = self._pending[percent]
            repeated = (reading.captured_at > opening.captured_at
                        and used != opening.used_percent)
            if not (trusted or repeated or run.sustained):
                break  # every higher percent waits with it
            del self._pending[percent]
            supported.append((percent, opening))
            self.reached = percent
            if _is_evidence(reading) and _is_evidence(opening):
                # Both readings support at least the lower of the two.
                self._set_level(opening if opening.used_percent < used else reading)
        for percent in range(max([self.reached, *self._pending]) + 1, whole + 1):
            if trusted:
                supported.append((percent, reading))
                self.reached = percent
            else:
                self._pending[percent] = (reading, _Run(reading.captured_at))
        for percent, opening in supported:
            crossed = (opening if whole_percent(opening.used_percent) <= self.reached
                       else reading)
            self.crossings.append(Crossing(percent, self.index, crossed, reading))
        if self.reached > before and self._waiting:
            still = []
            for waiting in self._waiting:
                counts = whole_percent(waiting.used_percent) <= self.reached
                (self.counted if counts else still).append(waiting)
            self._waiting = still
        if whole <= self.reached:
            self.counted.append(reading)
            if _is_evidence(reading):
                self._set_level(reading)
        else:
            self._waiting.append(reading)

    def _held(self, reading) -> bool:
        """Whether a reading soon after a reset is probably the value from
        before it: far above the level and nearer to the earlier high."""
        if self._until is None or reading.captured_at >= self._until:
            return False
        used = reading.used_percent
        level = self.level.used_percent if self.level is not None else float(self.reached)
        if used - level < HELD_RISE - _EPS or used - level <= self.ceiling - used:
            self._above = None
            return False
        if used <= self.ceiling + ZERO_MIN_DROP:
            self._above = None
            return True
        # Well above that high it is no old value, once it lasts.
        if self._above is None:
            self._above = _Run(reading.captured_at)
        else:
            self._above.add(reading.captured_at)
        return not self._above.sustained

    def _set_level(self, reading) -> None:
        self.level = reading
        self.high = max(self.high, reading.used_percent)
        if self._until is not None and reading.captured_at < self._until:
            return
        self.proof_level = reading
        self.proof_high = max(self.proof_high, reading.used_percent)
        if reading.used_percent < self._top - _EPS:
            self.proof_second = max(self.proof_second, reading.used_percent)
        self._top = max(self._top, reading.used_percent)

    def restart_proof(self, reading) -> None:
        self.proof_level = reading
        self.proof_high = self._top = reading.used_percent
        self.proof_second = 0.0

    def segment(self) -> Segment:
        counted = sorted(self.counted, key=_key)
        return Segment(
            index=self.index, reset=self.reset,
            base_percent=0.0 if self.start < 1 else self.reset.first_percent,
            start_percent=self.start,
            peak_percent=max((r.used_percent for r in counted), default=None),
            first=counted[0] if counted else None,
            last=counted[-1] if counted else None)


class Reader:
    """The segments of one window, reading by reading, in stored order."""

    def __init__(self, resets, opened_by: "Reset | None" = None):
        self._resets = tuple(resets)
        self._index = 0
        self.meters = [_Meter(0, opened_by)]

    def feed(self, reading) -> None:
        while (self._index < len(self._resets)
               and _key(reading) >= _boundary(self._resets[self._index])):
            self._open_next()
        self.meters[-1].feed(reading)

    def _open_next(self) -> None:
        self.meters.append(_following(self.meters[-1], self._resets[self._index]))
        self._index += 1

    def finish(self) -> "list[_Meter]":
        """Every segment, those included that no reading has reached."""
        while self._index < len(self._resets):
            self._open_next()
        return self.meters


def _meters(readings, resets, opened_by: "Reset | None" = None) -> "list[_Meter]":
    reader = Reader(resets, opened_by)
    for reading in readings:
        reader.feed(reading)
    return reader.finish()


def _following(meter: _Meter, reset: Reset) -> _Meter:
    return _Meter(meter.index + 1, reset, max(meter.ceiling, meter.high), in_place=True)


def resets_of(resets, lo: dt.datetime, hi: dt.datetime) -> tuple:
    """How ``resets`` divide the window whose reset times reach from ``lo`` to
    ``hi``: those inside it, the move that opened it and the one that ended
    it. A move between two reset times of one window lies inside it."""
    inside, opened, ended = [], None, None
    for reset in resets:
        here = lo <= reset.resets_at <= hi
        if reset.kind == MOVED:
            before = lo <= reset.previous_resets_at <= hi
            if here and not before:
                if opened is None or _boundary(opened) < _boundary(reset):
                    opened = reset
                continue
            if before and not here:
                if ended is None or _boundary(reset) < _boundary(ended):
                    ended = reset
                continue
        if here:
            inside.append(reset)
    return tuple(inside), opened, ended


def owned_readings(readings, opened_by: "Reset | None", ended_by: "Reset | None") -> tuple:
    """A window's readings without those that belong to the other window of a
    move: before its time they are the earlier one's, from it on the later's."""
    return tuple(r for r in readings
                 if (opened_by is None or r.captured_at >= opened_by.effective_at)
                 and (ended_by is None or r.captured_at < ended_by.effective_at))


def owned_resets(resets, opened_by: "Reset | None", ended_by: "Reset | None") -> tuple:
    return tuple(r for r in resets
                 if (opened_by is None or r.effective_at >= opened_by.effective_at)
                 and (ended_by is None or r.effective_at < ended_by.effective_at))


def walk(readings, resets, *, opened_by: "Reset | None" = None,
         ended_by: "Reset | None" = None) -> Walk:
    """What the readings of one window mean. ``resets`` are the ones that
    count inside it, in ``(effective_at, id)`` order; ``opened_by`` and
    ``ended_by`` are moves that count and began or ended it."""
    meters = _meters(owned_readings(readings, opened_by, ended_by),
                     owned_resets(resets, opened_by, ended_by), opened_by)
    segments = tuple(meter.segment() for meter in meters)
    current = next((s.last for s in reversed(segments) if s.last is not None), None)
    newest = next((m.newest for m in reversed(meters) if m.newest is not None), None)
    counted = frozenset(r.receipt_id for m in meters for r in m.counted)
    return Walk(
        segments=segments, crossings=tuple(c for m in meters for c in m.crossings),
        current=current, counted=counted,
        waiting=newest if newest is not None and newest.receipt_id not in counted
        else None)


class InPlaceDetector:
    """Finds the next reset inside one window with an unchanged reset time.

    ``resets`` are the stored ones of the window that are not removed,
    ``readings_before`` its readings before the last of them and ``removed``
    the removed ones. The window's other readings go to :meth:`feed`; after a
    result the detector is spent, and the caller starts one behind it."""

    def __init__(self, window_minutes: int, readings_before, resets, removed):
        self._limit = PARTIAL_MIN_DROP[window_minutes]
        self._removed = tuple(removed)
        self._meter = _meters(readings_before, tuple(resets))[-1]
        self._prior = None  # set while a candidate is open
        self._first = None
        self._high = 0.0
        self._lows: "_Run | None" = None

    def feed(self, reading) -> "Found | None":
        used = reading.used_percent
        whole = whole_percent(used)
        meter = self._meter
        if self._prior is not None:
            prior, first = self._prior, self._first
            halfway = (prior.used_percent + first.used_percent) / 2
            if used < prior.used_percent and (whole < 1 or used <= halfway + _EPS):
                if _is_evidence(reading):
                    self._lows.add(reading.captured_at)
                    if self._lows.sustained:
                        return Found(
                            ZERO if whole_percent(first.used_percent) < 1 else PARTIAL,
                            prior, first, reading, self._high)
                meter.feed(reading)
                return None
            self._prior = None
        level = meter.proof_level
        if (_is_evidence(reading) and level is not None and used < level.used_percent
                and used < meter.proof_second
                and (meter.proof_high - used >= ZERO_MIN_DROP - _EPS if whole < 1
                     else level.used_percent - used >= self._limit - _EPS)):
            if any(reset.covers(reading.captured_at) for reset in self._removed):
                meter.feed(reading)
                meter.restart_proof(reading)
                return None
            self._prior, self._first = level, reading
            self._high = meter.proof_high
            self._lows = _Run(reading.captured_at)
        meter.feed(reading)
        return None


class MovedDetector:
    """Finds the move of the reset time from one window to its neighbour with
    a later one. ``before`` are the earlier window's readings before
    ``first``, the later one's first reading; the readings after it go to
    :meth:`feed` in stored order. ``resets`` and ``opened_by`` are the earlier
    window's, which decide what counts in it. ``possible`` is false when no
    further reading can prove a move."""

    def __init__(self, before, first, resets=(), opened_by: "Reset | None" = None):
        state = walk(before, [r for r in resets if r.effective_at < first.captured_at],
                     opened_by=opened_by)
        self._prior, self._first = state.current, first
        self._high = state.segments[-1].peak_percent
        self._run: "_Run | None" = None
        self.possible = self._falls()
        if self.possible:
            self._run = _Run(first.captured_at)

    def _falls(self) -> bool:
        prior, first = self._prior, self._first
        if (prior is None or prior.raw_reset >= first.raw_reset
                or first.captured_at >= prior.raw_reset or not _is_evidence(first)):
            return False
        drop = prior.used_percent - first.used_percent
        return drop > 0 and (whole_percent(first.used_percent) < 1
                             or drop >= ZERO_MIN_DROP - _EPS)

    def feed(self, reading, is_later: bool) -> "Found | None":
        """The run may start late, because a view can go on showing the
        earlier window for a while."""
        if not self.possible:
            return None
        if not is_later:
            self._run = None
        elif _is_evidence(reading):
            if self._run is None:
                self._run = _Run(reading.captured_at)
            else:
                self._run.add(reading.captured_at)
            if self._run.sustained:
                return Found(MOVED, self._prior, self._first, reading, self._high,
                             self._prior.raw_reset)
        return None


def too_near(earlier: dt.datetime, later: dt.datetime, window_minutes: int) -> bool:
    """Whether two windows with these reset times cannot both be whole."""
    apart = later - earlier
    return dt.timedelta(0) < apart < dt.timedelta(minutes=window_minutes) - RESET_TOLERANCE
