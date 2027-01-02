"""Weeks from recorded quota windows, and who owns a call in them (#1267).

A pure leaf module: stdlib only, no I/O, no provider names. An adapter gives
the windows it recorded; this module returns disjoint half-open periods, so a
call belongs to one week or to none.

Spec: docs/superpowers/specs/2027-01-01-1267-weekly-resets-design.md §4.
"""
from __future__ import annotations

import bisect
import datetime as dt
from dataclasses import dataclass

WEEK = dt.timedelta(days=7)

#: Starts less than this apart are one window.
JOIN_DISTANCE = dt.timedelta(seconds=600)

SOURCE_RESET = "reset"
SOURCE_EXTRAPOLATED = "extrapolated"
SOURCE_CALENDAR = "calendar"

WITHHELD_INSIDE_CURRENT = "inside_current_window"
WITHHELD_AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class KnownWeek:
    """One recorded window."""
    start: dt.datetime       # aware UTC
    end: dt.datetime         # its recorded reset
    payload: object = None   # the adapter's evidence
    cuts: tuple = ()         # ((instant, payload), ...): in-place resets, oldest first
    shown: bool = True       # False: it claims its time but gets no row
    final: bool = False      # the chosen open window: later starts take nothing from it


@dataclass(frozen=True)
class WeekPeriod:
    start: dt.datetime
    end: dt.datetime         # exclusive
    source: str              # "reset" | "extrapolated" | "calendar"
    known: "KnownWeek | None" = None
    payload: object = None   # of the window, or of its segment


@dataclass(frozen=True)
class PeriodSet:
    periods: "tuple[WeekPeriod, ...]"              # ascending, disjoint, half-open
    withheld: "tuple[tuple[KnownWeek, str], ...]"  # (window, reason)


def _overlaps(start, end, range_start, range_end) -> bool:
    """A half-open period against a range whose end counts as used time."""
    return end > range_start and start <= range_end


def _segments(window: KnownWeek, start: dt.datetime, end: dt.datetime):
    """The part of ``window`` from ``start`` to ``end``, divided at the cuts
    strictly inside it."""
    payload = window.payload
    for instant, later in window.cuts:
        if start < instant < end:
            yield WeekPeriod(start, instant, SOURCE_RESET, window, payload)
            start, payload = instant, later
        elif window.start < instant <= start:
            payload = later
    yield WeekPeriod(start, end, SOURCE_RESET, window, payload)


def _in_order(windows) -> "list[KnownWeek]":
    return sorted((w for w in windows if w.end > w.start),
                  key=lambda w: (w.start, w.end))


def _claims(windows) -> "list[tuple[KnownWeek, dt.datetime]]":
    """Each window with the end of its time: its reset or the next start."""
    ends = [min(window.end, following.start)
            for window, following in zip(windows, windows[1:])]
    return [(window, end)
            for window, end in zip(windows, ends + [w.end for w in windows[-1:]])
            if end > window.start]


def _free(start, end, claims):
    """The parts of ``start`` to ``end`` that no claim covers."""
    for window, claimed in claims:
        if window.start >= end:
            break
        if claimed > start:
            if window.start > start:
                yield start, window.start
            start = claimed
    if start < end:
        yield start, end


def _steps_back(first: dt.datetime, target: dt.datetime) -> "list[WeekPeriod]":
    """Seven-day steps that end at ``first`` and reach back to ``target``."""
    steps = []
    while first > target:
        steps.append(WeekPeriod(first - WEEK, first, SOURCE_EXTRAPOLATED))
        first -= WEEK
    steps.reverse()
    return steps


def reset_periods(known, *, range_start, range_end, oldest_usage,
                  anchor=None, fill=()) -> PeriodSet:
    """Disjoint weeks from recorded windows (spec R1-R4).

    Whole windows claim their time first: each ends at its reset or at the
    next start. Cuts then divide a window inside what it owns. ``fill`` windows
    own only what no window of ``known`` owns (R2a). Before the first start, or
    before an earlier ``anchor``, come seven-day steps back to the oldest
    usage. Nothing fills a gap or the time after the last window.
    """
    windows = _in_order(known)
    fill = [f for f in _in_order(fill)
            if all(abs(f.start - w.start) >= JOIN_DISTANCE for w in windows)]
    starts = [w.start for w in windows + fill]
    withheld = []
    final = next((w for w in windows if w.final), None)
    if final is not None:
        withheld = [(w, WITHHELD_INSIDE_CURRENT) for w in windows
                    if w is not final and w.start >= final.start]
        windows = [w for w in windows if w.start < final.start] + [final]
    withheld = [(w, WITHHELD_AMBIGUOUS) for w in windows
                if not w.shown] + withheld

    claims = _claims(windows)
    periods = [period for window, end in claims if window.shown
               for period in _segments(window, window.start, end)]
    for window, end in _claims(fill):
        if final is not None:
            end = min(end, final.start)
        for part in _free(window.start, end, claims):
            periods.extend(_segments(window, *part))
    periods.sort(key=lambda p: p.start)

    if anchor is not None:
        starts.append(anchor)
    if starts and oldest_usage is not None:
        periods = _steps_back(
            min(starts), max(range_start, oldest_usage)) + periods

    return PeriodSet(
        tuple(p for p in periods
              if _overlaps(p.start, p.end, range_start, range_end)),
        tuple((w, reason) for w, reason in withheld
              if _overlaps(w.start, w.end, range_start, range_end)))


def _civil_midnight(day: dt.date, tz) -> dt.datetime:
    naive = dt.datetime.combine(day, dt.time(0))
    # internal fallback: host-local intentional (tz is None)
    return naive.astimezone() if tz is None else naive.replace(tzinfo=tz)


def calendar_periods(*, range_start, range_end, tz, week_start_idx) -> PeriodSet:
    """Civil weeks of ``tz`` (``None``: the host's zone), with the zone's own
    offset on each date (spec R5)."""
    day = range_start.astimezone(tz).date()
    day -= dt.timedelta(days=(day.weekday() - week_start_idx) % 7)
    periods = []
    while (start := _civil_midnight(day, tz)) <= range_end:
        day += WEEK
        end = _civil_midnight(day, tz)
        if end > range_start:
            periods.append(WeekPeriod(
                start.astimezone(dt.timezone.utc),
                end.astimezone(dt.timezone.utc), SOURCE_CALENDAR))
    return PeriodSet(tuple(periods), ())


def split_usage(periods, items, *, at) -> "tuple[list[list], list]":
    """``items`` by the period that owns them, and those that none owns, each
    in time order. ``at`` gives an item's instant."""
    ordered = sorted(items, key=at)
    owned: "list[list]" = []
    outside: list = []
    position = 0
    for period in periods:
        first = bisect.bisect_left(ordered, period.start, lo=position, key=at)
        last = bisect.bisect_left(ordered, period.end, lo=first, key=at)
        outside += ordered[position:first]
        owned.append(ordered[first:last])
        position = last
    return owned, outside + ordered[position:]


def week_start_labels(starts, tz) -> "list[str]":
    """Each week's start date in ``tz`` (``None``: the host's zone), with its
    time where two weeks start on one date."""
    # internal fallback: host-local intentional (tz is None)
    local = [start.astimezone(tz) for start in starts]
    dates = [value.date().isoformat() for value in local]
    return [
        date if dates.count(date) == 1 else f"{date} {value:%H:%M}"
        for date, value in zip(dates, local)]


def row_indexes(periods, *, used, percents, instant) -> "list[int]":
    """The periods that are rows (spec R6): with usage, with a percent above
    0, or the newest recorded one while it contains ``instant``."""
    newest = max((i for i, p in enumerate(periods) if p.source == SOURCE_RESET),
                 default=None)
    return [
        i for i, period in enumerate(periods)
        if used[i] or (percents[i] or 0) > 0
        or (i == newest and period.start <= instant < period.end)
    ]
