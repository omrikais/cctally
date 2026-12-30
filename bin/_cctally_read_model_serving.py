"""Frozen source-result serving while a provider rebuilds (#862 §5.6, T11).

While a provider is ``rebuilding`` (a Claude wipe and refill, a Codex bulk
clear and refill, a fenced verdict deletion) its base rows are being
refilled, so neither a cold read nor the prior generation can answer. The
dashboard then serves that provider's **last coherent source result** — the
server-side ``SourceDashboardState`` the envelope is built from, with its
server-only composition carriers, and for Claude the top-level panel inputs
of the ``DataSnapshot`` — with its original stamps, freshness and
observation time. ``sources.all`` is recomposed from the frozen and the live
provider, and request-gated titles are re-read and applied through the
request privacy gate as today.

Lifecycle, per provider:

* A build where the provider was ``ready`` from its owner phase to its end,
  with no store leg failed, records its result as the **live** publication
  (``_LIVE``, in memory).
* The first owner phase that observes the provider ``rebuilding`` under a
  real rebuild origin (``REBUILD_ORIGINS``) freezes the live publication
  for that rebuild token and persists it once, title-free, under its
  ``CompatKey`` (``read_model_frozen_publication``). A process with no live
  publication (a restart) loads the persisted freeze for its own compat
  key. With neither, the provider is published **unavailable** with the
  existing ``source_ingest_contended`` reason, never partial values.
* A rebuild that starts while a build reads (its owner phase saw the
  provider ready) is caught by the end-of-build readiness bracket, which
  substitutes the freeze, or unavailable, before anything is published.
* Once the provider is ready again (or disarmed) the freeze is dropped, in
  memory and on disk.

An ``owner`` origin (armed without completion evidence) is not a refill:
its base rows are complete, so it keeps today's cold path.

A provider whose dashboard refresh walk failed (#1196 §6.2) is held the
same way, in memory only: ``note_walk_failed`` records a ``failed`` freeze
of the pre-tick frame (degraded with ``source_ingest_failed``, or
unavailable with no genuine prior), ``with_failed`` makes it win over every
other decision of every build, ``retain_failed`` re-applies it to every
frame the dashboard reference holds, and ``note_walk_validated`` releases it
once a validated walk's publication is accepted.

The persisted payload is a typed JSON tree (``encode``/``decode``) whose
classes are exactly the ones a published source result and the Claude panel
inputs are built from (``FROZEN_CLASSES``); a value of any other class
refuses the persist (the in-memory freeze still serves), and a payload that
names one is refused before anything is constructed.
"""

from __future__ import annotations

import base64
import contextvars
import dataclasses
import datetime as dt
import enum
import json
import sys
import threading
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Callable, NamedTuple

import _cctally_db as db
import _cctally_read_model_owner as owner
from _lib_dashboard_sources import (
    CURRENT_WEEK_DEPENDENT_READS,
    SourceDashboardWarning,
    compose_all_sources,
    degrade_source_state,
    unavailable_source_state,
)

PROVIDERS = ("claude", "codex")
REBUILD_ORIGINS = db.REBUILD_ORIGINS

#: The ``DataSnapshot`` fields Claude's cache rows feed (the top-level
#: panels), with the value each takes while Claude is unavailable. The
#: stats-derived fields (milestones, alerts, rate changes, the week index)
#: stay live.
CLAUDE_FIELDS: "Mapping[str, Callable[[], object]]" = MappingProxyType({
    "current_week": lambda: None,
    "forecast": lambda: None,
    "trend": list,
    "sessions": list,
    "weekly_history": list,
    "weekly_periods": list,
    "monthly_periods": list,
    "blocks_panel": list,
    "daily_panel": list,
    "daily_total_cost_usd": float,
    "daily_total_tokens": int,
    "monthly_total_cost_usd": float,
    "monthly_total_tokens": int,
    "weekly_total_cost_usd": float,
    "weekly_total_tokens": int,
    "blocks_total_cost_usd": float,
    "blocks_total_tokens": int,
    "trend_avg_dollars_per_pct": lambda: None,
    "trend_history_median_dpp": lambda: None,
    "forecast_view": lambda: None,
    "projects_envelope": lambda: None,
    "cache_report": lambda: None,
    "claude_account_weeks": tuple,
})

#: #1179: panel read ID to the ``CLAUDE_FIELDS`` name holding its rows. A
#: frozen panel's failure travels with its freeze; every other ID is the
#: live build's.
PANEL_READ_FIELDS: "Mapping[str, str]" = MappingProxyType({
    "blocks": "blocks_panel",
    "cache-report": "cache_report",
    "current-week": "current_week",
    "daily": "daily_panel",
    "forecast": "forecast",
    "monthly": "monthly_periods",
    "projects": "projects_envelope",
    "sessions": "sessions",
    "trend": "trend",
    "trend-history": "weekly_history",
    "weekly": "weekly_periods",
})

#: The existing source-availability reason a provider without a freeze is
#: published under while it rebuilds (§5.6: no new user-visible string).
UNAVAILABLE_WARNING = SourceDashboardWarning(
    "source_ingest_contended", "Source ingest is in progress.", "ingest")

#: The existing reason a provider whose refresh walk failed is published
#: under, holding its prior generation (#1196 §6.2: no new string).
FAILED_WARNING = SourceDashboardWarning(
    "source_ingest_failed", "Source ingest failed.", "ingest")

PAYLOAD_SCHEMA = 1

#: Every class a persisted freeze may name (#862 F13): the dataclasses of a
#: ``SourceDashboardState`` and of the Claude panel inputs, closed over their
#: field annotations. ``decode`` constructs nothing else, so a ``cache.db``
#: row can never make the serving process instantiate another class.
FROZEN_CLASSES = frozenset({
    "_cctally_cache:_CodexPruneScope",
    "_cctally_dashboard_cache_report:CacheReportBreakdownRow",
    "_cctally_dashboard_cache_report:CacheReportDailyRow",
    "_cctally_dashboard_cache_report:CacheReportSnapshot",
    "_cctally_dashboard_cache_report:CacheReportTodaySpotlight",
    "_cctally_forecast:ClaudeCycleScope",
    "_cctally_oauth_samples:WeeklyReadingScope",
    "_cctally_tui:TuiClaudeAccountWeek",
    "_cctally_tui:TuiCurrentWeek",
    "_cctally_tui:TuiPercentMilestone",
    "_lib_dashboard_sources:CapabilityRecord",
    "_lib_dashboard_sources:SourceDashboardState",
    "_lib_dashboard_sources:SourceDashboardWarning",
    "_lib_forecast:BudgetRow",
    "_lib_forecast:ForecastInputs",
    "_lib_forecast:ForecastOutput",
    "_lib_view_models:BlocksPanelRow",
    "_lib_view_models:DailyPanelRow",
    "_lib_view_models:ForecastView",
    "_lib_view_models:MonthlyPeriodRow",
    "_lib_view_models:TuiSessionRow",
    "_lib_view_models:TuiTrendRow",
    "_lib_view_models:WeeklyPeriodRow",
})


@dataclasses.dataclass(frozen=True)
class Freeze:
    """One provider's served publication in place of what a build would
    read. ``kind`` ``rebuild``: frozen for one rebuild token (``token``);
    ``kept``: the last coherent publication kept because the build had no
    coherent cut for the provider (``token`` ``kept``); ``failed``: the
    generation a failed refresh walk retains (``token`` ``failed``, never
    persisted, #1196). ``state`` and
    ``panels`` both None: nothing coherent to serve, so the provider is
    unavailable. ``panels``: Claude's top-level panel values (None for
    Codex). ``legs``: the provider's legs of the top-level ``data_version``
    the publication was built at (``published_signature``), None when
    unknown."""

    provider: str
    token: str
    state: Any = None
    panels: "Mapping[str, object] | None" = None
    observed_at: str = ""
    persisted: bool = False
    legs: "tuple[int, int, int] | None" = None
    kind: str = "rebuild"

    @property
    def unavailable(self) -> bool:
        return self.state is None and self.panels is None


class Live(NamedTuple):
    """A provider's last coherent publication in this process."""

    state: Any
    panels: "Mapping[str, object] | None"
    observed_at: str
    legs: "tuple[int, int, int] | None" = None


_LIVE: "dict[str, Live]" = {}
_FROZEN: "dict[str, Freeze]" = {}


class Failed(NamedTuple):
    """A provider whose refresh walk failed (#1196 §6.2): the generation it
    is held at (a ``failed`` freeze of the pre-tick frame), the sync error
    that failure recorded and the frame's ``last_sync_at`` before it."""

    freeze: Freeze
    sync_error: str
    prior_sync_at: Any


#: The failed providers, in registration order. Shared by both refresh
#: closures (the periodic owner and ``POST /api/sync``) and read by every
#: publication, so it is guarded by its own lock. In memory only: a restart
#: walks again at startup (§8).
_FAILED: "dict[str, Failed]" = {}
_FAILED_LOCK = threading.Lock()

#: The providers a refresh's final build reads fresh although their entry
#: still stands (§6.1 two-phase release): the build and the guard skip
#: them, and the entries drop only once that build is published normally.
RELEASE_EXEMPT: "contextvars.ContextVar[frozenset[str]]" = (
    contextvars.ContextVar("read_model_serving_release_exempt",
                           default=frozenset()))

#: True while an A2 progress build runs (§6.7): ``finish`` then records no
#: live publication and no installed generation, so a progress frame never
#: becomes a keep, rebuild or straddle source.
PROVISIONAL: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "read_model_serving_provisional", default=False)


def reset_process_state() -> None:
    """Forget every live, frozen and failed publication (a new process;
    tests)."""
    _LIVE.clear()
    _FROZEN.clear()
    forget_failed()


def forget_failed() -> None:
    """Drop every failed-walk entry (#1196). The record is process-wide, so
    the test suite clears it at each test boundary: a test whose refresh
    walk fails must not hold that provider degraded in the next test on its
    worker."""
    with _FAILED_LOCK:
        _FAILED.clear()


def _is_placeholder(state) -> bool:
    """A bootstrap placeholder state (the hydrating seed's): nothing
    coherent to retain or to replace."""
    return (str(getattr(state, "data_version", "")).startswith("hydrating:")
            and getattr(state, "data", None) is None)


def _frame_panels(frame) -> "dict[str, object]":
    """The frame's Claude panels, with the failed reads among them (#1179)
    and the anchors of its Blocks rows (#1168) under the two keys that are
    not ``CLAUDE_FIELDS`` names."""
    return {name: getattr(frame, name) for name in CLAUDE_FIELDS} | {
        "blocks_panel_anchors": getattr(frame, "blocks_panel_anchors", None),
        "panel_read_failures": tuple(
            getattr(frame, "panel_read_failures", ()))}


def _served_read_failures(snap, panels) -> "tuple[str, ...]":
    """``snap``'s failed reads once ``panels`` replace its frozen ones: the
    freeze's for those (none from an older binary's payload), the build's own
    for the rest, and a frozen failed week's dependents."""
    live = tuple(getattr(snap, "panel_read_failures", ()))
    ids = {i for i in live if i not in PANEL_READ_FIELDS}
    ids.update(i for i in panels.get("panel_read_failures") or ()
               if i in PANEL_READ_FIELDS)
    if "current-week" in ids:
        ids.update(CURRENT_WEEK_DEPENDENT_READS)
    served = tuple(sorted(ids))
    return live if served == live else served


def _failed_freeze(provider: str, frame, *, coherent: bool) -> Freeze:
    """``provider``'s failed freeze from the pre-tick ``frame``: its state
    degraded with ``FAILED_WARNING`` (and for Claude the frame's top-level
    panels), or unavailable (Claude's panels at their defaults) when the
    frame holds no genuine generation of it."""
    bundle = getattr(frame, "source_bundle", None)
    sources = (bundle.sources if bundle is not None
               and isinstance(getattr(bundle, "sources", None), Mapping)
               else None)
    prior = sources.get(provider) if sources is not None else None
    if not coherent or prior is None or _is_placeholder(prior):
        state = unavailable_source_state(provider, FAILED_WARNING)
        panels = ({name: make() for name, make in CLAUDE_FIELDS.items()}
                  | {"blocks_panel_anchors": None,
                     "panel_read_failures": tuple(PANEL_READ_FIELDS)}
                  if provider == "claude" else None)
    else:
        state = degrade_source_state(prior, FAILED_WARNING)
        panels = _frame_panels(frame) if provider == "claude" else None
    observed = getattr(frame, "generated_at", None)
    return Freeze(provider, "failed", state,
                  None if panels is None else MappingProxyType(panels),
                  _iso(observed) if observed is not None else "",
                  persisted=True, legs=None, kind="failed")


def note_walk_failed(provider: str, frame, *, sync_error: str,
                     prior_sync_at, coherent: bool) -> None:
    """Hold ``provider`` at its generation in the pre-tick ``frame``
    (§6.2) until a validated walk's publication releases it. ``coherent``
    is the caller's ``_tui_dashboard_frame_is_coherent(frame)``. A provider
    already held keeps its entry unchanged, so a repeated failure keeps
    the original generation."""
    if provider not in PROVIDERS:
        raise ValueError(f"unknown provider {provider!r}")
    with _FAILED_LOCK:
        if provider in _FAILED:
            return
    entry = Failed(_failed_freeze(provider, frame, coherent=coherent),
                   sync_error, prior_sync_at)
    with _FAILED_LOCK:
        _FAILED.setdefault(provider, entry)


def note_walk_validated(provider: str) -> None:
    """Release ``provider``'s failed entry (§6.1: after a normally built
    frame of a validated walk, before it is published)."""
    with _FAILED_LOCK:
        _FAILED.pop(provider, None)


def failed_providers() -> "frozenset[str]":
    """The providers held at a failed walk's prior generation now."""
    with _FAILED_LOCK:
        return frozenset(_FAILED)


def _failed_entries(exempt) -> "dict[str, Failed]":
    """The standing entries less ``exempt`` (``RELEASE_EXEMPT`` when
    None), in registration order."""
    skip = RELEASE_EXEMPT.get() if exempt is None else exempt
    with _FAILED_LOCK:
        return {p: e for p, e in _FAILED.items() if p not in skip}


def with_failed(decisions: "Decisions", *,
                exempt: "frozenset[str] | None" = None) -> "Decisions":
    """``decisions`` with each standing, non-exempt failed entry served in
    place of whatever else was decided for its provider, a rebuild or kept
    freeze included (§6.2: a failed entry always wins, so the build, the
    memo and the reference guard agree). It is a freeze like any other:
    ``identity()`` names it, ``frozen_states()`` serves its state (the
    source bundle neither reads nor clocks it) and ``finish`` never records
    it live. The input itself when no entry applies."""
    entries = _failed_entries(exempt)
    if not entries:
        return decisions
    return Decisions(decisions.readiness, {
        **decisions.frozen,
        **{provider: entry.freeze for provider, entry in entries.items()}})


def _is_retained(state, held) -> bool:
    """``state`` already is the failed generation ``held`` (a build served
    it, its titles re-read)."""
    return (getattr(state, "data_version", None) == held.data_version
            and any(getattr(w, "code", None) == FAILED_WARNING.code
                    for w in getattr(state, "warnings", ()) or ()))


def retain_failed(snap, *, exempt: "frozenset[str] | None" = None):
    """``snap`` with each standing, non-exempt failed provider held at its
    retained generation (§6.2): the guard every frame the dashboard holds
    or publishes passes. Pure: it re-reads nothing (no titles, no clock).

    A provider state that already is the retained generation is left alone,
    so a build's refreshed titles survive; a bootstrap placeholder is left
    alone, so a hydrating seed stays recognizably hydrating. Otherwise the
    entry's state is swapped in and ``sources["all"]`` recomposed. Claude's
    top-level panels are swapped unless its state is already retained (a
    frame with no source bundle gets them too). The frame carries the
    earliest entry's ``last_sync_at`` and, when it records no error of its
    own, the entries' sync errors. The input itself when no entry
    applies."""
    entries = _failed_entries(exempt)
    if not entries or snap is None:
        return snap
    bundle = getattr(snap, "source_bundle", None)
    sources = (dict(bundle.sources) if bundle is not None
               and isinstance(getattr(bundle, "sources", None), Mapping)
               else None)
    changes: "dict[str, object]" = {}
    swapped = False
    for provider, entry in entries.items():
        held = entry.freeze
        state = sources.get(provider) if sources is not None else None
        retained = state is not None and _is_retained(state, held.state)
        if provider == "claude" and not retained and held.panels is not None:
            changes.update(held.panels)
            changes["panel_read_failures"] = _served_read_failures(
                snap, held.panels)
        if sources is None or retained or (
                state is not None and _is_placeholder(state)):
            continue
        sources[provider] = held.state
        swapped = True
    if swapped:
        sources["all"] = compose_all_sources(
            sources["claude"], sources["codex"], sources["antigravity"])
        changes["source_bundle"] = dataclasses.replace(bundle, sources=sources)
    if not getattr(snap, "last_sync_error", None):
        changes["last_sync_error"] = "; ".join(
            dict.fromkeys(e.sync_error for e in entries.values()
                          if e.sync_error)) or None
    changes["last_sync_at"] = next(iter(entries.values())).prior_sync_at
    changes = {name: value for name, value in changes.items()
               if getattr(snap, name, None) is not value}
    if not changes:
        return snap
    return dataclasses.replace(snap, **changes)


def _readiness(conn) -> "dict[str, tuple | None]":
    return {p: db.accounting_provider_readiness(conn, p) for p in PROVIDERS}


def _rebuild_token(readiness) -> "str | None":
    """The token of a real refill, or None."""
    if readiness is None or readiness[0] != "rebuilding":
        return None
    if readiness[2] not in REBUILD_ORIGINS or readiness[1] is None:
        return None
    return readiness[1]


def rebuilding_providers(conn) -> "frozenset[str]":
    """The providers whose base rows are being refilled now (§5.6): what a
    request route that reads a provider's accounting must not read."""
    return frozenset(p for p, r in _readiness(conn).items()
                     if _rebuild_token(r) is not None)


class SourceRebuilding(Exception):
    """A request would read the accounting of a provider whose base rows are
    being refilled (§5.6), or of one a failed refresh walk holds at its
    prior generation (#1196 §6.8): the route answers ``rebuilding_body`` of
    ``warning`` with a retryable 503 instead of reading the store."""

    def __init__(self, providers, warning=UNAVAILABLE_WARNING) -> None:
        self.providers = frozenset(providers)
        self.warning = warning
        super().__init__("source rebuilding: " + ",".join(
            sorted(self.providers)))


def refuse_rebuilding(providers) -> None:
    """Raise ``SourceRebuilding`` when any of ``providers`` (``all`` means
    both) is being refilled now; one short query session. A readiness that
    cannot be read refuses nothing: the route's own reads then answer the
    store they cannot read, as before.

    #1196 §6.8: a provider a failed refresh walk holds (a standing,
    non-exempt entry) is refused first, with ``FAILED_WARNING`` and no
    store read: the store holds what the failed walk left, not the
    generation the dashboard serves."""
    wanted = set()
    for provider in providers:
        wanted.update(PROVIDERS if provider == "all" else (provider,))
    wanted &= set(PROVIDERS)
    if not wanted:
        return
    failed = (failed_providers() - RELEASE_EXEMPT.get()) & wanted
    if failed:
        raise SourceRebuilding(failed, warning=FAILED_WARNING)
    import _cctally_store_access
    try:
        with _cctally_store_access.QueryService.session("cache") as session:
            found = rebuilding_providers(session.conn) & wanted
    except Exception:
        return
    if found:
        raise SourceRebuilding(found)


def rebuilding_body(warning=UNAVAILABLE_WARNING) -> "dict[str, str]":
    """The answer body: the existing source-availability reason, or the
    refusal's own (``SourceRebuilding.warning``)."""
    return {"code": warning.code, "error": warning.message}


#: The ``SnapshotSignature`` fields of each provider's ``data_version`` legs
#: (§5.10: ``E`` and ``M`` for Claude, ``X`` and ``P`` for Codex), and the
#: index of its source-deletion count in the build's retractions.
_LEG_FIELDS = {
    "claude": (("max_entry_id", "entry_mutation_seq"), 0),
    "codex": (("max_codex_id", "codex_physical_mutation_seq"), 1),
}


def provider_legs(sig, retractions, provider: str
                  ) -> "tuple[int, int, int] | None":
    """``provider``'s legs of a build's ``data_version`` inputs."""
    if sig is None:
        return None
    fields, index = _LEG_FIELDS[provider]
    counts = _counts(sig, retractions)
    return (int(getattr(sig, fields[0])), int(getattr(sig, fields[1])),
            int(counts[index]))


def _counts(sig, retractions) -> "tuple[int, int]":
    """The build's per-provider source-deletion counts: ``retractions``, or
    the signature's own legs (``_snapshot_data_version``'s fallback)."""
    found = (retractions if retractions is not None
             else (getattr(sig, "retraction_seq", None) or (0, 0)))
    return tuple(int(x) for x in found)


def published_signature(frozen: "Mapping[str, Freeze]", sig, retractions):
    """``(sig, retractions)`` with each served provider's legs replaced by
    the legs its publication was built at (§5.10 for a frozen provider: its
    legs are the frozen ones), so the stamp the browser compares to refetch
    an open detail view does not move with a refill it is not shown."""
    if sig is None or not any(found.legs is not None
                              for found in frozen.values()):
        return sig, retractions
    counts = list(_counts(sig, retractions))
    for provider, found in frozen.items():
        if found.legs is None or provider not in _LEG_FIELDS:
            continue
        fields, index = _LEG_FIELDS[provider]
        sig = sig._replace(**{fields[0]: found.legs[0],
                              fields[1]: found.legs[1]})
        counts[index] = found.legs[2]
    return sig, tuple(counts)


class Decisions:
    """One build's serving decisions: the owner phase's readiness per
    provider and the publications the build serves in place of reading."""

    def __init__(self, readiness: "Mapping[str, tuple | None]",
                 frozen: "Mapping[str, Freeze]") -> None:
        self.readiness = dict(readiness)
        self.frozen = dict(frozen)

    def identity(self) -> tuple:
        """What the idle gate must see move: each served publication's
        provider, kind, token and availability (empty while nothing is
        served in place)."""
        return tuple(sorted((p, f.kind, f.token, f.unavailable)
                            for p, f in self.frozen.items()))

    def frozen_states(self) -> "dict[str, Any]":
        """The source-bundle override: each served provider's state, or an
        unavailable state."""
        return {p: (f.state if f.state is not None
                    else unavailable_source_state(p, UNAVAILABLE_WARNING))
                for p, f in self.frozen.items()}

    def published(self, sig, retractions):
        return published_signature(self.frozen, sig, retractions)


NO_DECISIONS = Decisions({}, {})


def owner_phase(*, now: "dt.datetime | None" = None) -> Decisions:
    """The build's rebuild-serving decisions, at the owner's authority
    before its cut handle opens (one owner connection, closed before the
    build narrows). Persists a newly observed freeze once and drops ended
    or incompatible ones. Which providers are kept at their last coherent
    publication is decided once the handle has read the cut
    (``keep_uncovered``), with no store work.

    Never raises. A failure of the owner phase's own store work keeps what
    this process can decide without it (#862 F7): a rebuilding provider is
    served its in-memory freeze or is unavailable, never read. Never
    inside a build's open cut handle (``HeldSnapshotViolation``)."""
    import _cctally_read_model_query
    import _cctally_store_access
    _cctally_read_model_query.forbid_owner_step("read-model serving phase")
    if _cctally_store_access.reads_through_query():
        return NO_DECISIONS
    conn = None
    readiness: "dict[str, tuple | None]" = {}
    frozen: "dict[str, Freeze]" = {}
    try:
        import _cctally_cache
        conn = _cctally_cache.open_cache_db()
        readiness = _readiness(conn)
    except Exception as exc:
        owner._diagnostic("read-model-freeze", "error", exc=exc)
        _close(conn)
        # Readiness unknown: what this process already serves frozen stays
        # frozen; the end-of-build bracket decides the rest.
        return Decisions({}, dict(_FROZEN))
    try:
        for provider in PROVIDERS:
            token = _rebuild_token(readiness[provider])
            if token is not None:
                frozen[provider] = _decide(conn, provider, token, now=now)
                continue
            try:
                if _FROZEN.pop(provider, None) is not None \
                        or readiness[provider] is not None:
                    owner.drop_frozen(conn, provider)
            except Exception as exc:
                owner._diagnostic("read-model-freeze", "drop",
                                  provider=provider, exc=exc)
    finally:
        _close(conn)
    return Decisions(readiness, frozen)


def _close(conn) -> None:
    if conn is None:
        return
    try:
        owner._rollback(conn)
        conn.close()
    except Exception:
        pass


def keep_uncovered(decisions: Decisions, handle, *, projecting: bool,
                   keep: "frozenset[str]" = frozenset()) -> Decisions:
    """``decisions`` plus a kept publication (§5.5 step 3, R15) for each
    provider the build's cut handle does not cover although it has a
    compatible ready generation in the handle's snapshot (``servable``),
    when this process projects and has published it: the build keeps that
    provider's last coherent publication instead of running its cold
    builder, and the next tick projects first. A provider with no
    compatible generation (first install, a new pricing digest or kernel,
    a forced cutoff), or one this process never published, is built cold.

    ``keep`` (§1 Amendment F1, F1.3): the providers the cut handle of the
    build's previous attempt covered when that attempt could not install
    (``CutHandleExpired``: its pin ceiling, a lost lease, a moved uncovered
    read), decided per provider whatever the handle holds. A provider with
    a live publication keeps it under its original stamps, freshness and
    observation time. A provider with none is built cold once: one
    rebuilding (a genuine refill) is already in ``decisions.frozen``, served
    its live or persisted freeze or published unavailable, so the rest are
    readable and not refilled, and the cold build publishes their actual
    values. No store work."""
    cut = getattr(handle, "cut", None)
    servable = getattr(handle, "servable", frozenset())
    added = {}
    for provider in PROVIDERS:
        if provider in decisions.frozen:
            continue
        if provider in keep:
            if provider in _LIVE:
                added[provider] = kept_freeze(provider)
            continue
        if not projecting or provider not in _LIVE \
                or provider not in servable:
            continue
        if cut is not None and cut.covers(provider):
            continue
        added[provider] = kept_freeze(provider)
    if not added:
        return decisions
    return Decisions(decisions.readiness, {**decisions.frozen, **added})


def kept_freeze(provider: str) -> Freeze:
    """``provider``'s last coherent publication as a kept freeze, or an
    unavailable one when this process has none."""
    live = _LIVE.get(provider)
    if live is None:
        return Freeze(provider, "kept", persisted=True, kind="kept")
    return Freeze(provider, "kept", live.state, live.panels, live.observed_at,
                  persisted=True, legs=live.legs, kind="kept")


def _decide(conn, provider: str, token: str, *, now) -> Freeze:
    found = _FROZEN.get(provider)
    if found is None or found.token != token:
        live = _LIVE.get(provider)
        found = (Freeze(provider, token, live.state, live.panels,
                        live.observed_at, legs=live.legs)
                 if live is not None else Freeze(provider, token))
        _FROZEN[provider] = found
    if found.persisted:
        return found
    try:
        compat = owner.current_compat(conn, provider)
        if compat is None:
            return found
        if found.state is not None:
            found = _persist(conn, provider, compat, found, now=now)
        else:
            loaded = _load(conn, provider, compat, token)
            found = loaded if loaded is not None else dataclasses.replace(
                found, persisted=True)
    except Exception as exc:
        # The refilling writer holds the store (a locked persist or load):
        # serve what is in memory; the next owner phase tries again.
        owner._diagnostic("read-model-freeze", "store", provider=provider,
                          exc=exc)
        return found
    _FROZEN[provider] = found
    return found


def _persist(conn, provider, compat, found: Freeze, *, now) -> Freeze:
    try:
        payload = encode_payload(provider, found.state, found.panels,
                                 legs=found.legs)
    except (TypeError, ValueError) as exc:
        owner._diagnostic("read-model-freeze", "unencodable",
                          provider=provider, exc=exc)
        return dataclasses.replace(found, persisted=True)
    owner.persist_frozen(conn, provider, owner.FrozenSourceResult(
        compat, payload, found.observed_at or _iso(now)),
        now=None if now is None else now.timestamp())
    return dataclasses.replace(found, persisted=True)


def _load(conn, provider, compat, token) -> "Freeze | None":
    """The persisted freeze for ``compat`` (dropping any other key's), or
    None when there is none that decodes."""
    result = owner.load_frozen(conn, provider, compat)
    owner.drop_frozen(conn, provider, keep=compat)
    if result is None:
        return None
    try:
        state, panels, legs = decode_payload(provider, result.payload)
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        owner._diagnostic("read-model-freeze", "undecodable",
                          provider=provider, exc=exc)
        return None
    if state is None and panels is None:
        return None
    if provider == "codex" and state is not None:
        # #888 S2 §5.8: an older payload's token never names a population
        # this process consumed.
        state = _strip_codex_provenance(state)
    return Freeze(provider, token, state, panels, result.observed_at,
                  persisted=True, legs=legs)


def _iso(now: "dt.datetime | None") -> str:
    moment = now if now is not None else dt.datetime.now(dt.timezone.utc)
    return moment.isoformat()


def finish(snap, decisions: Decisions, *, open_read, now_utc, sig=None,
           retractions=None, restamp=None, retry_unlive=False) -> Any:
    """The end of a build: bracket the owner phase's readiness, serve every
    publication the build must not publish from its own reads, and record
    the providers that stayed coherent as the live publication.

    A provider is served in place (its last coherent publication, or
    unavailable) when the owner phase decided so, when a rebuild began
    while the build read, when the provider was ``ready`` at both ends
    under another rebuild token (a rebuild that started and completed
    inside the build, #862 F6). Runs after the build's cut handle is
    released, so the bracket reads a fresh snapshot (§5.5 amendment 5a).
    A provider recorded live has its publication's generation recorded as
    installed (``note_installed``): its reader lease moves to it, while a
    provider served in place keeps the lease of the publication it serves.
    ``open_read`` opens a read-only cache
    connection (the build's own query reads); ``sig``/``retractions`` are
    the build's ``data_version`` inputs, recorded with a live publication;
    ``restamp(frozen)`` re-derives the snapshot's ``data_version`` when
    this step serves a provider the owner phase did not.

    ``retry_unlive`` (§1 Amendment F1, F1.3): the build may be retried. A
    provider ready at both ends under another token with no live
    publication to serve is readable and ready, so instead of publishing it
    unavailable the build raises ``RebuildStraddled`` and its owner builds
    it once more under the keep plan (cold, with its actual values). A
    retry passes False, which keeps the bound: a second straddle serves it
    unavailable for one tick, as a provider with a live publication is
    always served that publication."""
    frozen = dict(decisions.frozen)
    after: "dict[str, tuple | None] | None" = None
    try:
        conn = open_read()
        try:
            after = _readiness(conn)
        finally:
            conn.close()
    except Exception as exc:
        owner._diagnostic("read-model-freeze", "bracket", exc=exc)
    added = False
    for provider in PROVIDERS:
        if provider in frozen:
            continue
        if after is None:
            continue
        token = _rebuild_token(after.get(provider))
        if token is not None:
            # A rebuild began while this build read: what it read may be the
            # partial refill. The next owner phase persists the freeze.
            found = _FROZEN.get(provider)
            if found is None or found.token != token:
                live = _LIVE.get(provider)
                found = (Freeze(provider, token, live.state, live.panels,
                                live.observed_at, legs=live.legs)
                         if live is not None else Freeze(provider, token))
                _FROZEN[provider] = found
            frozen[provider] = found
            added = True
            continue
        before_state = decisions.readiness.get(provider)
        now_state = after.get(provider)
        if (before_state is not None and now_state is not None
                and before_state[0] == "ready" == now_state[0]
                and before_state[1] != now_state[1]):
            # Ready at both ends under another token: a rebuild started and
            # completed while this build read, so its reads may straddle it.
            if retry_unlive and provider not in _LIVE and (
                    provider == "claude"
                    or getattr(snap, "source_bundle", None) is not None):
                # Nothing coherent to serve in place, and the provider is
                # ready now: build it once more rather than publish it
                # unavailable (§1 Amendment F1, F1.3).
                import _cctally_read_model_query as query
                cut = query.build_cut()
                covered = (tuple(item.provider for item in cut.providers)
                           if cut is not None else ())
                raise query.RebuildStraddled(
                    provider, tuple(dict.fromkeys((*covered, provider))))
            frozen[provider] = kept_freeze(provider)
            added = True
    if frozen:
        snap = _apply(snap, frozen)
        if added and restamp is not None:
            version = restamp(frozen)
            if version is not None:
                snap = dataclasses.replace(snap, data_version=version)
    # #1156 spec §5.6: a frame with outstanding failed output (its panel
    # retry record) never becomes the last coherent live publication.
    if (after is None or getattr(snap, "store_leg_failed", False)
            or getattr(snap, "panel_retry", None) is not None):
        return snap
    # #1196 §6.7: an A2 progress build publishes a walk still in flight; it
    # never becomes the live publication or the installed generation.
    if PROVISIONAL.get():
        return snap
    bundle = getattr(snap, "source_bundle", None)
    sources = (bundle.sources if bundle is not None
               and isinstance(getattr(bundle, "sources", None), Mapping)
               else None)
    # #888 S2 §5.2: a provider this attempt served from the prior generation
    # (a whole-bundle fallback, a degraded or a throttled partial) is not
    # what the build validated: it never becomes the live publication, and
    # its reader lease does not move.
    retained = getattr(snap, "retained_providers", None) or frozenset()
    for provider in PROVIDERS:
        if provider in frozen or provider in retained:
            continue
        before_state = decisions.readiness.get(provider)
        now_state = after.get(provider)
        if before_state is None or now_state is None:
            continue
        if before_state[0] != "ready" or now_state[:2] != before_state[:2]:
            continue
        state = sources.get(provider) if sources is not None else None
        if sources is not None and (
                state is None or state.availability == "unavailable"):
            continue
        if sources is None and provider != "claude":
            continue  # the TUI publishes no Codex source
        if provider == "codex" and any(state.panel_read_failures):
            # #1179: a failed read's empty rows are not a coherent generation
            # to freeze; Claude's are refused above by its retry record.
            continue
        panels = _frame_panels(snap) if provider == "claude" else None
        observed = getattr(snap, "generated_at", None) or now_utc
        _LIVE[provider] = Live(state, panels, _iso(observed),
                               provider_legs(sig, retractions, provider))
        import _cctally_read_model_query as query
        cut = query.build_cut(provider)
        item = cut.of(provider) if cut is not None else None
        owner.note_installed(provider,
                             item.generation if item is not None else None)
    return snap


def _apply(snap, frozen: "Mapping[str, Freeze]"):
    bundle = getattr(snap, "source_bundle", None)
    sources = (dict(bundle.sources) if bundle is not None
               and isinstance(getattr(bundle, "sources", None), Mapping)
               else None)
    changes: "dict[str, object]" = {}
    for provider, found in frozen.items():
        if provider == "claude":
            if found.panels is not None:
                # A payload an older binary persisted lacks a field added
                # since: it is served at its default, never the build's own.
                panels = ({name: make() for name, make
                           in CLAUDE_FIELDS.items()}
                          | {"blocks_panel_anchors": None}
                          | dict(found.panels))
                panels["sessions"] = _with_claude_titles(
                    panels.get("sessions"))
                changes.update(panels)
                changes["panel_read_failures"] = _served_read_failures(
                    snap, panels)
            elif found.state is None or sources is None:
                changes.update({name: make() for name, make
                                in CLAUDE_FIELDS.items()})
                changes["blocks_panel_anchors"] = None
                changes["panel_read_failures"] = _served_read_failures(
                    snap, {})
        if sources is None:
            continue
        if found.state is None:
            sources[provider] = unavailable_source_state(
                provider, UNAVAILABLE_WARNING)
            continue
        state = found.state
        if provider == "codex":
            import _cctally_dashboard_sources
            state = _cctally_dashboard_sources.refresh_codex_session_titles(
                state)
        sources[provider] = state
    if sources is not None:
        sources["all"] = compose_all_sources(
            sources["claude"], sources["codex"], sources["antigravity"])
        changes["source_bundle"] = dataclasses.replace(
            bundle, sources=sources)
    return dataclasses.replace(snap, **changes)


def _with_claude_titles(rows):
    """``rows`` with each session's request-gated title re-read (the freeze
    is title-free; the gate is applied at delivery as today)."""
    rows = list(rows or ())
    ids = [getattr(r, "session_id", None) for r in rows]
    ids = [i for i in ids if i]
    if not ids:
        return rows
    cache_module = sys.modules.get("_cctally_cache")
    reader = getattr(cache_module, "read_session_titles_bounded", None)
    try:
        titles = reader(ids) if reader is not None else None
    except Exception:
        titles = None
    titles = titles or {}
    return [dataclasses.replace(r, title=titles.get(r.session_id))
            if dataclasses.is_dataclass(r) and hasattr(r, "title") else r
            for r in rows]


# ── the persisted payload ───────────────────────────────────────────────────

def _strip_codex_provenance(state):
    """``state`` without its accounting provenance token (#888 S2 §5.8).

    The token names a population THIS process consumed and the allocator
    restarts in every process, so a persisted one could equal a token a
    later process mints for a different population. Dropped from every
    capture kind's state; the decision deadline and every other clock leg
    persist unchanged."""
    import _lib_snapshot_cache as sc
    clock_data = getattr(state, "clock_data", None)
    key = sc.CODEX_ACCOUNTING_PROVENANCE_KEY
    if not isinstance(clock_data, Mapping) or key not in clock_data:
        return state
    kept = {k: v for k, v in clock_data.items() if k != key}
    return dataclasses.replace(
        state, clock_data=(MappingProxyType(kept)
                           if isinstance(clock_data, MappingProxyType)
                           else kept))


def _strip_titles(provider: str, state, panels):
    """The title-free copy that may be persisted: Claude session rows lose
    their transcript-derived ``title``; the Codex state loses its private
    session labels (re-read from the task store at each install) and its
    process-local accounting provenance token (#888 S2 §5.8)."""
    if provider == "codex":
        state = dataclasses.replace(state, private_session_labels=None)
        state = _strip_codex_provenance(state)
    if panels is not None:
        panels = dict(panels)
        panels["sessions"] = [
            dataclasses.replace(r, title=None)
            if dataclasses.is_dataclass(r) and hasattr(r, "title") else r
            for r in panels.get("sessions") or ()]
    return state, panels


#: #1179, #1168: what a payload holds beside its panels, never among them. An
#: older binary replaces its frame's fields with the panels by name and has no
#: such field.
_BESIDE_PANELS = ("panel_read_failures", "blocks_panel_anchors")


def encode_payload(provider: str, state, panels, *, legs=None) -> bytes:
    state, panels = _strip_titles(provider, state, panels)
    tree = {"schema": PAYLOAD_SCHEMA, "provider": provider,
            "legs": None if legs is None else [int(x) for x in legs]}
    for name in _BESIDE_PANELS:
        if panels is not None and name in panels:
            tree[name] = encode(panels.pop(name))
    tree["state"], tree["panels"] = encode(state), encode(panels)
    return json.dumps(tree, separators=(",", ":"), sort_keys=True,
                      allow_nan=False).encode("utf-8")


def decode_payload(provider: str, payload: bytes):
    tree = json.loads(bytes(payload).decode("utf-8"))
    if tree.get("schema") != PAYLOAD_SCHEMA or tree.get("provider") != provider:
        raise ValueError("frozen payload of another schema or provider")
    legs = tree.get("legs")
    if legs is not None:
        if not (isinstance(legs, list) and len(legs) == 3
                and all(type(x) is int for x in legs)):
            raise ValueError("malformed frozen payload legs")
        legs = tuple(legs)
    panels = decode(tree["panels"])
    for name in _BESIDE_PANELS:
        if panels is not None and name in tree:
            panels[name] = decode(tree[name])
    return decode(tree["state"]), panels, legs


def _class_name(cls) -> str:
    name = f"{getattr(cls, '__module__', '')}:{cls.__qualname__}"
    if name not in FROZEN_CLASSES:
        raise TypeError(f"unencodable class {name}")
    return name


def _resolve(name: str):
    if not isinstance(name, str) or name not in FROZEN_CLASSES:
        raise TypeError(f"refused class {name!r}")
    module_name, _, qualname = name.partition(":")
    target: Any = sys.modules[module_name]
    for part in qualname.split("."):
        target = getattr(target, part)
    if not isinstance(target, type) or f"{target.__module__}:" \
            f"{target.__qualname__}" != name:
        raise TypeError(f"not the allowlisted class: {name}")
    return target


def encode(value) -> object:
    """A typed JSON tree of ``value`` (bit-exact floats, container kinds,
    zone-keyed datetimes, this program's dataclasses and named tuples)."""
    if value is None or isinstance(value, (bool, str)):
        return value
    kind = type(value)
    if kind is int:
        return value
    if isinstance(value, float):
        node = {"f": float.hex(float(value))}
        exact = getattr(value, "exact", None)
        if exact is not None:
            import _lib_exact_sum
            node["x"] = base64.b64encode(
                _lib_exact_sum.encode(exact)).decode("ascii")
        return node
    if isinstance(value, enum.Enum):
        return {"en": _class_name(kind), "v": encode(value.value)}
    if isinstance(value, int):
        raise TypeError(f"unencodable int subclass {kind.__qualname__}")
    if isinstance(value, dt.datetime):
        return {"dt": value.replace(tzinfo=None).isoformat(),
                "tz": _zone(value.tzinfo), "fold": value.fold}
    if isinstance(value, dt.date):
        return {"date": value.isoformat()}
    if isinstance(value, dt.timedelta):
        return {"td": [value.days, value.seconds, value.microseconds]}
    if isinstance(value, tuple) and hasattr(kind, "_fields"):
        return {"nt": _class_name(kind), "v": [encode(v) for v in value]}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {"dc": _class_name(kind),
                "f": [[f.name, encode(getattr(value, f.name))]
                      for f in dataclasses.fields(value)]}
    if kind is MappingProxyType:
        return {"mp": [[encode(k), encode(v)] for k, v in value.items()]}
    if kind is dict:
        return {"d": [[encode(k), encode(v)] for k, v in value.items()]}
    if kind is list:
        return {"l": [encode(v) for v in value]}
    if kind is tuple:
        return {"t": [encode(v) for v in value]}
    if kind in (frozenset, set):
        return {"fs" if kind is frozenset else "s":
                [encode(v) for v in value]}
    raise TypeError(f"unencodable value of type {kind.__qualname__}")


def _zone(tz) -> "object":
    if tz is None:
        return None
    if tz is dt.timezone.utc:
        return "utc"
    key = getattr(tz, "key", None)
    if isinstance(key, str):
        return {"zone": key}
    if isinstance(tz, dt.timezone):
        offset = tz.utcoffset(None)
        # The name too, so a named fixed offset (``timezone(…, "IST")``, or
        # an explicitly named UTC that is not the singleton) decodes to an
        # equal zone that renders, and re-encodes, the same.
        return {"offset": [offset.days, offset.seconds, offset.microseconds],
                "name": tz.tzname(None)}
    raise TypeError(f"unencodable tzinfo {type(tz).__qualname__}")


def _unzone(node):
    if node is None:
        return None
    if node == "utc":
        return dt.timezone.utc
    if "zone" in node:
        from zoneinfo import ZoneInfo
        return ZoneInfo(node["zone"])
    offset = dt.timedelta(*node["offset"])
    if "name" in node:
        return dt.timezone(offset, str(node["name"]))
    return dt.timezone(offset)


def decode(node) -> object:
    if node is None or isinstance(node, (bool, str, int)):
        return node
    if not isinstance(node, dict):
        raise ValueError("malformed frozen payload node")
    if "f" in node and len(node) <= 2 and "dc" not in node:
        value = float.fromhex(node["f"])
        if "x" in node:
            import _lib_exact_sum
            carried = float.__new__(_lib_exact_sum.ExactFloat, value)
            carried.exact = _lib_exact_sum.decode(
                base64.b64decode(node["x"]))
            return carried
        return value
    if "en" in node:
        return _resolve(node["en"])(decode(node["v"]))
    if "dt" in node:
        return dt.datetime.fromisoformat(node["dt"]).replace(
            tzinfo=_unzone(node["tz"]), fold=node.get("fold", 0))
    if "date" in node:
        return dt.date.fromisoformat(node["date"])
    if "td" in node:
        return dt.timedelta(*node["td"])
    if "nt" in node:
        return _resolve(node["nt"])._make(decode(v) for v in node["v"])
    if "dc" in node:
        cls = _resolve(node["dc"])
        obj = object.__new__(cls)
        for name, value in node["f"]:
            object.__setattr__(obj, name, decode(value))
        return obj
    if "mp" in node:
        return MappingProxyType({decode(k): decode(v) for k, v in node["mp"]})
    if "d" in node:
        return {decode(k): decode(v) for k, v in node["d"]}
    if "l" in node:
        return [decode(v) for v in node["l"]]
    if "t" in node:
        return tuple(decode(v) for v in node["t"])
    if "fs" in node:
        return frozenset(decode(v) for v in node["fs"])
    if "s" in node:
        return {decode(v) for v in node["s"]}
    raise ValueError("malformed frozen payload node")
