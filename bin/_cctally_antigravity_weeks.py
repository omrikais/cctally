"""`antigravity weekly` by quota week (#1267): the limits and who used them.

``read_weekly_limits`` turns what stats.db records of the two weekly limits
into windows, states and owners. ``build_antigravity_weeks`` gives every call
to one week, to the usage outside the weeks or to nobody, through the pure
kernel ``_lib_weekly_periods``. The command and the dashboard both call the
two and only render what they return. Nothing here syncs, drains or writes.

Spec: docs/superpowers/specs/2027-01-01-1267-weekly-resets-design.md §6.
"""
from __future__ import annotations

import bisect
import dataclasses
import datetime as dt
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass

import _lib_antigravity_report as report
import _lib_pricing
import _lib_weekly_periods as weekly

GEMINI, THIRD_PARTY = "gemini-weekly", "3p-weekly"
WEEKLY_BUCKETS = (GEMINI, THIRD_PARTY)

OK, PENDING, NO_HISTORY, UNREADABLE = "ok", "pending", "no_history", "unreadable"
NO_HISTORY_MESSAGE = "No quota history for this limit: these are calendar weeks."
UNREADABLE_MESSAGE = "Antigravity quota could not be read."

#: Why nobody owns calls, or why an identity's figures are missing.
UNIDENTIFIED_MODEL = "unidentified_model"
MULTIPLE_ACCOUNTS = "multiple_accounts_spend_unattributed"
PROFILES_WITHOUT_ACCOUNT = "profiles_without_account"
QUOTA_UNREADABLE = "quota_unreadable"
COUNTED_ELSEWHERE = "counted_in_another_section"

#: Why a week with a percent has no `$/1%`.
THIRD_PARTY_PRICING = "third_party_pricing_unverified"
BELOW_ONE_POINT = "below_one_point"
UNPRICED_CALLS = "unpriced_calls"
_EPS = 1e-9


def pool_of_model(model: "str | None") -> "str | None":
    """The weekly limit that a normalized model counts against, or ``None``
    for a model that none names (G4)."""
    if _lib_pricing.is_antigravity_third_party(model):
        return THIRD_PARTY
    return GEMINI if model and model.startswith("gemini-") else None


# ── what stats.db says ────────────────────────────────────────────────────

@dataclass(frozen=True)
class RecordedLimit:
    """One section: an identity that a weekly window was recorded for, or the
    limit itself, without a profile and an account."""
    key: str
    label: str
    bucket_id: str
    profile_key: "str | None" = None
    account_key: "str | None" = None
    profile_label: "str | None" = None
    account_label: "str | None" = None
    state: str = OK
    message: "str | None" = None
    known: "tuple[weekly.KnownWeek, ...]" = ()
    anchor: "dt.datetime | None" = None   # the earliest start ever recorded


@dataclass(frozen=True)
class WeeklyLimits:
    """All that the stats side gives. ``owner`` holds, by bucket, the key of
    the limit that owns its calls, or ``None`` and why nobody does."""
    cut: dt.datetime
    as_of: dt.datetime
    limits: "tuple[RecordedLimit, ...]"
    owner: "Mapping[str, tuple[str | None, str | None]]"
    pending: bool = False
    unreadable: bool = False
    decorated: bool = False               # R8: account names may appear


@dataclass(frozen=True)
class _Part:
    """One segment of a recorded window."""
    anchor_ms: int
    resets_at: dt.datetime
    segment: str
    percent: "float | None"
    base: float = 0.0


def _digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:16]


def _pool_label(bucket_id: str) -> str:
    import _cctally_antigravity_quota as quota
    pool, minutes = quota.Q.BUCKETS[bucket_id]
    return f"{quota.Q.POOL_LABELS[pool]} {quota.Q.WINDOW_LABELS[minutes]}"


def _pool_limit(bucket_id: str, state: str, message=None, anchor=None) -> RecordedLimit:
    return RecordedLimit(
        key=_digest(bucket_id), label=_pool_label(bucket_id), bucket_id=bucket_id,
        state=state, message=message, anchor=anchor)


def unreadable_limits(*, cut: dt.datetime, as_of: dt.datetime) -> WeeklyLimits:
    """Both limits when the quota index cannot be read: nobody's weeks."""
    return WeeklyLimits(
        cut=cut, as_of=as_of, unreadable=True,
        limits=tuple(_pool_limit(bucket, UNREADABLE, UNREADABLE_MESSAGE)
                     for bucket in WEEKLY_BUCKETS),
        owner={bucket: (None, QUOTA_UNREADABLE) for bucket in WEEKLY_BUCKETS})


def unrecorded_limits(*, cut: dt.datetime, as_of: dt.datetime) -> WeeklyLimits:
    """Both limits where quota was never recorded: calendar weeks."""
    limits = tuple(_pool_limit(bucket, NO_HISTORY, NO_HISTORY_MESSAGE)
                   for bucket in WEEKLY_BUCKETS)
    return WeeklyLimits(cut=cut, as_of=as_of, limits=limits, owner={
        limit.bucket_id: (limit.key, None) for limit in limits})


def _start(component) -> dt.datetime:
    """When the window's time begins: at a move that opened it, or a week
    before its reset."""
    return (component.start if component.opened_by is None
            else component.opened_by.effective_at)


def _known_week(quota, conn, component, cut) -> weekly.KnownWeek:
    """One recorded window as the kernel takes it, divided at its counted
    resets (G3). Without one every reading counts, so the newest is its
    percent and its readings are not read, as in ``identity_blocks``."""
    summary = component.summary

    def part(segment: str, percent, base: float = 0.0) -> _Part:
        return _Part(summary.anchor_ms, component.anchor, segment, percent, base)
    if component.credible and (
            component.resets or component.opened_by or component.ended_by):
        segments = quota.window_view(conn, component, cut).segments
        parts = [part(s.key, None if s.last is None else s.last.used_percent,
                      s.base_percent) for s in segments]
        return weekly.KnownWeek(
            start=segments[0].start, end=segments[-1].end, payload=parts[0],
            cuts=tuple((s.start, one) for s, one in zip(segments[1:], parts[1:])))
    return weekly.KnownWeek(
        start=_start(component), end=component.end,
        payload=part("", summary.last_percent), shown=component.credible)


def _owner(eligible, population, unattributed: str) -> "tuple[str | None, str | None]":
    """Who owns the calls of a pool (G5, cases 2 to 5). ``eligible`` holds
    ``(limit, newest weekly reading)``."""
    if len([a for a in population.accounts if a != unattributed]) > 1:
        return None, MULTIPLE_ACCOUNTS
    named = [one for one in eligible if one[0].account_key != unattributed]
    if not named and len(eligible) > 1:
        return None, PROFILES_WITHOUT_ACCOUNT
    newest = max(at for _limit, at in named or eligible)
    return min((limit for limit, at in named or eligible if at == newest),
               key=lambda limit: limit.profile_key).key, None


def read_weekly_limits(conn, *, cut: dt.datetime, as_of: dt.datetime) -> WeeklyLimits:
    """Both weekly limits as they were known at ``cut``. At ``as_of`` only two
    things are asked: whether a limit has any weekly history, and when its
    earliest window started (G2). The caller drained and looked for resets;
    this reads alone."""
    import _cctally_antigravity_quota as quota
    import _lib_accounts
    pending = quota.AR.resets_pending(conn)
    population = quota.quota_population(conn, cut)
    later = population if cut == as_of else quota.quota_population(conn, as_of)
    registry = quota._load_registry(conn)
    limits: "list[RecordedLimit]" = []
    owner: dict = {}
    for bucket in WEEKLY_BUCKETS:
        eligible, starts = [], []
        for ident in quota.quota_identities(later, bucket=bucket):
            components = quota.antigravity_components(conn, ident.identity, as_of)
            if not components:
                continue
            anchor = min(_start(c) for c in components)
            starts.append(anchor)
            if cut != as_of:
                components = quota.antigravity_components(conn, ident.identity, cut)
            if components:
                eligible.append((RecordedLimit(
                    key=_digest(bucket, ident.profile_key, ident.account_key),
                    label="", bucket_id=bucket, profile_key=ident.profile_key,
                    account_key=ident.account_key,
                    state=PENDING if pending else OK,
                    message=quota.PENDING_LINE if pending else None,
                    known=() if pending else tuple(
                        _known_week(quota, conn, c, cut) for c in components),
                    anchor=anchor),
                    max(c.summary.last_at for c in components)))
        if eligible:
            owner[bucket] = _owner(eligible, population, _lib_accounts.UNATTRIBUTED)
            eligible.sort(key=lambda one: (one[0].profile_key, one[0].account_key))
            eligible.sort(key=lambda one: one[1], reverse=True)
            limits += _labelled([limit for limit, _at in eligible], quota, later,
                                registry, _lib_accounts.UNATTRIBUTED)
            continue
        if pending:
            limit = _pool_limit(bucket, PENDING, quota.PENDING_LINE)
        elif starts:
            limit = _pool_limit(bucket, OK, anchor=min(starts))
        else:
            limit = _pool_limit(bucket, NO_HISTORY, NO_HISTORY_MESSAGE)
        owner[bucket] = (limit.key, None)
        if limit.state == OK and sum(
                a != _lib_accounts.UNATTRIBUTED for a in population.accounts) > 1:
            owner[bucket] = (None, MULTIPLE_ACCOUNTS)
        limits.append(limit)
    return WeeklyLimits(cut=cut, as_of=as_of, limits=tuple(limits), owner=owner,
                        pending=pending, decorated=registry.decorated)


def _labelled(limits, quota, population, registry, unattributed) -> "list[RecordedLimit]":
    """What tells a limit's identities apart: its profile and its account, each
    only where it does (R8)."""
    named = any(limit.account_key != unattributed for limit in limits)
    out = []
    for limit in limits:
        profile = account = None
        if len(population.profiles) > 1:
            profile = "profile " + quota._unique_prefix(
                limit.profile_key, population.profiles)
        if limit.account_key == unattributed:
            account = "no recorded account" if named or registry.decorated else None
        elif registry.decorated:
            account = registry.label(limit.account_key)
        out.append(dataclasses.replace(
            limit, profile_label=profile, account_label=account, label=" · ".join(
                part for part in (_pool_label(limit.bucket_id), profile, account)
                if part)))
    return out


# ── who used them ─────────────────────────────────────────────────────────

class WeekCalls:
    """Measured calls by the limit of their model, in time order, for the
    report kernel's ``(row, measures, price)``. The sum of a run of calls is
    made once: a page asks for the same ones again at every build."""

    def __init__(self, measured):
        found: dict = {}
        for item in measured:
            found.setdefault(pool_of_model(item[1].model), []).append(
                (report._instant(item[0].timestamp_utc), item))
        self._calls = {pool: sorted(calls, key=lambda call: call[0])
                       for pool, calls in found.items()}
        self._instants = {pool: [at for at, _item in calls]
                          for pool, calls in self._calls.items()}
        self._sums: dict = {}

    def instants(self, pool) -> "list[dt.datetime]":
        return self._instants.get(pool, [])

    def sums(self, pool, indexes) -> "list[report.Aggregate]":
        """One sum per run of neighbours in ``indexes``, which ascend."""
        runs: "list[list[int]]" = []
        for index in indexes:
            if runs and index == runs[-1][1]:
                runs[-1][1] += 1
            else:
                runs.append([index, index + 1])
        return [self._sum(pool, first, last) for first, last in runs]

    def _sum(self, pool, first: int, last: int) -> "report.Aggregate":
        key = (pool, first, last)
        if key not in self._sums:
            found = self._sums[key] = report.Aggregate(key="")
            for _at, item in self._calls[pool][first:last]:
                found.add(*item)
        return self._sums[key]

    def rows(self, pool, indexes) -> list:
        calls = self._calls.get(pool, ())
        return [calls[index][1][0] for index in indexes]


@dataclass(frozen=True)
class AntigravityWeek:
    key: str
    start: dt.datetime
    end: dt.datetime                     # exclusive: the time the row owns
    resets_at: "dt.datetime | None"      # the recorded reset
    source: str                          # "reset" | "extrapolated" | "calendar"
    used_percent: "float | None"
    rate: "float | None"
    rate_withheld: "str | None"
    figures_withheld: "str | None"
    figures: "report.Aggregate | None"
    is_current: bool


@dataclass(frozen=True)
class AntigravityLimit:
    key: str
    label: str
    bucket_id: str
    profile_key: "str | None"
    account_key: "str | None"
    profile_label: "str | None"
    account_label: "str | None"
    state: str
    message: "str | None"
    weeks: "tuple[AntigravityWeek, ...]"     # ascending
    outside: "report.Aggregate | None"       # calls in no week
    withheld: tuple                          # ((start, reset, reason, percent), ...)
    figures_withheld: "str | None"
    counted_from: dt.datetime
    totals: "report.Aggregate | None"
    outside_from: "dt.datetime | None" = None
    counted: "tuple[int, ...]" = ()          # indexes of its calls in WeekCalls


@dataclass(frozen=True)
class AntigravityWeeks:
    limits: "tuple[AntigravityLimit, ...]"
    unassigned: tuple                        # ((bucket id | None, reason, Aggregate), ...)
    totals: "report.Aggregate"
    cut: dt.datetime
    counted_from: dt.datetime
    counted: tuple = ()                      # ((bucket id | None, indexes), ...)

    @property
    def empty(self) -> bool:
        """No call, no quota evidence and no state to explain (J7)."""
        return not self.totals.calls and all(
            limit.state == NO_HISTORY for limit in self.limits)


def _rate(bucket: str, part: "_Part | None", figures) -> "tuple[float | None, str | None]":
    """``($/1%, why there is none)``. The reason is ``None`` too when nothing
    could be divided (G8)."""
    if part is None or part.percent is None or figures is None:
        return None, None
    if bucket == THIRD_PARTY:
        return None, THIRD_PARTY_PRICING
    points = part.percent - part.base
    if points < 1 - _EPS:
        return None, BELOW_ONE_POINT
    if figures.unpriced_calls:
        return None, UNPRICED_CALLS
    return (None if figures.cost_usd is None else figures.cost_usd / points), None


def _periods(limit: RecordedLimit, instants, *, start, cut, tz, week_start_idx):
    oldest = instants[0] if instants else None
    if limit.state == OK:
        return weekly.reset_periods(
            limit.known, range_start=start, range_end=cut, oldest_usage=oldest,
            anchor=limit.anchor)
    if limit.state == NO_HISTORY and instants:
        return weekly.calendar_periods(
            range_start=max(start, oldest), range_end=cut, tz=tz,
            week_start_idx=week_start_idx)
    return weekly.PeriodSet((), ())


def _week(limit: RecordedLimit, period, figures, withheld, as_of) -> AntigravityWeek:
    part = period.payload
    rate, reason = _rate(limit.bucket_id, part, figures)
    return AntigravityWeek(
        key=(_digest(limit.key, part.anchor_ms, part.segment) if part
             else _digest(limit.key, period.source, period.start.isoformat())),
        start=period.start, end=period.end,
        resets_at=part.resets_at if part else None, source=period.source,
        used_percent=part.percent if part else None, rate=rate, rate_withheld=reason,
        figures_withheld=withheld, figures=figures,
        is_current=period.start <= as_of < period.end)


def _limit(limit: RecordedLimit, calls: WeekCalls, scope: WeeklyLimits, *, start, tz,
           week_start_idx, since, newest) -> AntigravityLimit:
    """One section. ``since`` keeps the weeks that start at or after it and
    ``newest`` that many of them; the calls of a week left out are not
    counted, and the section then begins at its oldest kept week (D2, D3)."""
    bucket = limit.bucket_id
    owner, reason = scope.owner[bucket]
    withheld = None if owner == limit.key else reason or COUNTED_ELSEWHERE
    instants = calls.instants(bucket) if withheld is None else []
    instants = instants[:bisect.bisect_right(instants, scope.cut)]
    found = _periods(limit, instants, start=start, cut=scope.cut, tz=tz,
                     week_start_idx=week_start_idx)
    owned, outside = weekly.split_usage(
        found.periods, range(len(instants)), at=instants.__getitem__)
    rows = weekly.row_indexes(
        found.periods, used=[bool(indexes) for indexes in owned],
        percents=[p.payload.percent if p.payload else None for p in found.periods],
        instant=scope.as_of)
    if since is not None:
        rows = [i for i in rows if found.periods[i].start >= since][-(newest or 0):]
        counted_from = found.periods[rows[0]].start if rows else since
    else:
        counted_from = min([start, *(p.start for p in found.periods[:1])])
    outside = [i for i in outside if instants[i] >= counted_from]

    def figures(indexes):
        return None if withheld else report.merged("", calls.sums(bucket, indexes))
    weeks = tuple(_week(limit, found.periods[i], figures(owned[i]), withheld, scope.as_of)
                  for i in rows)
    beyond = figures(outside) if outside else None
    return AntigravityLimit(
        **{name: getattr(limit, name) for name in (
            "key", "label", "bucket_id", "profile_key", "account_key", "profile_label",
            "account_label", "state")},
        # Without usage there are no calendar weeks to explain.
        message=limit.message if weeks or limit.state != NO_HISTORY else None,
        weeks=weeks, outside=beyond,
        withheld=tuple((w.start, w.payload.resets_at, why, w.payload.percent)
                       for w, why in found.withheld),
        figures_withheld=withheld, counted_from=counted_from,
        totals=None if withheld else report.merged("", [
            *(week.figures for week in weeks), *([beyond] if beyond else [])]),
        outside_from=instants[outside[0]] if outside else None,
        counted=tuple(sorted([*outside, *(i for row in rows for i in owned[row])])))


def selected_limits(limits: WeeklyLimits, select=None) -> "list[RecordedLimit]":
    """The sections that ``(bucket, profile prefix, account)`` keeps."""
    bucket, profile, account = select or (None, None, None)
    return [limit for limit in limits.limits
            if bucket in (None, limit.bucket_id)
            and (profile is None or (limit.profile_key or "").startswith(profile))
            and account in (None, limit.account_key)]


def build_antigravity_weeks(limits: WeeklyLimits, calls: WeekCalls, *,
                            range_start: dt.datetime, tz, week_start_idx: int,
                            select=None, since: "dt.datetime | None" = None,
                            newest: "int | None" = None) -> AntigravityWeeks:
    """Every call up to the cut in one place: a week, the usage outside the
    weeks of its limit, or ``unassigned``.

    ``calls`` must reach back at least eight days before ``range_start``, so
    that the first week is whole. ``select`` is ``(bucket, profile prefix,
    account)``: it keeps sections and never changes an owner (W7). ``since``
    and ``newest`` are the page's bounds."""
    chosen = selected_limits(limits, select)
    sections = tuple(_limit(
        limit, calls, limits, start=range_start, tz=tz, week_start_idx=week_start_idx,
        since=since, newest=newest) for limit in chosen)
    unassigned, counted = [], []
    pools = [b for b in WEEKLY_BUCKETS if b in {limit.bucket_id for limit in chosen}]
    for pool in pools + ([] if select and any(select) else [None]):
        owner, reason = limits.owner[pool] if pool else (None, UNIDENTIFIED_MODEL)
        instants = calls.instants(pool)
        indexes = range(bisect.bisect_left(instants, range_start),
                        bisect.bisect_right(instants, limits.cut))
        if owner is None and indexes:
            (amount,) = calls.sums(pool, indexes)
            unassigned.append((pool, reason, amount))
            counted.append((pool, tuple(indexes)))
    counted += [(s.bucket_id, s.counted) for s in sections if s.counted]
    return AntigravityWeeks(
        limits=sections, unassigned=tuple(unassigned),
        totals=report.merged("Total", [
            *(s.totals for s in sections if s.totals is not None),
            *(amount for _pool, _reason, amount in unassigned)]),
        cut=limits.cut, counted=tuple(counted),
        counted_from=min([range_start, *(s.counted_from for s in sections)]))
