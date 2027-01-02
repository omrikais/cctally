"""`codex weekly` by quota week (#1267): windows and usage into sections.

Reads the retained 7-day windows and the accounting of one certified cache
snapshot, gives every partition (root, account, model pool) one timeline of
weeks through the pure kernel ``_lib_weekly_periods``, and returns sections
for the command to render. It writes nothing and renders nothing.

Spec: docs/superpowers/specs/2027-01-01-1267-weekly-resets-design.md §5.
"""
from __future__ import annotations

import bisect
import dataclasses
import datetime as dt
import hashlib
import json
import sqlite3
import sys
from dataclasses import dataclass

import _lib_accounts
import _lib_weekly_periods as weekly
from _cctally_core import store_refusal_text
from _lib_codex_pools import codex_model_scoped_quota_pool, codex_quota_row_pool
from _lib_display_tz import _resolve_tz
from _lib_fmt import stable_sum
from _lib_quota import QuotaObservation, build_blocks, build_history, physical_order_key

#: Starts, and cuts, less than this apart are one (C4, C13); a reading more
#: than this after the next start shows that two windows ran at once (C16).
JOIN_DISTANCE = weekly.JOIN_DISTANCE

#: An in-place reset (C10, C11): a percent at or below LOW, at least DROP below
#: the highest one of its segment, confirmed by later readings.
RESET_LOW = 1.0
RESET_DROP = 5.0
RESET_CONFIRMATIONS = 3
RESET_CONFIRM_AFTER = dt.timedelta(minutes=30)

#: No period is longer than a week and the distance its members may differ by,
#: so a read from this far before the range holds its first period whole.
_BEFORE_RANGE = dt.timedelta(days=8)

# How long the report waits for another ingest, such as the one a Codex hook
# runs, before it refuses: unlike calendar weeks it has no reader without one.
INGEST_WAIT_SECONDS = 10.0

OVERLAPPING_WINDOWS = "overlapping_windows"
UNATTRIBUTED_WINDOW = "unattributed_window"
BOUNDS_USED_BY_ACCOUNT = "bounds_used_by_account"
#: The limit IDs of the account's own weekly limit.
_STANDARD_LIMIT_IDS = (None, "", "codex")


def _cctally():
    return sys.modules["cctally"]


def in_place_cuts(
    readings: "list[QuotaObservation]",
) -> "tuple[tuple[dt.datetime, QuotaObservation], ...]":
    """The confirmed in-place resets in the readings of one identity and one
    reset, given in ``physical_order_key`` order (C11, C12).

    ``peak`` is the highest percent of the current segment. A fall is a
    candidate until later readings confirm it or return to half the peak. The
    latest confirmed reset is withdrawn when the percent jumps back over the
    bands it would climb through after a real one; the next confirmed reset
    settles it."""
    cuts: "list[tuple[dt.datetime, QuotaObservation]]" = []
    latest = None      # (peak it fell from, segment start before it)
    climbed = [False, False]   # a reading in [peak/4, peak/2), [peak/2, 3·peak/4)
    candidate = None   # (index, peak, later capture times)
    start, peak, index = 0, 0.0, 0

    def undivided_peak() -> float:
        return max(r.used_percent for r in readings[start:index + 1])

    while index < len(readings):
        reading = readings[index]
        percent, at = reading.used_percent, reading.captured_at
        if latest is not None:
            fell_from = latest[0]
            if (percent >= fell_from / 2 and not climbed[0]
                    or percent >= 3 * fell_from / 4 and not climbed[1]):
                start, latest, candidate = latest[1], None, None
                cuts.pop()
                peak = undivided_peak()
                index += 1
                continue
            climbed[0] |= fell_from / 4 <= percent < fell_from / 2
            climbed[1] |= fell_from / 2 <= percent < 3 * fell_from / 4
        if candidate is not None:
            low, fell_from, later = candidate
            if percent >= fell_from / 2:
                candidate, peak = None, undivided_peak()
            elif at > readings[low].captured_at:
                later.add(at)
                if (len(later) >= RESET_CONFIRMATIONS
                        and at - readings[low].captured_at >= RESET_CONFIRM_AFTER):
                    cuts.append((readings[low].captured_at, readings[low]))
                    latest, climbed = (fell_from, start), [False, False]
                    start, peak = low, readings[low].used_percent
                    candidate, index = None, low
        elif percent <= RESET_LOW and peak - percent >= RESET_DROP:
            candidate = (index, peak, set())
        else:
            peak = max(peak, percent)
        index += 1
    return tuple(cuts)


@dataclass(frozen=True)
class CodexWeek:
    start: dt.datetime
    end: dt.datetime                     # exclusive: the time the row owns
    resets_at: "dt.datetime | None"      # the recorded reset
    source: str                          # "reset" | "extrapolated" | "calendar"
    used_percent: "float | None"
    rate: "float | None"
    rate_withheld: "str | None"
    bucket: object                       # CodexBucketUsage
    is_current: bool


@dataclass(frozen=True)
class CodexSection:
    key: str
    label: str
    state: str                           # "ok" | "no_history"
    pool: "str | None"
    source_root_key: str
    account_key: str
    logical_limit_key: "str | None"      # None when several limits were merged
    weeks: "tuple[CodexWeek, ...]"       # ascending
    outside: "object | None"             # CodexBucketUsage of calls in no week
    totals: object                       # CodexBucketUsage
    withheld: tuple                      # ((start, reset, reason, percent), ...)
    other_limits: tuple                  # QuotaObservation: each limit's newest
    current_window: "dict | None"        # a divided open window, whole
    counted_from: dt.datetime
    outside_from: "dt.datetime | None" = None


@dataclass(frozen=True)
class CodexWeeksReport:
    sections: "tuple[CodexSection, ...]"
    totals: object
    cut: dt.datetime
    entries: tuple
    decorated: bool                      # R8: account names and keys may appear


@dataclass(frozen=True)
class _Window:
    """One recorded 7-day window of one identity."""
    identity: object
    start: dt.datetime
    end: dt.datetime
    newest: QuotaObservation                  # by the report's instant
    eligible: "QuotaObservation | None"       # by the cut of the report

    @property
    def partition(self) -> "tuple[str, str, str | None]":
        return (self.identity.source_root_key, self.identity.account_key,
                codex_quota_row_pool(self.identity.logical_limit_key,
                                     self.newest.identity.limit_name))

    @property
    def reset_group(self) -> "tuple[str, int]":
        return self.identity.source_root_key, int(self.end.timestamp())


@dataclass(frozen=True)
class _Evidence:
    """What a period knows about its percent."""
    percent: "float | None"
    rate_withheld: "str | None" = None


def _recorded_windows(quota, histories, at_cut, *, as_of, cut) -> "list[_Window]":
    """Every retained 7-day window (C2). ``at_cut`` holds the heads read at a
    cut before ``as_of``, or is ``None`` when the two are one instant."""
    def blocks(population):
        return [block for history in population
                if history.identity.window_minutes == quota.CODEX_WEEKLY_WINDOW_MINUTES
                for block in build_blocks(history.physical_observations)]

    eligible = {}
    for block in blocks(histories if at_cut is None else at_cut):
        reading, captured = quota._codex_window_reading(block, cut)
        eligible[block.identity, block.resets_at] = reading if captured else None
    return [
        _Window(identity=block.identity, start=block.nominal_start_at,
                end=block.resets_at,
                newest=quota._codex_window_reading(block, as_of)[0],
                eligible=eligible.get((block.identity, block.resets_at)))
        for block in blocks(histories)]


def _open_windows(quota, histories, as_of) -> set:
    """The windows `--current-window` would choose from (C5)."""
    return {
        (block.identity, block.resets_at)
        for history in histories
        for _history, _baseline, block in
        quota._codex_open_weekly_candidates((history,), as_of)[0]}


@dataclass(frozen=True)
class _Timeline:
    """The windows of one partition: joined members, oldest start first."""
    clusters: "tuple[tuple[_Window, ...], ...]"
    final: "_Window | None"
    other_limits: "tuple[_Window, ...]"
    lent: "tuple[tuple[_Window, ...], ...]" = ()   # C4a: windows without an account
    away: "tuple[_Window, ...]" = ()               # those whose bounds another uses


def _reading_order(window: _Window) -> tuple:
    return (*physical_order_key(window.newest), window.identity.logical_limit_key)


def _own_limit(windows, pool) -> "tuple[list[_Window], list[_Window]]":
    """C6: the windows of the limit that owns the account's usage, and those of
    other account-wide limits. A model pool is one limit."""
    def limit_of(window):
        limit_id = window.newest.identity.limit_id
        return None if limit_id in _STANDARD_LIMIT_IDS else limit_id

    if pool is not None or not windows:
        return list(windows), []
    limits = {limit_of(window) for window in windows}
    owner = None if None in limits else limit_of(max(windows, key=_reading_order))
    return ([w for w in windows if limit_of(w) == owner],
            [w for w in windows if limit_of(w) != owner])


def _joined(windows) -> "list[tuple[_Window, ...]]":
    """Windows that start less than ``JOIN_DISTANCE`` apart are one (C4)."""
    clusters: "list[list[_Window]]" = []
    for window in sorted(windows, key=lambda w: (w.start, w.end)):
        if clusters and window.start - clusters[-1][0].start < JOIN_DISTANCE:
            clusters[-1].append(window)
        else:
            clusters.append([window])
    return [tuple(cluster) for cluster in clusters]


def _timeline(windows, opened, pool, *, lent=(), away=()) -> _Timeline:
    """One timeline for one partition (C4-C6). The single open window goes
    first and alone: what would join it adds nothing to it."""
    open_now = [w for w in windows if (w.identity, w.end) in opened]
    final = open_now[0] if len(open_now) == 1 else None
    own, others = _own_limit(windows, pool)
    if final is not None:
        own = [w for w in own
               if w is not final and abs(w.start - final.start) >= JOIN_DISTANCE]
        others = [w for w in others if w is not final]
    joined = _joined(own)
    if final is not None:
        joined = sorted(joined + [(final,)], key=lambda c: c[0].start)
    return _Timeline(tuple(joined), final, tuple(others),
                     lent=tuple(_joined(lent)), away=tuple(away))


class _Readings:
    """The complete readings of the windows that need them (C10, C13), up to
    the cut. Only candidates and the members of divided windows are read."""

    def __init__(self, quota, conn, cut) -> None:
        self._quota, self._conn, self._cut = quota, conn, cut
        self._groups = quota.load_codex_weekly_reset_groups(
            conn, low=RESET_LOW, high=RESET_DROP)
        self._loaded: set = set()
        self._blocks: dict = {}

    def may_hold_reset(self, window: _Window) -> bool:
        group = self._groups.get(window.reset_group)
        return group is not None and group.may_hold_reset

    def load(self, windows) -> None:
        wanted = {w.reset_group for w in windows} - self._loaded
        self._loaded |= wanted
        raw = [coordinates for key in wanted if key in self._groups
               for coordinates in self._groups[key].physical_groups]
        if raw:
            for block in build_blocks(self._quota.load_codex_quota_observations(
                    cache_conn=self._conn, physical_groups=raw)):
                self._blocks[block.identity, block.resets_at] = [
                    reading for reading in block.physical_observations
                    if reading.captured_at <= self._cut]

    def of(self, window: _Window) -> "list[QuotaObservation]":
        return self._blocks.get((window.identity, window.end), [])


def _cluster_cuts(cluster, readings: _Readings) -> tuple:
    """The in-place resets of a joined window: those of its members, with cuts
    less than ``JOIN_DISTANCE`` apart as one, the earliest (C13)."""
    found = sorted(
        (cut for window in cluster if readings.may_hold_reset(window)
         for cut in in_place_cuts(readings.of(window))),
        key=lambda cut: physical_order_key(cut[1]))
    kept: list = []
    for cut in found:
        if not kept or cut[0] - kept[-1][0] >= JOIN_DISTANCE:
            kept.append(cut)
    return tuple(kept)


def _segment_percents(cluster, cuts, readings: _Readings) -> "list[float | None]":
    """One percent for the time before, between and after ``cuts``: the highest
    of the members' newest readings there (C4, C13)."""
    bounds = [physical_order_key(reading) for _instant, reading in cuts]
    newest: "list[list[float]]" = [[] for _ in range(len(cuts) + 1)]
    for window in cluster:
        last: dict = {}
        for reading in readings.of(window):
            last[bisect.bisect_right(bounds, physical_order_key(reading))] = (
                reading.used_percent)
        for segment, percent in last.items():
            newest[segment].append(percent)
    return [max(percents, default=None) for percents in newest]


def _overlapping(clusters, final) -> set:
    """The windows that ran at once with another one (C16): the newest reading
    of the earlier lies after the start of the later. A window can outlive more
    than the next one."""
    found: set = set()
    for index, cluster in enumerate(clusters):
        newest = max((w.eligible.captured_at for w in cluster
                      if w.eligible is not None), default=None)
        for following in clusters[index + 1:]:
            if (newest is None or newest - following[0].start <= JOIN_DISTANCE
                    or final is not None and following[0].start > final.start):
                break
            found |= {*cluster, *following}
    return found


def _known_weeks(timeline: _Timeline, readings: _Readings) -> tuple:
    """``(windows, lent windows)`` of one partition for the kernel, with each
    part's percent. A lent window (C4a) has none, because its usage does not
    prove whose meter it was; beside a window of the account it still blanks
    that one's rate."""
    beside = [cluster for cluster in timeline.lent if all(
        abs(cluster[0].start - own[0].start) >= JOIN_DISTANCE
        for own in timeline.clusters)]
    overlapping = _overlapping(
        sorted([*timeline.clusters, *beside], key=lambda c: c[0].start),
        timeline.final)

    def week(cluster, *, is_lent: bool):
        cuts = _cluster_cuts(cluster, readings)
        if is_lent:
            parts = [_Evidence(None, UNATTRIBUTED_WINDOW)] * (len(cuts) + 1)
        else:
            if cuts:
                readings.load(cluster)
                percents = _segment_percents(cluster, cuts, readings)
            else:
                percents = [max((w.eligible.used_percent for w in cluster
                                 if w.eligible is not None), default=None)]
            reason = OVERLAPPING_WINDOWS if cluster[0] in overlapping else None
            parts = [_Evidence(percent, percent and reason or None)
                     for percent in percents]
        return weekly.KnownWeek(
            start=cluster[0].start, end=max(w.end for w in cluster),
            payload=parts[0],
            cuts=tuple((instant, part) for (instant, _reading), part
                       in zip(cuts, parts[1:])),
            final=cluster[0] is timeline.final)

    return (tuple(week(cluster, is_lent=False) for cluster in timeline.clusters),
            tuple(week(cluster, is_lent=True) for cluster in timeline.lent))


def _bucket(agg, key: str, entries, speed: str):
    """One ``CodexBucketUsage`` over ``entries``, zero when there are none."""
    found = agg._aggregate_codex_buckets(
        entries, key_fn=lambda _entry: key, speed=speed)
    return found[0] if found else agg.CodexBucketUsage(
        bucket=key, input_tokens=0, cached_input_tokens=0, output_tokens=0,
        reasoning_output_tokens=0, total_tokens=0, cost_usd=0.0, models=[],
        model_breakdowns=[])


_FIGURES = ("input_tokens", "cached_input_tokens", "output_tokens",
            "reasoning_output_tokens", "total_tokens")


def _sum_buckets(agg, key: str, buckets):
    """The figures of ``buckets`` together, without their model breakdown."""
    return agg.CodexBucketUsage(
        bucket=key,
        **{name: sum(getattr(b, name) for b in buckets) for name in _FIGURES},
        cost_usd=stable_sum(b.cost_usd for b in buckets),
        models=list(dict.fromkeys(m for b in buckets for m in b.models)),
        model_breakdowns=[])


@dataclass(frozen=True)
class _Scope:
    """What every section of one report shares."""
    as_of: dt.datetime
    cut: dt.datetime
    range_start: dt.datetime
    range_end: dt.datetime
    speed: str
    tz: object
    week_start_idx: int


def _instant(entry) -> dt.datetime:
    return entry.timestamp


def _whole_window(agg, final, known, entries, scope: _Scope) -> "dict | None":
    """C14: a divided open window as `--current-window` gives it."""
    divided = any(week.final and week.cuts for week in known)
    if not divided or final.start > scope.cut:
        return None
    first = bisect.bisect_left(entries, final.start, key=_instant)
    last = bisect.bisect_right(entries, scope.cut, key=_instant)
    return {"start": final.start, "resets_at": final.end,
            "used_percent": final.eligible.used_percent,
            "bucket": _bucket(agg, "", entries[first:last], scope.speed)}


def _week(agg, period, entries, scope: _Scope) -> CodexWeek:
    bucket = _bucket(
        agg, period.start.astimezone(scope.tz).date().isoformat(), entries,
        scope.speed)
    evidence = period.payload or _Evidence(None)
    percent = evidence.percent
    return CodexWeek(
        start=period.start, end=period.end,
        resets_at=period.known.end if period.known else None,
        source=period.source, used_percent=percent,
        # A week without calls here has no rate: its percent came from elsewhere.
        rate=(bucket.cost_usd / percent
              if percent and entries and not evidence.rate_withheld else None),
        rate_withheld=evidence.rate_withheld,
        bucket=bucket, is_current=period.start <= scope.as_of < period.end)


def _section(agg, partition, timeline, weeks, entries, scope: _Scope):
    """``(section, counted entries)`` of one partition, or ``None`` when the
    range holds nothing to show of it, as for a limit that was recorded and
    never used. ``weeks`` is what ``_known_weeks`` gives.
    ``entries`` are its calls in time order, from before the range on, so its
    first period is whole (W6)."""
    root, account, pool = partition
    known, fill = weeks
    oldest = entries[0].timestamp if entries else None
    recorded = bool(known or fill or timeline.away)
    if recorded:
        found = weekly.reset_periods(
            known, range_start=scope.range_start, range_end=scope.range_end,
            oldest_usage=oldest, fill=fill,
            anchor=min((w.start for w in timeline.away), default=None))
    else:
        found = weekly.calendar_periods(
            range_start=max(scope.range_start, oldest),
            range_end=scope.range_end, tz=scope.tz,
            week_start_idx=scope.week_start_idx)
    counted_from = min([scope.range_start, *(p.start for p in found.periods[:1])])
    counted = entries[bisect.bisect_left(entries, counted_from, key=_instant):]
    others: dict = {}
    for window in sorted(timeline.other_limits, key=_reading_order):
        if window.start <= scope.range_end and window.end > scope.range_start:
            others[window.identity] = window.newest
    withheld = [
        *((w.start, w.end, reason, w.payload.percent)
          for w, reason in found.withheld),
        *((w.start, w.end, BOUNDS_USED_BY_ACCOUNT,
           w.eligible.used_percent if w.eligible else None)
          for w in sorted(timeline.away, key=lambda w: w.start)
          if w.start <= scope.range_end and w.end > scope.range_start)]
    owned, outside = weekly.split_usage(found.periods, counted, at=_instant)
    rows = weekly.row_indexes(
        found.periods, used=[bool(calls) for calls in owned],
        percents=[p.payload.percent if p.payload else None for p in found.periods],
        instant=scope.as_of)
    if not (rows or outside or withheld or others):
        return None
    weeks = tuple(_week(agg, found.periods[i], owned[i], scope) for i in rows)
    outside_bucket = _bucket(agg, "", outside, scope.speed) if outside else None
    limits = {w.identity.logical_limit_key
              for cluster in timeline.clusters + timeline.lent for w in cluster}
    return CodexSection(
        key=hashlib.sha256(json.dumps(partition).encode()).hexdigest()[:16],
        label="", state="ok" if recorded else "no_history", pool=pool,
        source_root_key=root, account_key=account,
        logical_limit_key=limits.pop() if len(limits) == 1 else None,
        weeks=weeks, outside=outside_bucket,
        totals=_sum_buckets(agg, "", [
            *(week.bucket for week in weeks),
            *([outside_bucket] if outside_bucket else [])]),
        withheld=tuple(withheld),
        other_limits=tuple(others.values()),
        current_window=_whole_window(
            agg, timeline.final, known, entries, scope),
        counted_from=counted_from,
        outside_from=outside[0].timestamp if outside else None,
    ), counted


def _borrowers(windows, usage: dict, cut) -> "dict[_Window, tuple]":
    """C4a: for each window without an account whose calls all name one real
    account, the partition that takes its bounds. ``usage`` holds the calls
    from before the windows that matter, of every account. A window of another
    limit than the account's own stays where it is (C6)."""
    by_pool: dict = {}
    for (root, account, pool), entries in usage.items():
        by_pool.setdefault((root, pool), []).append((account, entries))
    found = {}
    for window in windows:
        root, account, pool = window.partition
        if account != _lib_accounts.UNATTRIBUTED:
            continue
        named = set()
        for name, entries in by_pool.get((root, pool), ()):
            first = bisect.bisect_left(entries, window.start, key=_instant)
            if (first < len(entries) and entries[first].timestamp < window.end
                    and entries[first].timestamp <= cut):
                named.add(name)
        if len(named) == 1 and named != {_lib_accounts.UNATTRIBUTED}:
            found[window] = (root, named.pop(), pool)
    for partition in set(found.values()):
        members = [w for w in windows
                   if partition in (w.partition, found.get(w))]
        for other in _own_limit(members, partition[2])[1]:
            found.pop(other, None)
    return found


def _lenders(windows, usage: dict, scope: _Scope, read) -> "dict[_Window, tuple]":
    """``_borrowers`` with the calls it needs. ``usage`` begins shortly before
    the range. An older window can still decide where the steps back of an
    account begin, when the account has no week from before the range; then
    ``read`` gives the calls since the oldest window."""
    found = _borrowers(windows, usage, scope.cut)
    nameless = [w for w in windows
                if w.identity.account_key == _lib_accounts.UNATTRIBUTED]
    oldest = min((w.start for w in nameless), default=None)
    if oldest is None or oldest >= scope.range_start - _BEFORE_RANGE:
        return found
    bounded = {found.get(w, w.partition) for w in windows
               if w.start <= scope.range_start and (
                   w.start >= scope.range_start - _BEFORE_RANGE if w in found
                   else w.partition[1] != _lib_accounts.UNATTRIBUTED)}
    if all(account == _lib_accounts.UNATTRIBUTED
           or (root, account, pool) in bounded
           for root, account, pool in usage):
        return found
    return _borrowers(windows, _usage_by_partition(read(oldest)), scope.cut)


def _select(quota, args, windows, usage, borrowers) -> "tuple[list, list, int | None]":
    """The windows and the partitions that the selectors keep (C7), and an
    exit code when ``--account`` failed to resolve (already printed)."""
    root_key, limit_key, account = (
        getattr(args, name, None) for name in ("root_key", "limit_key", "account"))
    chosen = [w for w in windows
              if limit_key in (None, w.identity.logical_limit_key)]
    partitions = {w.partition for w in chosen} | {
        borrowers[w] for w in chosen if w in borrowers}
    if limit_key is None:
        partitions |= set(usage)
    if account is not None and account != _lib_accounts.UNATTRIBUTED and not any(
            account == key for _root, key, _pool in partitions):
        # An exact key goes before a label or an email that equals it, as in
        # `_codex_scoped_selection`.
        account, code = _cctally().resolve_account_filter(
            args, "codex", needs_cache=False)
        if code is not None:
            return [], [], code
    kept = [p for p in partitions
            if root_key in (None, p[0]) and account in (None, p[1])]
    if not kept and (root_key, limit_key, account) != (None, None, None):
        raise quota.QuotaCLIError(
            "no Codex usage or 7-day quota window matches the selectors. "
            "Known windows:\n" + "\n".join(sorted({
                f"  root-key={w.identity.source_root_key}"
                f" limit-key={w.identity.logical_limit_key}" for w in windows})
                or ["  (none)"]))
    return chosen, kept, None


def _usage_by_partition(entries) -> dict:
    pools: dict = {}
    found: dict = {}
    for entry in entries:
        model = entry.model
        if model not in pools:
            pools[model] = codex_model_scoped_quota_pool(model)
        found.setdefault(
            (entry.source_root_key, entry.account_key, pools[model]), []
        ).append(entry)
    return found


def _ordered(sections, newest: dict) -> list:
    """C9: by root; usage without a root or an account last; the account's own
    limit before pools; the newest reading first."""
    def order(item):
        section, _counted = item
        partition = (section.source_root_key, section.account_key, section.pool)
        reading = newest.get(partition)
        return (not section.source_root_key, section.source_root_key,
                section.account_key == _lib_accounts.UNATTRIBUTED,
                section.pool is not None,
                -reading.timestamp() if reading else 0.0,
                section.account_key, section.pool or "")
    return sorted(sections, key=order)


def _labels(quota, sections, root_paths: dict, *, decorated) -> "list[str]":
    """What tells the sections apart: root, account and pool, each only where
    it does. Account names follow R8 (C8)."""
    accounts = {s.account_key for s in sections} - {_lib_accounts.UNATTRIBUTED}
    roots = list(dict.fromkeys(s.source_root_key for s in sections))
    known = [root for root in roots if root]
    render = _cctally()._load_sibling("_lib_render")
    short = dict(zip(known, render._codex_root_short_labels(
        [root_paths.get(root, root) for root in known])))
    labels = []
    for section in sections:
        parts = []
        if len(roots) > 1:
            parts.append(short.get(section.source_root_key, "")
                         if section.source_root_key else "no recorded root")
        if section.account_key == _lib_accounts.UNATTRIBUTED:
            parts.append("no recorded account" if accounts else "")
        elif decorated:
            parts.append(quota._codex_account_display_label(section.account_key))
        parts.append(section.pool or "")
        labels.append(" · ".join(part for part in parts if part) or "weekly limit")
    return labels


def load_codex_weeks_report(
    args, *, as_of: dt.datetime, range_start: dt.datetime,
    range_end: dt.datetime, speed: str, tz_name: "str | None",
    week_start_idx: int,
) -> "CodexWeeksReport | int":
    """`codex weekly` by quota week over one certified snapshot (C1).

    Returns an ``int`` exit code when ``--account`` resolution failed (its
    diagnostic is printed), and raises what ``load_codex_current_window_report``
    raises."""
    c = _cctally()
    quota = c._load_sibling("_cctally_quota")
    cache = c._load_sibling("_cctally_cache")
    agg = c._load_sibling("_lib_aggregators")
    scope = _Scope(
        as_of=as_of, cut=min(as_of, range_end), range_start=range_start,
        range_end=range_end, speed=speed, tz=_resolve_tz(tz_name),
        week_start_idx=week_start_idx)
    with quota.certified_codex_snapshot(
            origin="codex.weekly.weeks",
            lock_timeout=INGEST_WAIT_SECONDS) as snapshot:
        conn = snapshot.conn
        histories = tuple(quota._current_root_population(
            build_history(quota.load_certified_codex_window_heads(conn, at=as_of)),
            sync_stats=snapshot.sync_stats))
        at_cut = None if scope.cut == as_of else build_history(
            quota.load_certified_codex_window_heads(conn, at=scope.cut))
        windows = _recorded_windows(
            quota, histories, at_cut, as_of=as_of, cut=scope.cut)
        opened = _open_windows(quota, histories, as_of)
        try:
            def read(start):
                return cache.iter_codex_entries(
                    conn, start, range_end, current_roots_only=True,
                    speed=speed, with_account=True)

            usage = _usage_by_partition(read(range_start - _BEFORE_RANGE))
            root_paths = dict(conn.execute(
                "SELECT source_root_key, canonical_root_path FROM codex_source_roots"))
            borrowers = _lenders(windows, usage, scope, read)
            chosen, partitions, code = _select(
                quota, args, windows, usage, borrowers)
            if code is not None:
                return code
            by_partition: dict = {partition: [] for partition in partitions}
            lent: dict = {partition: [] for partition in partitions}
            away: dict = {partition: [] for partition in partitions}
            for window in chosen:
                if window in borrowers:
                    lent.get(borrowers[window], []).append(window)
                    away.get(window.partition, []).append(window)
                else:
                    by_partition.get(window.partition, []).append(window)
            timelines = {
                partition: _timeline(
                    members, opened, partition[2],
                    lent=lent[partition], away=away[partition])
                for partition, members in by_partition.items()}
            readings = _Readings(quota, conn, scope.cut)
            readings.load([
                window for timeline in timelines.values()
                for cluster in timeline.clusters + timeline.lent
                for window in cluster if readings.may_hold_reset(window)])
            built = []
            for partition, timeline in timelines.items():
                entries = usage.get(partition, [])
                weeks = _known_weeks(timeline, readings)
                if any(weeks) or entries or timeline.away:
                    section = _section(
                        agg, partition, timeline, weeks, entries, scope)
                    if section is not None:
                        built.append(section)
        except (sqlite3.Error, OSError) as exc:
            raise quota.CodexCurrentWindowReadError(str(exc)) from exc
    newest = {partition: max(w.newest.captured_at for w in members)
              for partition, members in by_partition.items() if members}
    built = _ordered(built, newest)
    try:    # account names are in stats.db, which has its own refusals
        decorated = bool(built) and quota._codex_accounts_decorated()
        labels = _labels(quota, [section for section, _counted in built], root_paths,
                         decorated=decorated)
    except sqlite3.Error as exc:
        raise quota.CodexCurrentWindowReadError(store_refusal_text(exc)) from exc
    sections = tuple(
        dataclasses.replace(section, label=label)
        for (section, _counted), label in zip(built, labels))
    return CodexWeeksReport(
        sections=sections,
        totals=_sum_buckets(agg, "", [section.totals for section in sections]),
        cut=scope.cut,
        entries=tuple(entry for _section, counted in built for entry in counted),
        decorated=decorated)
