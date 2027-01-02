"""Dashboard share feature (#279 S5 F1): shims + builders + handler impls.

Consumer-only sibling of ``bin/_cctally_dashboard.py`` — it re-imports every
name below, so ``bin/cctally``'s re-exports and the share pytest files
(``tests/test_share_top_projects.py``, ``…_period_resolver.py``,
``…_v2_panel_ordering.py``) keep resolving unchanged (spec §2/§3).

What lives here (spec §3):
- the five share-CLI accessor shims (``_share_load_lib``, ``_share_now_utc``,
  ``_share_now_utc_iso``, ``_share_history_recipe_id``, ``_share_iso`` — each
  still forwards late-binding to ``sys.modules["cctally"]``, so moving the
  shim preserves the ``ns["X"]`` patch surface);
- ``_SHARE_POST_MAX_BYTES`` + the share-panel period constants
  (``_SHARE_PANELS_PERIOD_FIXED`` / ``_SHARE_PANELS_PERIOD_OVERRIDABLE``);
  the dashboard-bind validators stay in the dashboard;
- the share-period override pipeline + the per-panel share-data builders;
- the ten share handler methods as ``*_impl(handler, …)`` free functions
  (``self.`` → ``handler.`` throughout; ``type(self)`` → ``type(handler)``),
  the file's own ``_handle_get_project_detail_impl`` precedent. The
  dashboard keeps ten thin bound delegators on ``DashboardHTTPHandler``.

Cross-module reaches (spec §2.1 "fully-qualify cross-module refs"): the
cctally-forwarding accessor shims the moved code called by bare name
(``load_config``, ``get_display_tz_pref``, ``config_writer_lock``, and
``c = _cctally()``) are inlined to their ``sys.modules["cctally"].X``
call-time reach — identical behavior, ns["X"] patch surface preserved (none
is dashboard-object-patched; audited). ``get_claude_session_entries`` is
reached at call time via ``sys.modules["_cctally_dashboard"]`` (spec §3 gate
/ plan Step 2): the share tests patch the cctally namespace, but the
dashboard-object reach is strictly stronger (it ALSO honors a dashboard-
module-object patch, which the rebuild-parity cache-report tests use) and
cycle-free.
"""
from __future__ import annotations

import dataclasses as _dataclasses
import datetime as dt
import json
import pathlib
import re
import sqlite3
import sys
from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace
from zoneinfo import ZoneInfo

from _cctally_core import open_db, parse_iso_datetime
from _cctally_config import save_config, _load_config_unlocked
from _lib_dashboard_sources import source_read_failures
from _lib_fmt import stable_sum
from _lib_forecast import corrected_percent_point
from _lib_pricing import _calculate_entry_cost, claude_usage_dict
from _lib_display_tz import _resolve_tz, resolve_display_tz_name


# Share-CLI helpers consumed by the dashboard's share-data builders.
def _share_stats_reader():
    """The share surface's stats reader (#787 / #861 spec 5.11, AD21): a
    connection-shaped reader whose every statement is one interactive query
    read unit. Under a request ceiling it never creates, migrates or recovers
    stats.db (the startup phase needs the owner's capabilities, so the owner
    is told instead); a store the query refuses raises `StoreUnavailable` (a
    `sqlite3.DatabaseError`) at the first statement, which every share caller
    already degrades on. A caller holding the owner's authority keeps today's
    owner startup."""
    import _cctally_store_access
    return _cctally_store_access.statement_reader(
        "stats", policy="interactive")


def _share_load_lib(*args, **kwargs):
    return sys.modules["cctally"]._share_load_lib(*args, **kwargs)


def _share_read_refusal(cause: "Exception | None" = None):
    """The refusal of a share one of whose inputs could not be read (#1179
    §5.7), for a caller to raise: an empty list would be exported as a
    period without usage. A ``ValueError``, so a builder must not make a
    project read inside a guard that catches one."""
    from _cctally_dashboard_sources import SourceCapabilityUnavailable
    refusal = SourceCapabilityUnavailable("a share input could not be read")
    refusal.__cause__ = cause
    return refusal


def _optional_float(value):
    """``float(value)`` when there is a value, ``None`` when there is not.

    #620 S1 D5. The idiom this replaces — ``float(getattr(x, "f", 0.0) or
    0.0)`` — collapses three distinct states (a real zero, an explicit
    ``None``, and a missing attribute) onto one number, so a withheld
    measurement leaves the builder indistinguishable from a measured zero.
    Written as a helper rather than repeated inline because the reason is
    the same at every site and the inline form reads as a default.
    """
    if value is None:
        return None
    # No `except (TypeError, ValueError): return None`. On a surface whose
    # entire purpose is telling "absent" apart from "present", reporting a
    # malformed value as withheld is the same conflation the helper removes.
    # A malformed value is a defect and must surface as one (#620 S1).
    return float(value)


def _share_now_utc(*args, **kwargs):
    return sys.modules["cctally"]._share_now_utc(*args, **kwargs)


def _share_now_utc_iso(*args, **kwargs):
    return sys.modules["cctally"]._share_now_utc_iso(*args, **kwargs)


def _share_history_recipe_id(*args, **kwargs):
    return sys.modules["cctally"]._share_history_recipe_id(*args, **kwargs)


def _share_iso(*args, **kwargs):
    return sys.modules["cctally"]._share_iso(*args, **kwargs)


# #279 S1 F3: cap on /api/share/* POST bodies. The share composer sends bigger
# payloads than the 4 KB settings POSTs (a multi-panel compose recipe), but
# must still be bounded — 64 KiB comfortably exceeds any real payload (render is
# one panel; compose is up to the basket cap of 20 sections, each with a
# small options recipe).
_SHARE_POST_MAX_BYTES = 64 * 1024


# === Share-period override pipeline (dashboard-internal share helpers) =====
# Used by DashboardHTTPHandler's POST /api/share/render to rebuild a single
# panel's DataSnapshot against a shifted ``now_utc`` (kind=previous) or a
# custom date range (kind=custom). Pre-extract location: bin/cctally L13495.

_SHARE_PANELS_PERIOD_FIXED = ("forecast", "current-week", "sessions")
# Panels whose period is intrinsic to the panel's identity. We accept
# `kind="current"` (= no override) and reject anything else with 400.

_SHARE_PANELS_PERIOD_OVERRIDABLE = ("weekly", "daily", "monthly", "trend", "blocks")


def _share_resolve_period(panel: str, options: dict):
    """Return (now_utc_override, start_override, error_dict) for the period.

    - `(None, None, None)` — no override needed (period absent or
      `kind="current"`). Caller continues with the cached DataSnapshot.
    - `(datetime, None, None)` — `kind="previous"`. Caller rebuilds with
      this `now_utc`; window length stays at the panel default.
    - `(datetime, datetime, None)` — `kind="custom"`. Caller rebuilds
      with `now_utc = end_dt` AND a derived window length spanning
      `[start_dt, end_dt]` (computed by `_share_apply_period_override`
      per panel). Spec §6.3 advertises "Custom (start–end pickers)";
      honoring the start picker means the rendered window's left edge
      moves with it. The 2-tuple form silently ignored `start_dt`.
    - `(None, None, {...})` — validation failure; caller emits 400.

    `parse_iso_datetime` (the same parser used by every other share
    surface) accepts trailing `Z` / `+HH:MM` and naive forms. Naive
    inputs are treated as UTC by `parse_iso_datetime` and downstream
    UTC-fixup, so a date-only string like ``"2026-05-04"`` lands at
    midnight UTC.
    """
    period = options.get("period")
    if period is None or not isinstance(period, dict):
        # Absent → no override, defaults to current. (Permissive: the
        # UI always sends a period block, but older basket recipes /
        # CLI parity may omit it.)
        return (None, None, None)
    kind = period.get("kind", "current")
    if kind not in ("current", "previous", "custom"):
        return (None, None, {"error": f"unknown period kind: {kind!r}",
                              "field": "options.period.kind"})
    if panel in _SHARE_PANELS_PERIOD_FIXED:
        if kind != "current":
            return (None, None, {
                "error": (f"panel {panel!r} only supports period kind='current'; "
                          f"got {kind!r}"),
                "field": "options.period.kind",
            })
        return (None, None, None)
    # Overridable panels — handle each kind.
    if kind == "current":
        return (None, None, None)
    if kind == "previous":
        delta = _share_previous_period_delta(panel)
        return (_share_now_utc() - delta, None, None)
    # kind == "custom"
    start_str = period.get("start")
    end_str = period.get("end")
    if not isinstance(start_str, str) or not start_str \
            or not isinstance(end_str, str) or not end_str:
        return (None, None, {
            "error": "custom period requires non-empty start + end ISO dates",
            "field": "options.period",
        })
    try:
        start_dt = parse_iso_datetime(start_str, "options.period.start")
        end_dt = parse_iso_datetime(end_str, "options.period.end")
    except ValueError as exc:
        return (None, None, {"error": f"invalid period date: {exc}",
                              "field": "options.period"})
    if end_dt <= start_dt:
        return (None, None, {
            "error": ("custom period end must be strictly after start "
                      f"(got start={start_str!r}, end={end_str!r})"),
            "field": "options.period",
        })
    return (end_dt, start_dt, None)


def _share_custom_window_n(panel: str, start_dt: "dt.datetime",
                            end_dt: "dt.datetime") -> int:
    """Per-panel window length covering `[start_dt, end_dt]`, min 1.

    Each overridable panel exposes a different unit:
        - weekly / trend → weeks
        - daily          → days (inclusive)
        - monthly        → calendar months (inclusive)
    Blocks doesn't use this helper — its builder is window-anchored via
    `week_start_at`/`week_end_at`, not `n`, so we pass `start_dt`/`end_dt`
    directly to `_dashboard_build_blocks_panel`.

    Inputs are timezone-aware UTC datetimes (`parse_iso_datetime` UTCs
    naive inputs upstream). Math is purely on the timedelta + calendar
    diffs; `_dashboard_build_monthly_periods` does its own display-tz
    bucketing on the resulting window.
    """
    import math as _math
    delta_seconds = (end_dt - start_dt).total_seconds()
    delta_days = _math.ceil(delta_seconds / 86400.0)
    if panel in ("weekly", "trend"):
        return max(1, _math.ceil(delta_days / 7))
    if panel == "daily":
        return max(1, int(delta_days))
    if panel == "monthly":
        months = ((end_dt.year - start_dt.year) * 12
                  + (end_dt.month - start_dt.month) + 1)
        return max(1, months)
    # Shouldn't reach here — `_share_apply_period_override` handles
    # blocks separately. Defensive: return 1 rather than raising.
    return 1


def _share_previous_period_delta(panel: str) -> "dt.timedelta":
    """How far back `now_utc` shifts for `kind='previous'` on each panel.

    weekly/daily: 7 days. monthly: one whole month worth (we shift to
    the last day of the previous month at call time to handle variable
    month length, so this is unused — the caller routes through
    `_share_resolve_period` which special-cases monthly). trend: 8 weeks
    (one trend window). blocks: 5 hours (one block).
    """
    if panel == "weekly":
        return dt.timedelta(days=7)
    if panel == "daily":
        return dt.timedelta(days=7)
    if panel == "monthly":
        return dt.timedelta(days=30)  # close-enough for the resolver;
                                       # see _share_resolve_period_monthly
                                       # below for the calendar-aware
                                       # version when needed.
    if panel == "trend":
        return dt.timedelta(days=8 * 7)
    if panel == "blocks":
        return dt.timedelta(hours=5)
    raise ValueError(f"_share_previous_period_delta: no delta for panel {panel!r}")


def _share_apply_period_override(panel: str, options: dict,
                                  snap: "DataSnapshot | None"):
    """Return (snap_or_None, error_dict_or_None).

    Walks `_share_resolve_period`, then re-builds the panel's DataSnapshot
    field from DB when an override is requested. `dataclasses.replace`
    yields a shallow copy with one field swapped. Returns the original
    `snap` unchanged when no override applies.
    """
    if snap is None:
        # No cached snapshot to override against — return None unchanged
        # and let the panel_data builder's empty-snapshot path handle it.
        # Still validate the period option so the user gets a 400 on
        # malformed input even before the sync thread's first tick.
        _, _, err = _share_resolve_period(panel, options)
        return (snap, err)
    now_override, start_override, err = _share_resolve_period(panel, options)
    if err is not None:
        return (None, err)
    if now_override is None:
        return (snap, None)
    # For `kind="custom"`, derive a per-panel window length covering
    # `[start_override, now_override]` so the rendered window honors the
    # Start picker (spec §6.3). For `kind="previous"`, `start_override`
    # is None → window length stays at the panel's default.
    n_override = (
        _share_custom_window_n(panel, start_override, now_override)
        if start_override is not None else None
    )
    import dataclasses as _dc
    # Cross-module accessor — moved-function calls that are ALSO
    # monkeypatched in tests (``_dashboard_build_*``, ``_tui_build_trend``)
    # must resolve through cctally's namespace so ``monkeypatch.setitem(ns,
    # "_dashboard_build_weekly_periods", spy)`` propagates here per spec §5.6.
    c = sys.modules["cctally"]
    # #787 / #861 spec 5.11, AD21: a share override is a pure query caller.
    # Its stats reads are statements of one read unit each (a connection-
    # shaped reader that never creates, migrates or recovers), so no stats
    # SHARED lock outlives a statement while the builders compute.
    conn = _share_stats_reader()
    # #862 T12 (§5.8): every panel is answered by the live panel's
    # projection-backed assembly at the overridden instant, over one
    # matching Claude cut read in this route's own query session (the
    # builders' cold read of the requested window when no cut matches).
    import contextlib as _contextlib
    import _cctally_read_model_query as _rmq
    route = _contextlib.ExitStack()
    try:
        route.enter_context(_rmq.route_cut(("claude",)))
        if panel == "weekly":
            kwargs: dict = {"skip_sync": True}
            if n_override is not None:
                kwargs["n"] = n_override
            rows = c._dashboard_build_weekly_periods(conn, now_override, **kwargs)
            return (_dc.replace(snap, weekly_periods=rows), None)
        if panel == "daily":
            display_tz_name = options.get("display_tz", "Etc/UTC")
            try:
                display_tz = ZoneInfo(display_tz_name) if display_tz_name else None
            except Exception:
                display_tz = None
            kwargs = {"skip_sync": True, "display_tz": display_tz}
            if n_override is not None:
                kwargs["n"] = n_override
            rows = c._dashboard_build_daily_panel(conn, now_override, **kwargs)
            return (_dc.replace(snap, daily_panel=rows), None)
        if panel == "monthly":
            kwargs = {"skip_sync": True}
            if n_override is not None:
                kwargs["n"] = n_override
            rows = c._dashboard_build_monthly_periods(conn, now_override, **kwargs)
            return (_dc.replace(snap, monthly_periods=rows), None)
        if panel == "trend":
            kwargs = {"skip_sync": True}
            if n_override is not None:
                kwargs["count"] = n_override
            rows = c._tui_build_trend(conn, now_override, **kwargs)
            return (_dc.replace(snap, trend=rows), None)
        if panel == "blocks":
            # `_dashboard_build_blocks_panel` is window-anchored via
            # `week_start_at`/`week_end_at`, not `n`. For `kind='custom'`,
            # use the user's [start_dt, end_dt] verbatim. For
            # `kind='previous'`, fall back to a 7-day window ending at
            # the override `now_utc` (the spec's prior-block semantics —
            # intentionally NOT aligned to subscription-week boundaries
            # since the share period override is wall-clock-aware, not
            # quota-aware).
            if start_override is not None:
                week_start_at = start_override
                week_end_at = now_override
            else:
                week_start_at = now_override - dt.timedelta(days=7)
                week_end_at = now_override
            rows = c._dashboard_build_blocks_panel(
                conn, now_override,
                week_start_at=week_start_at,
                week_end_at=week_end_at,
                skip_sync=True,
            )
            return (_dc.replace(snap, blocks_panel=rows), None)
        # forecast / current-week / sessions: resolver already gated; we
        # only reach here for `kind="current"`, which returns no
        # override.
        return (snap, None)
    finally:
        try:
            route.close()
        finally:
            conn.close()


def _share_apply_content_toggles(snap_built, options: dict):
    """Strip chart / table from a built ShareSnapshot per render options.

    The render kernel consumes whatever the template builder emits, so
    chart/table on-off can't be expressed by the builder alone (every
    builder unconditionally emits both). Apply the toggle here, after
    the builder, before `render()` / `compose()` prepare it.
    ShareSnapshot is frozen;
    `dataclasses.replace` returns a new instance.

    Defaults preserve pre-toggle behavior: `show_chart` defaults to
    True, `show_table` defaults to True. Explicit False on either
    drops the corresponding payload.
    """
    import dataclasses as _dc
    show_chart = bool(options.get("show_chart", True))
    show_table = bool(options.get("show_table", True))
    changes: dict = {}
    if not show_chart:
        changes["chart"] = None
    if not show_table:
        changes["columns"] = ()
        changes["rows"] = ()
    if not changes:
        return snap_built
    return _dc.replace(snap_built, **changes)


# Cap on how many `(project, cost)` rows builders return for top_projects.
# Templates take `top_n` from options (default 5, see _lib_share_templates)
# and apply their own cap on top of this. The headroom matters because:
#   (a) the scrubber walks ProjectCells once per row, so unbounded length
#       balloons render-time anonymization cost;
#   (b) the live preview iframe streams the full table chrome;
#   (c) 20 covers any realistic `top_n` knob value (UI typically caps at 10).
_SHARE_TOP_PROJECTS_BUILDER_CAP = 20


def _share_top_projects_for_range(
    range_start: "dt.datetime",
    range_end: "dt.datetime",
    *,
    skip_sync: bool = True,
) -> list[tuple[str, float]]:
    """Aggregate session_entries in `[range_start, range_end]` by project_path.

    Returns `[(project_path_or_'(unknown)', cost_usd), ...]` sorted desc by
    cost and capped at `_SHARE_TOP_PROJECTS_BUILDER_CAP`. Templates apply
    a further `top_n` cap (default 5).

    Routes through `get_claude_session_entries` so we get `project_path`
    in the join — same cache-first/lock-contention/direct-JSONL fallback
    chain the rest of the share path relies on. `skip_sync=True` by
    default: the sync thread has already done its tick at snapshot-build
    time, and a per-request ingest would block the share render on
    `cache.db.lock`.

    Cost computation goes through `_calculate_entry_cost` — the
    single-source-of-truth pricing path. Mirrors `_compute_block_totals`'
    `by_project` bucketing exactly, so the reconcile invariant
    `SUM(top_projects) ≈ panel.cost_usd` is preserved within ULP drift
    when the panel's cost matches the same time range (e.g., current
    week, current 5h block).

    NULL `project_path` collapses to the `(unknown)` sentinel. Anon
    happens later, in the preparation pass `render()` and `compose()` run
    over the raw snapshot; builders always emit real names per the
    kernel's privacy chokepoint contract. (It is NOT `_scrub()`: that
    function is retained for backward compatibility and no production
    path calls it.)
    """
    # #1157 §3.1: the (up to twelve-month) joined read is folded into the
    # per-project buckets inside its query session, never materialized.
    pricing_failed = False

    def fold(entries) -> dict[str, float]:
        nonlocal pricing_failed
        bucket: dict[str, float] = {}
        for entry in entries:
            try:
                cost = _share_entry_cost(entry)
            except Exception:
                pricing_failed = True
                raise
            key = entry.project_path or "(unknown)"
            bucket[key] = bucket.get(key, 0.0) + cost
        return bucket

    try:
        # late-binding: reach the dashboard module object so both the ns-patch (share tests)
        # and a dashboard-object patch (rebuild-parity) are honored (#279 S5 F1 / spec §3).
        bucket = sys.modules["_cctally_dashboard"].get_claude_session_entries(
            range_start, range_end, skip_sync=skip_sync, consume=fold,
        )
    except Exception as exc:
        if pricing_failed:
            # A pricing failure propagates, as it did when the fold ran after
            # the read. The rows stream from the store, so any other failure
            # inside the fold is the read's own.
            raise
        # `get_claude_session_entries` already has its own fallback chain;
        # past it the projects are unknown, not absent.
        raise _share_read_refusal(exc)
    return _share_ranked_projects(bucket)


def _share_ranked_projects(costs: "dict[str, float]") -> list[tuple[str, float]]:
    """``{project: cost}`` as the builders' capped top-projects list."""
    ranked = sorted(costs.items(), key=lambda kv: -kv[1])
    return [(path, cost) for path, cost in ranked[:_SHARE_TOP_PROJECTS_BUILDER_CAP]]


def _share_per_day_per_project_for_range(
    range_start: "dt.datetime",
    range_end: "dt.datetime",
    *,
    display_tz: str,
    skip_sync: bool = True,
) -> dict[str, dict[str, float]]:
    """Aggregate session_entries in [range_start, range_end] by
    (day-in-display_tz, project_path).

    Returns {date_str: {project_path_or_'(unknown)': cost_usd}}. Same
    cache-first/lock-contention/direct-JSONL fallback chain as
    `_share_top_projects_for_range`. Day bucket computed in display_tz
    so the rendered row label matches. Issue #33.
    """
    try:
        tz = ZoneInfo(display_tz) if display_tz else dt.timezone.utc
    except Exception:
        tz = dt.timezone.utc
    out: dict[str, dict[str, float]] = {}
    try:
        # late-binding: reach the dashboard module object so both the ns-patch (share tests)
        # and a dashboard-object patch (rebuild-parity) are honored (#279 S5 F1 / spec §3).
        entries = sys.modules["_cctally_dashboard"].get_claude_session_entries(
            range_start, range_end, skip_sync=skip_sync,
        )
    except Exception as exc:
        raise _share_read_refusal(exc)
    for entry in entries:
        usage = claude_usage_dict(   # #195 chokepoint
            input_tokens=entry.input_tokens,
            output_tokens=entry.output_tokens,
            cache_creation_tokens=entry.cache_creation_tokens,
            cache_read_tokens=entry.cache_read_tokens,
            cache_1h_tokens=getattr(entry, "cache_1h_tokens", None),
            speed=getattr(entry, "speed", None),
        )
        cost = _calculate_entry_cost(
            entry.model, usage, mode="auto", cost_usd=entry.cost_usd,
            request_at=entry.timestamp,
        )
        day = entry.timestamp.astimezone(tz).strftime("%Y-%m-%d")
        proj = entry.project_path or "(unknown)"
        out.setdefault(day, {})
        out[day][proj] = out[day].get(proj, 0.0) + cost
    return out


def _share_block_ownership_context(range_start, range_end):
    """The canonical five-hour windows competing over ``[range_start,
    range_end]``, as ``(windows, owner_key_by_block_start_epoch)``.

    #751a: a block cannot decide what it owns without knowing what its
    neighbours own, so the caller widens this range past what it displays
    purely in order to exclude a predecessor's entries.
    """
    import _lib_blocks

    _selected, _overrides, canonical_intervals = (
        sys.modules["cctally"]._load_recorded_five_hour_windows(
            range_start, range_end,
        )
    )
    windows = []
    owner_key_by_start: dict[int, object] = {}
    for anchor, (block_start, reset) in canonical_intervals.items():
        windows.append(_lib_blocks.OwnedWindow(
            key=anchor, start=block_start, reset=reset,
        ))
        owner_key_by_start[int(block_start.timestamp())] = anchor
    return windows, owner_key_by_start


def _share_entry_cost(entry) -> float:
    usage = claude_usage_dict(   # #195 chokepoint
        input_tokens=entry.input_tokens,
        output_tokens=entry.output_tokens,
        cache_creation_tokens=entry.cache_creation_tokens,
        cache_read_tokens=entry.cache_read_tokens,
        cache_1h_tokens=getattr(entry, "cache_1h_tokens", None),
        speed=getattr(entry, "speed", None),
    )
    return _calculate_entry_cost(
        entry.model, usage, mode="auto", cost_usd=entry.cost_usd,
        request_at=entry.timestamp,
    )


def _share_per_block_per_project_by_ownership(starts, iso_by_start_epoch):
    """Per-block per-project costs over the entries each block OWNS.

    The rollup-table path above is the canonical source; this runs only
    when that table is empty or unreadable. It used to sweep each block's
    raw ``[start, start + 5h]`` interval through a per-range project
    helper (removed in #1157 once nothing called it), which is an
    independent reselection: two windows overlapping after a reset shift each claimed
    the overlap entries, and the artifact's per-block per-project
    breakdown double-counted them (#751a review P2-1).

    Ownership is resolved once, by the one rule in
    ``_lib_blocks.partition_entries_by_owner``. A block with no canonical
    row is heuristic, so it reads the leftovers — the entries no exact
    window contains — inside its own interval, which is the grouping
    pass's own treatment of them.
    """
    import _lib_blocks

    five_hours = dt.timedelta(hours=5)
    earliest, latest = min(starts), max(starts)
    out: dict[str, dict[str, float]] = {
        iso: {} for iso in iso_by_start_epoch.values()
    }
    try:
        windows, owner_key_by_start = _share_block_ownership_context(
            earliest - five_hours, latest + 2 * five_hours,
        )
        # late-binding: reach the dashboard module object so both the ns-patch
        # (share tests) and a dashboard-object patch (rebuild-parity) are
        # honored (#279 S5 F1 / spec §3).
        entries = list(
            sys.modules["_cctally_dashboard"].get_claude_session_entries(
                earliest, latest + 2 * five_hours, skip_sync=True,
            )
        )
    except Exception as exc:
        raise _share_read_refusal(exc)
    owned, leftovers = _lib_blocks.partition_entries_by_owner(entries, windows)
    for start in starts:
        block_iso = iso_by_start_epoch[int(start.timestamp())]
        owner_key = owner_key_by_start.get(int(start.timestamp()))
        if owner_key is None:
            mine = [
                e for e in leftovers
                if start <= e.timestamp < start + five_hours
            ]
        else:
            mine = owned.get(owner_key, [])
        bucket = out[block_iso]
        for entry in mine:
            key = entry.project_path or "(unknown)"
            bucket[key] = bucket.get(key, 0.0) + _share_entry_cost(entry)
    return out


def _share_per_block_per_project(
    recent_blocks: list[dict],
) -> dict[str, dict[str, float]]:
    """Aggregate per-block per-project costs from `five_hour_block_projects`.

    Returns {block_start_at_iso: {project_path_or_'(unknown)': cost_usd}}.

    The rollup rows are reached through their parent's `block_start_at`
    rather than through a window key derived here. `five_hour_block_projects.
    five_hour_window_key` is canonicalized from the window's RESET, so a key
    derived from the block's START missed every row by the block duration and
    the lookup never resolved — which made the fallback the effective path
    (#751a review P2-1). Resolving the parent by its own recorded start is a
    lookup rather than a second derivation, so no third key shape is created
    (CLAUDE.md "5-hour windows").

    The rollup answers only for an interval with one block (#876): the rows
    of two accounts' blocks are not one block's breakdown, and one of them may
    still be provisional. Every other interval reads
    `_share_per_block_per_project_by_ownership`, which prices the entries each
    block owns, and so does a rollup that is empty or unreadable (the first
    tick after a fresh install, or before stats-migration
    `002_five_hour_block_projects_backfill_v1` completes, issue #33).
    """
    if not recent_blocks:
        return {}
    out: dict[str, dict[str, float]] = {}
    starts: list[dt.datetime] = []
    iso_by_start_epoch: dict[int, str] = {}
    for b in recent_blocks:
        try:
            ts = parse_iso_datetime(b["start_at"], "share.block.start_at")
        except (ValueError, KeyError):
            continue
        ts = ts.astimezone(dt.timezone.utc)
        starts.append(ts)
        iso_by_start_epoch[int(ts.timestamp())] = b["start_at"]
    if not starts:
        return out
    epochs = list(iso_by_start_epoch)
    try:
        conn = _share_stats_reader()
        try:
            placeholders = ",".join("?" for _ in epochs)
            rows = conn.execute(
                f"SELECT unixepoch(b.block_start_at) AS start_epoch, "
                f"       p.project_path, p.cost_usd, b.id "
                f"  FROM five_hour_blocks b "
                f"  LEFT JOIN five_hour_block_projects p ON b.id = p.block_id "
                f" WHERE unixepoch(b.block_start_at) IN ({placeholders})",
                epochs,
            ).fetchall()
        finally:
            conn.close()
        claims: dict[int, set[int]] = {}
        for start_epoch, _project_path, _cost, block_id in rows:
            claims.setdefault(int(start_epoch), set()).add(block_id)
        for start_epoch, project_path, cost, _block_id in rows:
            if cost is None or len(claims[int(start_epoch)]) != 1:
                continue
            bucket = out.setdefault(iso_by_start_epoch[int(start_epoch)], {})
            proj = project_path or "(unknown)"
            bucket[proj] = bucket.get(proj, 0.0) + float(cost)
    except (sqlite3.DatabaseError, OSError):
        out = {}
    missing = {epoch: iso for epoch, iso in iso_by_start_epoch.items()
               if iso not in out}
    if missing:
        out.update(_share_per_block_per_project_by_ownership(
            [start for start in starts
             if int(start.timestamp()) in missing], missing))
    return out


def _share_blocks_cost_note(rows) -> "str | None":
    """The note of a blocks artifact over these panel rows (#876): a retained
    cost that stops at its last reading, or an open block that is not the
    active one, whose final cost is not settled yet. An unreadable store adds
    nothing."""
    import _cctally_five_hour
    import _lib_five_hour_close as close_kernel

    if not rows:
        return None
    now = _share_now_utc()
    states = {close_kernel.partial_cost(
        row.cost_basis, last_reading=row.last_observed_at, reset=row.end_at,
        active=False) for row in rows if row.cost_basis is not None}
    epochs = [int(parse_iso_datetime(
        row.start_at, "blocks.start_at").timestamp()) for row in rows]
    try:
        conn = _share_stats_reader()
        try:
            still_open = [dict(row) for row in conn.execute(
                "SELECT is_closed, five_hour_window_key, five_hour_resets_at "
                "FROM five_hour_blocks WHERE is_closed = 0 "
                "AND unixepoch(block_start_at) IN "
                f"({','.join('?' for _ in epochs)})", epochs)]
            if still_open:
                _, current = _cctally_five_hour._latest_seven_day_and_window(
                    conn)
                if not all(_cctally_five_hour._block_is_active(
                        block, current, now) for block in still_open):
                    states.add("pending")
        finally:
            conn.close()
    except (sqlite3.DatabaseError, OSError):
        pass
    return close_kernel.partial_cost_note(states)


def _build_share_panel_data(panel: str, options: dict,
                            snap: "DataSnapshot | None") -> dict:
    """Dispatch to the per-panel builder; reuses the dashboard DataSnapshot.

    Each per-panel builder reads from the already-built `DataSnapshot`
    rather than re-running CLI aggregation queries — keeps /api/share/render
    cheap and ensures the share artifact matches what the dashboard panel
    is currently showing.
    """
    if panel == "weekly":      return _build_weekly_share_panel_data(options, snap)
    if panel == "daily":       return _build_daily_share_panel_data(options, snap)
    if panel == "monthly":     return _build_monthly_share_panel_data(options, snap)
    if panel == "trend":       return _build_trend_share_panel_data(options, snap)
    if panel == "forecast":    return _build_forecast_share_panel_data(options, snap)
    if panel == "blocks":      return _build_blocks_share_panel_data(options, snap)
    if panel == "sessions":    return _build_sessions_share_panel_data(options, snap)
    if panel == "current-week": return _build_current_week_share_panel_data(options, snap)
    if panel == "projects":    return _build_projects_share_panel_data(options, snap)
    raise ValueError(f"unknown share panel: {panel!r}")


def _share_empty_week_stub() -> dict:
    """Minimal week shape so empty snapshots render as "no data" cleanly.

    Recap builders index `weeks[idx]` directly; supplying one zero-filled
    row keeps that access safe without leaking misleading numbers (the
    rendered artifact shows $0.00 / 0.0% — accurate for an empty install).
    """
    return {
        "start_date":     _share_now_utc().strftime("%Y-%m-%d"),
        "cost_usd":       0.0,
        "pct_used":       0.0,
        "dollar_per_pct": 0.0,
        "top_projects":   [],
    }


def _build_weekly_share_panel_data(options: dict,
                                    snap: "DataSnapshot | None") -> dict:
    """Weekly panel_data — last 8 subscription weeks + current-week index.

    Reuses `DataSnapshot.weekly_periods` (WeeklyPeriodRow list), already
    built by `_dashboard_build_weekly_periods` in the sync thread. Empty
    snapshots emit a one-week stub so the Recap builder's `weeks[idx]`
    access stays safe (renders as $0.00 / 0.0% — accurate "no data").
    """
    rows = list(getattr(snap, "weekly_periods", None) or []) if snap else []
    # weekly_periods is newest-first (see _dashboard_build_weekly_periods).
    # Take the newest 8 and reverse to oldest→newest — the Recap template
    # reads weeks[0] as the start anchor and weeks[-1] as the right-edge
    # (current-week) anchor, and current_week_index addresses that order.
    rows_8 = list(reversed(rows[:8]))
    weeks: list[dict] = []
    current_idx = 0
    for i, r in enumerate(rows_8):
        if getattr(r, "is_current", False):
            current_idx = i
        # WeeklyPeriodRow.week_start_at is an ISO datetime string; the
        # Recap shape wants a YYYY-MM-DD date label. Slice the leading
        # 10 chars (or fall back to parsing).
        wsa = getattr(r, "week_start_at", "") or ""
        start_date = wsa[:10] if isinstance(wsa, str) and len(wsa) >= 10 else wsa
        cost = float(getattr(r, "cost_usd", 0.0) or 0.0)
        # `WeeklyPeriodRow.used_pct` is `float | None` — `None` when the week
        # has a cost snapshot but no usage snapshot. Coercing it to zero
        # published `0.0%` for a week nothing measured, which reads as a real
        # zero-usage week. Same defect as the rate below, same treatment.
        used_pct_raw = _optional_float(getattr(r, "used_pct", None))
        used_pct = None if used_pct_raw is None else used_pct_raw / 100.0
        # `WeeklyPeriodRow.dollar_per_pct` is `float | None` — it is `None`
        # whenever the week has no usage percentage to divide by. Coercing it
        # to zero here published `$0.000` for a rate nothing measured, which
        # is the same fabrication #620 S1 D5 removed on the current-week and
        # trend panels. Pre-existing rather than introduced by D5, and swept
        # with them because it is the same defect on the same surface.
        dpp = _optional_float(getattr(r, "dollar_per_pct", None))
        # Per-week top_projects: WeeklyPeriodRow doesn't carry a
        # per-project rollup, but `week_start_at` / `week_end_at` give us
        # an exact range — aggregate session_entries once per week so the
        # Recap template's `weeks[i].top_projects` table is meaningful.
        # 8 queries per share render is the perf trade; cached.
        week_end_at = getattr(r, "week_end_at", "") or ""
        top_projects: list[tuple[str, float]] = []
        try:
            ws_dt = parse_iso_datetime(wsa, "week_start_at") if isinstance(wsa, str) and wsa else None
            we_dt = parse_iso_datetime(week_end_at, "week_end_at") if isinstance(week_end_at, str) and week_end_at else None
        except ValueError:
            ws_dt = we_dt = None
        if ws_dt is not None and we_dt is not None:
            top_projects = sys.modules["cctally"]._share_top_projects_for_range(ws_dt, we_dt)
        # Per-week × per-model breakdown (issue #33 cross-tab Detail).
        models_list = getattr(r, "models", None) or []
        models = {
            (m.get("model") or "(unknown)"): float(m.get("cost_usd", 0.0) or 0.0)
            for m in models_list
        }
        weeks.append({
            "start_date":     start_date,
            "cost_usd":       cost,
            "pct_used":       used_pct,
            "dollar_per_pct": dpp,
            "top_projects":   top_projects,
            "models":         models,
        })
    if not weeks:
        weeks = [_share_empty_week_stub()]
    return {"weeks": weeks, "current_week_index": current_idx}


def _build_current_week_share_panel_data(options: dict,
                                          snap: "DataSnapshot | None") -> dict:
    """Current-week panel_data — KPI strip + daily progression + top projects.

    Synthesized from `DataSnapshot.current_week` + `daily_panel` (no 1:1
    CLI counterpart, per spec §9.5). `daily_progression` clips the daily
    panel to the current subscription week.
    """
    cw = getattr(snap, "current_week", None) if snap else None
    daily = list(getattr(snap, "daily_panel", None) or []) if snap else []
    if cw is None:
        # Empty-shape fallback — Recap builder renders "no data" gracefully.
        return {
            "kpi_cost_usd":       0.0,
            "kpi_pct_used":       0.0,
            # With no current week at all there is no rate to report, so
            # this is withheld for the same reason as the populated path.
            "kpi_dollar_per_pct": None,
            "kpi_days_remaining": 0.0,
            "daily_progression":  [],
            "top_projects":       [],
            "week_start_date":    _share_now_utc().strftime("%Y-%m-%d"),
            "display_tz":         options.get("display_tz", "Etc/UTC"),
        }
    week_start = getattr(cw, "week_start_at", None)
    week_end = getattr(cw, "week_end_at", None)
    week_start_date = (
        week_start.strftime("%Y-%m-%d") if isinstance(week_start, dt.datetime)
        else _share_now_utc().strftime("%Y-%m-%d")
    )
    # Days remaining = hours_to_reset / 24
    days_remaining = 0.0
    if isinstance(week_end, dt.datetime):
        remaining = (week_end - _share_now_utc()).total_seconds() / 86400.0
        days_remaining = max(0.0, remaining)
    used_pct = float(getattr(cw, "used_pct", 0.0) or 0.0) / 100.0
    progression: list[dict] = []
    if isinstance(week_start, dt.datetime):
        ws_date = week_start.date()
        # daily_panel is newest-first; iterate reversed so progression is
        # oldest→newest, matching the Recap template's progression[-1] =
        # today contract and the chart's left→right time axis.
        for r in reversed(daily):
            try:
                d = dt.date.fromisoformat(getattr(r, "date", "") or "")
            except ValueError:
                continue
            if d >= ws_date:
                progression.append({
                    "date":     d.isoformat(),
                    "cost_usd": float(getattr(r, "cost_usd", 0.0) or 0.0),
                })
    # Current-week top_projects: aggregate from `[week_start, now]`.
    # `cw.week_end_at` is the reset instant; using `now` keeps the rollup
    # symmetric with the panel's "spent this week" KPI (week-to-date).
    top_projects: list[tuple[str, float]] = []
    if isinstance(week_start, dt.datetime):
        top_projects = sys.modules["cctally"]._share_top_projects_for_range(
            week_start, _share_now_utc(),
        )
    return {
        "kpi_cost_usd":       float(getattr(cw, "spent_usd", 0.0) or 0.0),
        "kpi_pct_used":       used_pct,
        # #620 S1 D5: `TuiCurrentWeek.dollars_per_percent` is `float | None`,
        # and `float(... or 0.0)` turned both a missing attribute and an
        # explicit None into $0.00 — the fabrication D5 removes, restored one
        # layer below the fix. A withheld rate stays withheld; the template
        # renders it as `n/a`.
        "kpi_dollar_per_pct": _optional_float(
            getattr(cw, "dollars_per_percent", None)),
        "kpi_days_remaining": days_remaining,
        "daily_progression":  progression,
        "top_projects":       top_projects,
        "week_start_date":    week_start_date,
        "display_tz":         options.get("display_tz", "Etc/UTC"),
    }


def _build_claude_account_week_share_panel_data(options: dict, child, *,
                                                as_of: "dt.datetime") -> dict:
    """One focused Claude account's current-week panel_data (#960).

    One fold of the account's own entries from its effective cycle start to
    ``as_of``, the served snapshot's build instant, prices the spend, the rate,
    every day and every project, so the artifact agrees with itself; ``child``
    supplies the percentage and the bounds. Nothing falls back to the merged
    rows or to the empty shape: a read that cannot answer for this account
    raises.
    """
    import _cctally_cache
    import _cctally_core
    import _cctally_read_model_serving as serving
    cw = child.current_week
    zone = _resolve_tz(options.get("display_tz"), fallback=dt.timezone.utc)

    def refuse_refill(conn) -> None:
        # In the fold's own read transaction: a refill that started after
        # `refuse_rebuilding` answered would leave a partial, consistent week.
        if "claude" in serving.rebuilding_providers(conn):
            raise serving.SourceRebuilding(("claude",))

    def fold(entries) -> tuple:
        days: "dict[dt.date, list[float]]" = {}
        projects: "dict[str, list[float]]" = {}
        for entry in entries:
            cost = _share_entry_cost(entry)
            days.setdefault(
                entry.timestamp.astimezone(zone).date(), []).append(cost)
            projects.setdefault(
                entry.project_path or "(unknown)", []).append(cost)
        return (
            {day: stable_sum(costs) for day, costs in days.items()},
            {path: stable_sum(costs) for path, costs in projects.items()})

    try:
        days, projects = sys.modules[
            "_cctally_dashboard"].get_claude_session_entries(
                cw.week_start_at, as_of, skip_sync=True,
                account_key=child.account_key, consume=fold,
                guard=refuse_refill)
    except (_cctally_core.StoreUnavailable, sqlite3.Error,
            _cctally_cache.AccountAttributionUnavailable) as exc:
        raise ValueError("source capability unavailable") from exc

    first_day = cw.week_start_at.astimezone(zone).date()
    span = (as_of.astimezone(zone).date() - first_day).days
    progression = [
        {"date": day.isoformat(), "cost_usd": days.get(day, 0.0)}
        for day in (first_day + dt.timedelta(days=i) for i in range(span + 1))
    ]
    spent = stable_sum(days.values())
    used_pct = cw.used_pct
    remaining = (cw.week_end_at - _share_now_utc()).total_seconds() / 86400.0
    return {
        "kpi_cost_usd":       spent,
        "kpi_pct_used":       used_pct / 100.0,
        # The card's own divisor (#661 S2 section 3.4).
        "kpi_dollar_per_pct": (
            spent / (corrected_percent_point(used_pct) or used_pct)
            if used_pct > 0 else None),
        "kpi_days_remaining": max(0.0, remaining),
        "daily_progression":  progression,
        "top_projects":       _share_ranked_projects(projects),
        "week_start_date":    first_day.isoformat(),
        "display_tz":         options.get("display_tz", "Etc/UTC"),
        "period_start_at":    cw.week_start_at,
        "period_end_at":      cw.week_end_at,
    }


def _build_trend_share_panel_data(options: dict,
                                   snap: "DataSnapshot | None") -> dict:
    """Trend panel_data — 8 weeks of $/% + 3-week delta KPI.

    Reuses `DataSnapshot.trend` (TuiTrendRow list, already 8 rows).
    """
    trend = list(getattr(snap, "trend", None) or []) if snap else []
    weeks: list[dict] = []
    for r in trend:
        wsa = getattr(r, "week_start_at", None)
        start_date = (
            wsa.strftime("%Y-%m-%d") if isinstance(wsa, dt.datetime)
            else (str(wsa)[:10] if wsa else "")
        )
        # `TuiTrendRow.used_pct` is `float | None` (phantom weeks — a cost
        # snapshot with no usage snapshot). See the weekly builder above.
        used_pct_raw = _optional_float(getattr(r, "used_pct", None))
        used_pct = None if used_pct_raw is None else used_pct_raw / 100.0
        # #620 S1 D5, as above. Here the fabricated zero propagated further
        # than the KPI: `cost_usd` is derived from the rate, so a zeroed rate
        # also published a zero weekly cost for a week whose cost is unknown.
        dpp = _optional_float(getattr(r, "dollars_per_percent", None))
        weeks.append({
            "start_date":     start_date,
            # A rate times a percentage is a cost only when both are known.
            # With `used_pct` coerced to zero, a week with a real rate and no
            # measured percentage published a $0.00 cost.
            "cost_usd":       (
                None if (dpp is None or used_pct is None)
                else dpp * (used_pct * 100.0)
            ),  # ≈ row total
            "pct_used":       used_pct,
            "dollar_per_pct": dpp,
        })
    # Compute 3-week delta: compare last row vs row-4-from-end.
    # A delta between two weeks is a fact only when both weeks are known.
    # The previous default published `0.0`, which states "no change" — the
    # same fabrication as a zeroed rate, one aggregate up (#620 S1 D5).
    delta: dict = {"dpp_change_pct": None, "cost_change_usd": None}
    if len(weeks) >= 4:
        cur = weeks[-1]
        ref = weeks[-4]
        if ref["dollar_per_pct"] and cur["dollar_per_pct"] is not None:
            delta["dpp_change_pct"] = (
                (cur["dollar_per_pct"] - ref["dollar_per_pct"]) / ref["dollar_per_pct"]
            )
        # A delta between two costs is only a fact when both are known.
        if cur["cost_usd"] is not None and ref["cost_usd"] is not None:
            delta["cost_change_usd"] = cur["cost_usd"] - ref["cost_usd"]
    return {"weeks": weeks, "delta_3_weeks": delta}


def _build_daily_share_panel_data(options: dict,
                                   snap: "DataSnapshot | None") -> dict:
    """Daily panel_data — last 7 days with top model per day + top projects.

    Reuses `DataSnapshot.daily_panel` (DailyPanelRow list, 30 rows in
    full); clips to the most recent 7 for the Recap.
    """
    daily = list(getattr(snap, "daily_panel", None) or []) if snap else []
    # daily_panel is newest-first (today at index 0); take the most recent
    # 7 and reverse to oldest→newest so the Recap template's days[-1]
    # anchor lands on today.
    last_7 = list(reversed(daily[:7]))
    total = stable_sum(float(getattr(r, "cost_usd", 0.0) or 0.0) for r in last_7) or 1.0
    days: list[dict] = []
    for r in last_7:
        cost = float(getattr(r, "cost_usd", 0.0) or 0.0)
        models = getattr(r, "models", None) or []
        top_model = (models[0].get("model") if models else None) or "—"
        days.append({
            "date":          getattr(r, "date", "") or "",
            "cost_usd":      cost,
            "pct_of_period": cost / total,
            "top_model":     top_model,
        })
    # `days[*].date` is bucketed in display_tz by `_dashboard_build_daily_panel`,
    # so the query window must use display-tz midnights too — otherwise entries
    # near midnight (up to ±UTC-offset hours) get queried under the wrong UTC
    # day and either spill into Other or vanish from cross-tab cells while
    # still counted in the row total.
    display_tz_name = options.get("display_tz", "Etc/UTC")
    try:
        _range_tz = ZoneInfo(display_tz_name) if display_tz_name else dt.timezone.utc
    except Exception:
        _range_tz = dt.timezone.utc
    # Daily top_projects: aggregate over the 7-day window. Derive the
    # range from the dates rendered above so the rollup covers exactly
    # what the panel shows (rather than re-deriving "7 days ago" from
    # now and potentially clipping the oldest bucket).
    # The same window bounds the per-day cross-tab (issue #33). Both reads stay
    # outside the date guard, which would swallow their refusal.
    top_projects: list[tuple[str, float]] = []
    per_day_per_project: dict[str, dict[str, float]] = {}
    window = None
    if days:
        try:
            first_date = dt.date.fromisoformat(days[0]["date"])
            last_date = dt.date.fromisoformat(days[-1]["date"])
            range_start = dt.datetime(
                first_date.year, first_date.month, first_date.day,
                tzinfo=_range_tz,
            )
            # Include the last day in full — end-exclusive boundary at
            # the start of the next display-tz day.
            window = range_start, dt.datetime(
                last_date.year, last_date.month, last_date.day,
                tzinfo=_range_tz,
            ) + dt.timedelta(days=1)
        except (ValueError, KeyError):
            pass
    if window is not None:
        c = sys.modules["cctally"]
        top_projects = c._share_top_projects_for_range(*window)
        per_day_per_project = c._share_per_day_per_project_for_range(
            *window, display_tz=display_tz_name)
    for d in days:
        d["projects"] = per_day_per_project.get(d["date"], {})
    return {"days": days, "top_projects": top_projects}


def _build_monthly_share_panel_data(options: dict,
                                     snap: "DataSnapshot | None") -> dict:
    """Monthly panel_data — last 12 months + top projects.

    Reuses `DataSnapshot.monthly_periods` (MonthlyPeriodRow list).
    `used_pct` isn't stored on MonthlyPeriodRow (monthly aggregates
    don't carry a subscription-quota %), so it surfaces as 0.0.
    """
    rows = list(getattr(snap, "monthly_periods", None) or []) if snap else []
    # monthly_periods is newest-first (see _dashboard_build_monthly_periods).
    # Reverse to oldest→newest — the Recap template reads months[0] as the
    # period-start anchor and months[-1] as the most recent month.
    rows = list(reversed(rows))
    months: list[dict] = []
    for r in rows:
        models_list = getattr(r, "models", None) or []
        top_model = (models_list[0].get("model") if models_list else None) or "—"
        # Per-month × per-model breakdown (issue #33 cross-tab Detail).
        models = {
            (m.get("model") or "(unknown)"): float(m.get("cost_usd", 0.0) or 0.0)
            for m in models_list
        }
        months.append({
            "month":     getattr(r, "label", "") or "",  # "YYYY-MM"
            "cost_usd":  float(getattr(r, "cost_usd", 0.0) or 0.0),
            "pct_used":  0.0,
            "top_model": top_model,
            "models":    models,
        })
    # Monthly top_projects: aggregate across the entire 12-month window.
    # Range = [first day of oldest month, last day of newest month + 1].
    top_projects: list[tuple[str, float]] = []
    window = None
    if months:
        try:
            oldest_year, oldest_month = months[0]["month"].split("-")
            newest_year, newest_month = months[-1]["month"].split("-")
            range_start = dt.datetime(
                int(oldest_year), int(oldest_month), 1,
                tzinfo=dt.timezone.utc,
            )
            # End-exclusive: first day of the month AFTER the newest one.
            ny, nm = int(newest_year), int(newest_month) + 1
            if nm == 13:
                ny += 1
                nm = 1
            window = range_start, dt.datetime(ny, nm, 1, tzinfo=dt.timezone.utc)
        except (ValueError, KeyError):
            pass
    if window is not None:    # outside the guard: it would swallow a refusal
        top_projects = sys.modules["cctally"]._share_top_projects_for_range(*window)
    return {"months": months, "top_projects": top_projects}


def _build_forecast_share_panel_data(options: dict,
                                      snap: "DataSnapshot | None", *,
                                      account_week=None) -> dict:
    """Forecast panel_data — projection + per-day budgets + days-to-ceiling.

    Reuses ``DataSnapshot.forecast`` (ForecastOutput) and, when populated
    by the sync thread, ``DataSnapshot.forecast_view`` (the kernel
    wrapper from issue #57) for the (100, 90) budget pair.

    ``projected_end_pct`` is the kernel's SELECTED projection (#661 S2 spec
    section 3.3) rather than a sixth re-derivation of it, and the curve and
    the ceiling distances are measured from the same ceiling-corrected base
    the kernel used. This function previously paired a RAW ``inputs.p_now``
    with the corrected ``r_avg`` the kernel publishes and described that as
    "the same arithmetic ``snapshot_to_envelope`` does", which stopped being
    true the moment the correction landed.

    Every one of those quantities is withheld at a right-censored reading and
    on a week with no observed usage, because each is derived from a meter
    that supplies no point estimate.
    """
    if account_week is not None:
        fc_view = account_week.forecast_view
        if account_week.forecast_failed or fc_view is None or fc_view.output is None:
            raise ValueError("source capability unavailable")
        fc = fc_view.output
    else:
        fc = getattr(snap, "forecast", None) if snap else None
        fc_view = getattr(snap, "forecast_view", None) if snap else None
    if fc is None:
        return {
            "projected_end_pct":  None,
            # With no forecast at all there is no rate, so neither ceiling has
            # a distance — the same withholding the populated path performs.
            "days_to_100pct":     None,
            "days_to_90pct":      None,
            "daily_budgets": {
                "avg": 0.0, "recent_24h": 0.0,
                "until_90pct": 0.0, "until_100pct": 0.0,
            },
            "projection_curve": [],
            "confidence":       "LOW CONF",
        }
    from _lib_forecast import projection_base

    inputs = getattr(fc, "inputs", None)
    # The CEILING-CORRECTED base, through the one named resolver. `None` at a
    # right-censored reading, where there is no point estimate at all.
    base = projection_base(inputs) if inputs is not None else None
    p_now = None if base is None else float(base)
    remaining_hours = float(
        getattr(inputs, "remaining_hours", 0.0) or 0.0
    ) if inputs else 0.0
    confidence = getattr(inputs, "confidence", "ok") if inputs else "ok"
    r_avg_raw = getattr(fc, "r_avg", None)
    r_avg = None if r_avg_raw is None else float(r_avg_raw)
    r_recent_raw = getattr(fc, "r_recent", None)
    r_recent = _optional_float(r_recent_raw)
    if r_recent is None and account_week is None:
        r_recent = r_avg  # legacy unqualified artifact
    # End-of-week projected % — the kernel's selected value, expressed as the
    # fraction this panel's contract carries. `None` when the kernel withheld
    # it, which the templates render as `n/a` rather than as `0.0%`.
    selected = getattr(fc, "week_avg_projection_pct", None)
    projected_end_pct = None if selected is None else float(selected) / 100.0
    # Days to ceilings (simple inverse: hours-to-target / 24).
    # The three exit conditions are different facts and must not share a
    # value. `p_now >= target_pct` means the target is already reached, and
    # zero days to it is true. `r_avg <= 0` means no rate was observed, so the
    # target is not reachable on any timeline this data describes. A withheld
    # base or rate means the meter supplies no distance at all.
    #
    # #661 S2 §3.1 changed which of these fires in the no-usage state. Before
    # the ceiling correction both `p_now == 0` and `r_avg == 0` held there,
    # and the shared `0.0` rendered `Days->90% 0.0`, stating the opposite of
    # the truth. The corrected point of a displayed 0 is 0.25, so NEITHER
    # holds now: the distance is a real, finite, very large number. Bounding
    # it is a PRESENTATION decision and is made in `_optional_days`, so this
    # function keeps publishing the exact figure.
    def _days_to_ceiling(target_pct: float) -> "float | None":
        if p_now is None or r_avg is None:
            return None
        if p_now >= target_pct:
            return 0.0
        if r_avg <= 0:
            return None
        hours = (target_pct - p_now) / r_avg
        return max(0.0, hours / 24.0)
    days_to_100 = _days_to_ceiling(100.0)
    days_to_90 = _days_to_ceiling(90.0)
    # Daily budgets — prefer ForecastView's pre-routed pair (issue #57)
    # when available; otherwise replay the legacy ``fc.budgets`` scan
    # inline so positionally-constructed fixture snapshots still work.
    # Unknown until a branch below supplies one. A ceiling budget that no
    # `BudgetRow` describes is not a $0.00/day budget.
    budgets: dict = {"avg": None, "recent_24h": None,
                     "until_90pct": None, "until_100pct": None}
    # #620 S1 D5: no `or 0.0` on either branch. `ForecastView.budget_*_per_day_usd`
    # and `BudgetRow.dollars_per_day` are both `None` whenever the rate is
    # withheld, and coercing them republished $0.00 on exactly the surface
    # whose message is that nothing was measured.
    if fc_view is not None:
        budgets["until_100pct"] = _optional_float(
            getattr(fc_view, "budget_100_per_day_usd", None))
        budgets["until_90pct"] = _optional_float(
            getattr(fc_view, "budget_90_per_day_usd", None))
    else:
        for b in getattr(fc, "budgets", None) or []:
            tp = getattr(b, "target_percent", None)
            dpd = _optional_float(getattr(b, "dollars_per_day", None))
            if tp == 100:
                budgets["until_100pct"] = dpd
            elif tp == 90:
                budgets["until_90pct"] = dpd
    # avg / recent_24h: derive from dollars-per-percent × r_avg/r_recent.
    # #620 S1 D5: the `or 0.0` fabrication is REMOVED rather than moved. With
    # no observed usage there is no rate, so a dollars-per-day figure derived
    # from it is unavailable; substituting zero here would restore the same
    # defect one layer below the fix.
    _raw_dpp = getattr(inputs, "dollars_per_percent", None) if inputs else None
    dpp = None if _raw_dpp is None else float(_raw_dpp)
    budgets["avg"] = (None if dpp is None or r_avg is None
                      else dpp * r_avg * 24.0)
    budgets["recent_24h"] = (None if dpp is None or r_recent is None
                             else dpp * r_recent * 24.0)
    # Projection curve — 7-day forward, using r_avg from the corrected base.
    # Empty when either is withheld: a curve drawn from a censored reading is
    # the same fabrication the scalar above refuses.
    scoped = {}
    if account_week is not None:
        # A seven-day meter extrapolation starts at the build instant. It
        # need not end at reset, or agree with a calibrated reset estimate.
        c = sys.modules["cctally"]
        zone = ZoneInfo(options["display_tz"])
        today = inputs.now_utc.astimezone(zone).date()
        scoped["account_forecast"] = {
            "reading": inputs.p_now, "spent": inputs.spent_usd,
            "basis": fc.projection_basis, "cause": fc.projection_code,
            "verdict": fc_view.dashboard_verdict,
            "recent": fc_view.recent_24h_projection_pct,
            "missing_prior": inputs.p_24h_ago is None and not fc.right_censored,
            "missing_elapsed": inputs.elapsed_hours <= 0 and not fc.right_censored,
            "missing_dollar_rate": dpp is None,
            "reset": c.format_display_dt(inputs.week_end_at, zone, fmt="%Y-%m-%d %H:%M"),
            "low_confidence": c._cctally_forecast._forecast_confidence_wording(
                fc_view.low_confidence_reasons) if fc_view.low_confidence else None,
            "start": inputs.week_start_at, "end": inputs.week_end_at,
        }
    else:
        today = _share_now_utc().date()
    projection_curve: list[dict] = []
    if p_now is not None and r_avg is not None:
        for i in range(7):
            d = today + dt.timedelta(days=i)
            pct = (p_now + r_avg * (i * 24.0)) / 100.0
            projection_curve.append({
                "date":               d.isoformat(),
                "projected_pct_used": pct,
            })
    return {
        **scoped,
        "projected_end_pct":  projected_end_pct,
        "days_to_100pct":     days_to_100,
        "days_to_90pct":      days_to_90,
        "daily_budgets":      budgets,
        "projection_curve":   projection_curve,
        "confidence":         confidence,
    }


def _build_blocks_share_panel_data(options: dict,
                                    snap: "DataSnapshot | None") -> dict:
    """Blocks panel_data — current 5h block KPI + 8 recent blocks + top projects.

    Reuses `DataSnapshot.blocks_panel` (BlocksPanelRow list). Current
    block is the row with `is_active=True`; recent_blocks are the last 8.
    """
    rows = list(getattr(snap, "blocks_panel", None) or []) if snap else []
    current = next((r for r in rows if getattr(r, "is_active", False)), None)
    cb: dict = {}
    if current is not None:
        cb = {
            "start_at":     _share_iso(getattr(current, "start_at", None)) or "",
            "end_at":       _share_iso(getattr(current, "end_at", None)) or "",
            "cost_usd":     float(getattr(current, "cost_usd", 0.0) or 0.0),
            "pct_used":     0.0,  # BlocksPanelRow doesn't carry a %
            "tokens_total": 0,    # BlocksPanelRow drops token counts
        }
    # blocks_panel is newest-first (see _dashboard_build_blocks_panel:
    # `rows.sort(key=lambda r: r.start_at, reverse=True)`). Take the most
    # recent 8 blocks and reverse to oldest→newest so the template's chart
    # (uses enumerate(recent) for x-position) plots left→right time order.
    recent: list[dict] = []
    for r in list(reversed(rows[:8])):
        recent.append({
            "start_at": _share_iso(getattr(r, "start_at", None)) or "",
            "cost_usd": float(getattr(r, "cost_usd", 0.0) or 0.0),
        })
    # Blocks top_projects: aggregate across the window covered by
    # `recent_blocks` (the oldest block's start through the most recent
    # block's end — also the active block, if any). Mirrors what the
    # panel actually shows the user.
    top_projects: list[tuple[str, float]] = []
    window = None
    if recent:
        try:
            range_start = parse_iso_datetime(
                recent[0]["start_at"], "blocks.recent_blocks[0].start_at",
            )
            # Pick the end of the latest block. `recent` is oldest→newest
            # after the slice/reverse, so `recent[-1]` is the most recent.
            # Each block is 5 hours long; if `current_block` has an
            # explicit `end_at`, prefer that since it may be the active
            # block whose end_at lives in the future.
            if cb.get("end_at"):
                range_end = parse_iso_datetime(
                    cb["end_at"], "blocks.current_block.end_at",
                )
            else:
                range_end = parse_iso_datetime(
                    recent[-1]["start_at"], "blocks.recent_blocks[-1].start_at",
                ) + dt.timedelta(hours=5)
            window = range_start, range_end
        except (ValueError, KeyError):
            pass
    if window is not None:    # outside the guard: it would swallow a refusal
        top_projects = sys.modules["cctally"]._share_top_projects_for_range(*window)
    # Per-block × per-project breakdown (issue #33 cross-tab Detail).
    per_block_per_project = sys.modules["cctally"]._share_per_block_per_project(recent)
    for r in recent:
        r["projects"] = per_block_per_project.get(r["start_at"], {})
    return {
        "current_block": cb,
        "recent_blocks": recent,
        "top_projects":  top_projects,
        "cost_note":     _share_blocks_cost_note(rows[:8]),
    }


def _build_sessions_share_panel_data(options: dict,
                                      snap: "DataSnapshot | None") -> dict:
    """Sessions panel_data — top N sessions table.

    Reuses `DataSnapshot.sessions` (TuiSessionRow list). Truncated to
    `options.top_n` (default 15) by upstream cap before the Recap builder
    runs its own slice.
    """
    rows = list(getattr(snap, "sessions", None) or []) if snap else []
    top_n = options.get("top_n", 15)
    try:
        top_n_int = max(1, int(top_n))
    except (TypeError, ValueError):
        top_n_int = 15
    sessions: list[dict] = []
    for r in rows[:top_n_int]:
        sessions.append({
            "session_id":   getattr(r, "session_id", "") or "",
            "project_path": getattr(r, "project_label", "") or "",
            "cost_usd":     float(getattr(r, "cost_usd", 0.0) or 0.0),
            "started_at":   _share_iso(getattr(r, "started_at", None)) or "",
            "model":        getattr(r, "model_primary", "") or "",
        })
    return {"sessions": sessions}


def _build_projects_share_panel_data(options: dict,
                                      snap: "DataSnapshot | None") -> dict:
    """Projects panel_data — per-project rollup over a selectable window.

    Reuses ``DataSnapshot.projects_envelope`` already populated by the
    sync thread, so the share artifact matches what the dashboard panel
    is showing. ``options.windowWeeks`` (spec §5.4 + §7.3) selects the
    aggregation window:

      - ``windowWeeks=1`` (default): current_week only (PANEL share flow).
      - ``windowWeeks ∈ {4, 8, 12}``: sum across the trend window
        (MODAL share flow — supplies its active window pill).

    Output shape (consumed by `_build_projects_recap` / `_visual` /
    `_detail` builders below — see bin/_lib_share_templates.py):

      {
        "rows": [
          {
            "key":            "<disambiguated display_key>",
            "bucket_path":    "<absolute path>",
            "cost_usd":       <float>,
            "attributed_pct": <float | None>,
            "sessions_count": <int>,
          },
          ...                                       # desc by cost
        ],
        "total_cost_usd": <float>,
        "period_start":   <dt.datetime UTC>,
        "period_end":     <dt.datetime UTC>,
        "window_weeks":   <int>,
      }

    The Privacy invariant per spec §7.4 lives at the share-render gate
    (`_lib_share.render()` / `compose()`), NOT here. This panel_data
    carries REAL display_keys + bucket_paths; the preparation pass those
    entry points run over the raw snapshot rewrites them when
    ``reveal_projects=false``. (It is NOT `_scrub()`: that function is
    retained for backward compatibility and no production path calls it.)
    """
    env: dict = getattr(snap, "projects_envelope", None) or {} if snap else {}
    if not env:
        # First-tick / sub-build failure → render a minimal "no data"
        # shape. _build_project_snapshot already handles empty rows
        # downstream via "no data" title.
        now = _share_now_utc()
        return {
            "rows":           [],
            "total_cost_usd": 0.0,
            "period_start":   now - dt.timedelta(days=7),
            "period_end":     now,
            "window_weeks":   1,
        }
    weeks_back_raw = options.get("windowWeeks", 1)
    try:
        weeks_back = int(weeks_back_raw)
    except (TypeError, ValueError):
        weeks_back = 1
    if weeks_back not in {1, 4, 8, 12}:
        weeks_back = 1
    cw = env.get("current_week", {}) or {}
    trend = env.get("trend", {}) or {}

    # `effective_weeks` is the actual number of weeks of data the artifact
    # represents. For the 1-week (panel) path it's always 1. For multi-week
    # (modal) the trend envelope may carry fewer weeks than requested on
    # thin-history dashboards (fresh installs, post-rebuild), so clamp to
    # whatever history exists — otherwise the share artifact would label
    # itself "Last 12 weeks" and render a 12-week date range while only
    # (say) 3 weeks of rows were aggregated. The period bounds and the
    # `window_weeks` returned downstream both ride on `effective_weeks`.
    rows: list[dict]
    if weeks_back == 1:
        effective_weeks = 1
        rows = [
            {
                "key":            r["key"],
                "bucket_path":    r["bucket_path"],
                "cost_usd":       float(r["cost_usd"]),
                "attributed_pct": r.get("attributed_pct"),
                "sessions_count": int(r.get("sessions_count", 0) or 0),
            }
            for r in (cw.get("rows") or [])
        ]
        total_cost = float(cw.get("total_cost_usd", 0.0) or 0.0)
    else:
        # Multi-week: sum across the trailing `weeks_back` slices of
        # trend.projects[i].weekly_cost. attributed_pct sums each
        # project's weekly_pct (None when no week has a snapshot).
        n_weeks = len(trend.get("weeks") or [])
        # The trend window is already clamped to <= 12; we take the
        # trailing `weeks_back` slices.
        take = min(weeks_back, n_weeks)
        # On a brand-new dashboard with zero trend weeks, fall back to a
        # single-week (current_week) period so the artifact's labelling
        # still names a real range instead of "Last 0 weeks".
        effective_weeks = max(1, take)
        rows = []
        # #862 F4 (§4.2 item 1, §5.3a): the multi-week total is a former
        # left fold over the rounded project rows; on the share route
        # (exact money, `_EXACT_MONEY_ROUTES`) it is their exact sum rounded
        # once.
        import _lib_exact_sum
        running_total = _lib_exact_sum.money_zero()
        for tp in trend.get("projects") or []:
            wc = (tp.get("weekly_cost") or [])[-take:]
            wp = (tp.get("weekly_pct") or [])[-take:]
            ws = (tp.get("sessions_per_week") or [])[-take:]
            cost = float(stable_sum(wc))
            running_total = _lib_exact_sum.money_add(running_total, cost)
            valid_pct = [float(p) for p in wp if p is not None]
            attributed = stable_sum(valid_pct) if valid_pct else None
            # Sum per-week distinct session counts. Slight over-count when a
            # single session spans a week boundary; the envelope's per-week
            # bucketing has no session-id sets to union, so this is the
            # cheapest reasonable approximation and matches the modal's
            # client-side derivation (envelope.ts → ProjectsModal.tsx).
            rows.append({
                "key":            tp["key"],
                "bucket_path":    tp["bucket_path"],
                "cost_usd":       cost,
                "attributed_pct": attributed,
                # Integer session counts — bare sum() is exact (NOT a
                # stable_sum float-output site; see test_stable_sum_chokepoint).
                "sessions_count": int(sum(ws)),
            })
        rows.sort(key=lambda r: (-r["cost_usd"], r["key"]))
        total_cost = _lib_exact_sum.money_value(running_total)

    # Compute window bounds from the *effective* span — see the
    # `effective_weeks` note above. The rows in this panel_data are
    # week-to-date (current_week.rows are aggregated through "now"; the
    # multi-week branch sums weekly_cost slices, with the trailing slice
    # also week-to-date), so clip `period_end` to min(reset_at, now).
    # Without the clip a mid-week export advertises a future reset date
    # in the rendered period/frontmatter and disagrees with the live
    # dashboard's "spent this week" KPI, which is symmetrically clipped
    # by `_build_current_week_share_panel_data`'s use of `now`.
    cw_start_iso = cw.get("week_start_at") or _share_now_utc_iso()
    cw_start = parse_iso_datetime(cw_start_iso, "projects.cw_start")
    week_end = cw_start + dt.timedelta(days=7)
    now = _share_now_utc()
    period_end = week_end if week_end <= now else now
    # #750 S4 §4.7: the period start comes from the SELECTED INTERVAL
    # IDENTITIES, not from `cw_start - 7 * (effective_weeks - 1)`. A credited
    # week adds a billing cycle without adding seven calendar days, so the
    # seven-day arithmetic advertises a period WIDER than the data the
    # artifact aggregated the moment one is inside the window. The instants
    # come from `projects.trend.weeks[].week_start_at` (§2.2). The old
    # arithmetic remains the fallback for an envelope that predates the
    # field, where it is still the best available answer.
    _selected_starts = [
        w.get("week_start_at") for w in (trend.get("weeks") or [])
        if isinstance(w, dict) and w.get("week_start_at")
    ][-effective_weeks:]
    period_start = None
    if _selected_starts:
        try:
            period_start = parse_iso_datetime(
                _selected_starts[0], "projects.trend.week_start_at",
            )
        except (TypeError, ValueError):
            period_start = None
    if period_start is None:
        period_start = cw_start - dt.timedelta(days=7 * (effective_weeks - 1))

    return {
        "rows":           rows,
        "total_cost_usd": total_cost,
        "period_start":   period_start,
        "period_end":     period_end,
        "window_weeks":   effective_weeks,
    }


# ---- share endpoints (spec §5.1) ----------------------------------
#
# GET  /api/share/templates?panel=<id> → list Recap/Visual/Detail
#      templates registered in _lib_share_templates for that panel.
# POST /api/share/render               → render one panel-section to
#      body via the kernel; returns {body, content_type, snapshot}
#      with kernel_version + data_digest for v2 composer drift checks.
#
# The template registry is late-imported per-request to keep dashboard
# startup cheap — matches cmd_tui's `rich` lazy-import pattern. Same
# late-load applies to the kernel (`_lib_share`) via `_share_load_lib`.
# GET is unauthenticated (idempotent read). POST gates on
# `_check_origin_csrf` (same convention as /api/sync, /api/settings).

def _share_load_templates_module_impl(handler):
    """Late-load the share-templates registry, cached in sys.modules.

    Keeps dashboard startup zero-cost — the registry only imports when
    the first share request arrives. Subsequent requests reuse the
    sys.modules entry; matches the `_share_load_lib` convention so
    ShareTemplate identity stays stable across calls.
    """
    cached = sys.modules.get("_lib_share_templates")
    if cached is not None:
        return cached
    import importlib.util as _ilu
    p = pathlib.Path(__file__).resolve().parent / "_lib_share_templates.py"
    spec = _ilu.spec_from_file_location("_lib_share_templates", p)
    mod = _ilu.module_from_spec(spec)
    sys.modules["_lib_share_templates"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_lib_share_templates", None)
        raise
    return mod


def _share_source_selection(req: dict) -> tuple[str, bool]:
    """Resolve S4's optional source field without changing legacy requests."""
    explicit = "source" in req
    source = req.get("source", "claude")
    if source not in ("claude", "codex", "antigravity", "all"):
        raise ValueError("source capability unavailable")
    return source, explicit


def _share_json_bool(payload: dict, key: str, *, default: bool = False) -> bool:
    """Read a strict JSON boolean instead of applying Python truthiness."""
    value = payload.get(key, default)
    if not isinstance(value, bool):
        raise TypeError(key)
    return value


_ACCOUNT_KEY_RE = re.compile(r"[0-9a-f]{32}|unattributed|\*")


def _share_account_selection(req: dict) -> "str | None":
    """Resolve the optional captured account qualifier (#341 Task 4, spec §4).

    The composer captures ``(source, account)`` at OPEN_SHARE (client
    ``shareModal.account``) and posts the resolved account_key. A legacy request
    (no ``account`` field, or an explicit null) stays account-agnostic — today's
    byte-identical behavior. A malformed value is rejected so a bad qualifier
    can never reach the reader. The account carries into the data_digest (a focus
    change busts the composer drift check) and the response/history metadata.
    """
    if "account" not in req:
        return None
    account = req.get("account")
    if account is None:
        return None
    if not isinstance(account, str) or not _ACCOUNT_KEY_RE.fullmatch(account):
        raise ValueError("source capability unavailable")
    return account


def _share_claude_account_selection(req: Mapping, *, panel,
                                    source: str) -> "str | None":
    """Resolve the optional focused Claude account (#960).

    ``account`` names the Codex account of a flow; this names its Claude one,
    so a flow under All can carry both. Current Week and Forecast accept
    it. An absent or null value is unscoped. Every other value the server
    cannot honor is refused, because ignoring it would answer with the card
    owner's figures under another account's name.
    """
    key = req.get("claude_account")
    if key is None:
        return None
    if (panel not in ("current-week", "forecast") or source not in ("claude", "all")
            or not isinstance(key, str)
            or not re.fullmatch(r"[0-9a-f]{32}", key)):
        raise ValueError("source capability unavailable")
    return key


def _share_claude_account_week(data_snap, claude_account: str, *,
                               now_utc: "dt.datetime"):
    """The served snapshot's ``available`` child of ``claude_account`` whose
    cycle holds ``now_utc`` (#960); anything else is refused."""
    child = next(
        (c for c in getattr(data_snap, "claude_account_weeks", ())
         if c.account_key == claude_account), None)
    if (child is None or child.state != "available"
            or not (child.current_week.week_start_at <= now_utc
                    < child.current_week.week_end_at)):
        raise ValueError("source capability unavailable")
    return child


def _share_card_owner_account(data_snap, panel: str) -> "str | None":
    """The account an unfocused Claude Current Week report describes (#960).

    The owner of the card its modal shows: the merged rows would list every
    account's days and projects under that one card's spend and percentage.
    ``None`` when nothing tells the accounts apart (a store with one account
    publishes no per-account weeks) or the owner's own cycle cannot be served;
    the report is then unscoped.
    """
    if panel != "current-week":
        return None
    owner = getattr(
        getattr(data_snap, "current_week", None), "account_key", None)
    try:
        return _share_claude_account_week(
            data_snap, owner, now_utc=_share_now_utc()).account_key
    except ValueError:
        return None


def _share_account_display_label(source: str, account: "str | None",
                                 *, reveal: bool) -> "str | None":
    """The reveal-aware account label to stamp on a share artifact (#341 Task 4).

    Resolves the account's registry label + deterministic index for its provider
    (``all`` has no account selector) and routes both through the fail-closed
    kernel chokepoint ``anonymize_account_label`` — so anon-mode (the default)
    emits ``Account A/B/C`` and only an explicit reveal shows the real label.
    Returns ``None`` when no account is captured or it cannot be resolved (never
    guesses; never leaks). Emails are never consulted — only the label.
    """
    if account is None or source not in ("claude", "codex"):
        return None
    ls = _share_load_lib()
    c = sys.modules["cctally"]
    try:
        import _cctally_account
        conn = _share_stats_reader()
        try:
            reg = _cctally_account.load_accounts(conn, source)
            label = _cctally_account.display_account_label(conn, account)
        finally:
            conn.close()
    except Exception:
        return None
    index = next(
        (i for i, r in enumerate(reg) if r["account_key"] == account), -1,
    )
    return ls.anonymize_account_label(label, index, reveal=reveal)


def _source_state_for_share(data_snap, source: str):
    try:
        bundle = data_snap.source_bundle
        return bundle.sources[source]
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("source capability unavailable") from exc


def _share_codex_range_start(panel: str, now_utc: "dt.datetime",
                             custom_start: "dt.datetime | None") -> "dt.datetime":
    """Return the bounded cache range used for a non-current Codex share.

    The native source projection has no hidden live-current fallback: every
    range is derived from the requested panel period and the source builder is
    called with ``sync=False`` by construction.  Keep these spans aligned with
    the legacy dashboard builders' visible windows.
    """
    if custom_start is not None:
        return custom_start
    if panel == "daily":
        return now_utc - dt.timedelta(days=31)  # 30 rows plus boundary slack
    if panel == "monthly":
        year, month = now_utc.year, now_utc.month
        for _ in range(11):
            month -= 1
            if month == 0:
                year, month = year - 1, 12
        return dt.datetime(year, month, 1, tzinfo=dt.timezone.utc)
    if panel == "weekly":
        return now_utc - dt.timedelta(days=7 * 13)
    if panel == "blocks":
        return now_utc - dt.timedelta(days=7)
    return now_utc - dt.timedelta(days=30)


def _share_codex_state_for_period(data_snap, *, panel: str, options: dict):
    """Return the selected Codex state, rebuilding non-current requests safely.

    Dashboard snapshots intentionally contain the live/current source bundle.
    Share period overrides rebuild their legacy Claude panel fields, but using
    that unchanged bundle for Codex would mislabel current provider data as a
    past/custom export.  Rebuild only the selected Codex read model over the
    requested bounded range; its source adapters are cache/stats readers and
    use ``sync=False`` internally.  The resulting state is request-local and
    never replaces the published snapshot.
    """
    now_override, start_override, err = _share_resolve_period(panel, options)
    if err is not None:
        raise ValueError("source capability unavailable")
    if now_override is None:
        return _source_state_for_share(data_snap, "codex")

    from _cctally_dashboard_sources import (
        DashboardReadContext,
        build_codex_source_state,
        resolve_dashboard_source_semantics,
        route_private_codex_fold,
    )

    range_start = _share_codex_range_start(panel, now_override, start_override)
    config = sys.modules["cctally"].load_config()
    display_tz_name = options.get("display_tz")
    if display_tz_name == "utc":
        display_tz_name = "UTC"
    elif display_tz_name == "local" or not isinstance(display_tz_name, str):
        display_tz_name = None
    semantics = resolve_dashboard_source_semantics(
        config, display_tz_name=display_tz_name,
    )
    stats_conn = _share_stats_reader()
    try:
        cache_conn = sys.modules["_cctally_dashboard"].open_cache_query_counted()
    except BaseException:
        stats_conn.close()
        raise
    import _cctally_read_model_query as _rmq
    try:
        # #862 T12 (§5.8): the requested range and the independent seven-day
        # card population are read from the projections over one matching
        # Codex cut captured in this route's own query session (the bounded
        # cold capture when no cut matches).
        #
        # #862 FIX5 (items 5 and 8): the fold is a route fold whether or not
        # a cut matches. Its accounting carrier is route-local, its journal
        # never overlaps an owner build's, and its generation is discarded:
        # nothing the owner thread holds is checkpointed, restored,
        # published into or cleared from this request thread.
        with route_private_codex_fold(), _rmq.route_cut(
                ("codex",), conn=cache_conn):
            return build_codex_source_state(
                DashboardReadContext(
                    cache_conn=cache_conn,
                    stats_conn=stats_conn,
                    range_start=range_start,
                    now_utc=now_override,
                    display_tz_name=semantics.display_tz_name,
                    week_start_idx=semantics.week_start_idx,
                    week_start_name=semantics.week_start_name,
                    speed=semantics.speed,
                    codex_budget=semantics.codex_budget,
                    # #1108 spec §3.2: the published snapshot's read scope; a
                    # request path never discovers.
                    codex_root_scope=getattr(data_snap, "codex_root_scope", None),
                ),
                data_version=(
                    f"share:codex:{panel}:{range_start.isoformat()}:"
                    f"{now_override.isoformat()}:{semantics.codex_identity}"
                ),
            )
    finally:
        cache_conn.close()
        stats_conn.close()


def _share_resolved_display_tz(raw: object = None) -> str:
    """The concrete IANA zone a share artifact states its dates in.

    One resolution for the whole dashboard share surface (#503 S2 D7):
    the render handler injects it into `options`, the composite handler
    injects it into every composite section's options, and the Codex
    snapshot builders read it back instead of hardcoding `"UTC"` — so a
    composed document cannot carry one section labelled `(UTC)` beside
    another labelled `(Etc/UTC)`.

    `raw` is a configuration token (`local` / `utc` / IANA) or None; None
    means "read the server's config".
    """
    c = sys.modules["cctally"]
    token = raw if isinstance(raw, str) and raw else c.get_display_tz_pref(c.load_config())
    return resolve_display_tz_name(token)


def _share_parse_bucket_start(panel: str, label: object,
                              zone=None) -> "dt.datetime | None":
    """Lift a bucket label or a row timestamp into a period boundary.

    A NAIVE parse is a calendar label (`2026-05-04`, `2026-05`), so it is
    grounded at midnight in the zone the artifact is labelled with —
    grounding it in UTC and then converting it into that zone reports the
    previous day everywhere west of UTC (#503 S2 D7). An AWARE parse
    (`first_seen` / `last_activity`, which the envelope serializes with an
    explicit offset) is a real instant and keeps its own offset.
    """
    try:
        if panel == "monthly":
            parsed = dt.datetime.strptime(str(label), "%Y-%m")
        else:
            parsed = dt.datetime.fromisoformat(str(label))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=zone or dt.timezone.utc)
    return parsed


def _share_codex_period_bounds(*, state, panel: str, options: dict, rows,
                               display_tz: "str | None" = None) -> tuple:
    """The period bounds for a Codex source snapshot.

    `display_tz` is the zone the SNAPSHOT will be labelled with, and a
    bucket label is grounded at ITS midnight (#503 S2 D7). The period
    families resolve that from the panel's own value before calling
    here, and that can differ from the options-derived default —
    grounding in one zone while labelling with another states a date
    the artifact's own rows do not use. A weekly row's own `start_at` comes
    first: its label (`08-08 19:00`) is no date (#1222).
    """
    now_override, start_override, err = _share_resolve_period(panel, options)
    if err is not None:
        raise ValueError("source capability unavailable")
    end = now_override or state.last_success_at or dt.datetime.now(dt.timezone.utc)
    if end.tzinfo is None or end.utcoffset() is None:
        end = end.replace(tzinfo=dt.timezone.utc)
    end = end.astimezone(dt.timezone.utc)
    if start_override is not None:
        return start_override.astimezone(dt.timezone.utc), end
    zone = _resolve_tz(
        display_tz or _share_resolved_display_tz(options.get("display_tz")),
        fallback=dt.timezone.utc)
    starts = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        raw = (
            (row.get("start_at") if panel in ("weekly", "trend") else None)
            or row.get("first_seen") or row.get("last_activity")
            or row.get("label"))
        parsed = _share_parse_bucket_start(
            "monthly" if panel == "monthly" else "daily", raw, zone)
        if parsed is not None:
            starts.append(parsed)
    if panel == "current-week":
        starts = [
            parsed for row in rows if isinstance(row, Mapping)
            if (parsed := _share_parse_bucket_start(
                "weekly", row.get("start_at") or row.get("label"), zone)
            ) is not None
        ]
        return (max(starts) if starts else end - dt.timedelta(days=7)), end
    return (min(starts) if starts else end), end


# What the block column states when the row carries no parseable start.
_CODEX_BLOCK_LABEL_UNKNOWN = "(unknown)"


def _codex_block_label(ls, row) -> str:
    """The block-start text a Codex quota artifact states.

    `bin/_cctally_dashboard_sources.py` renders each block's `label` as
    `%H:%M %b %d` for the dashboard chip, where the compact form is the
    point and the year is context the surrounding page supplies. An
    artifact leaves cctally, so it names its year: every Claude blocks
    artifact states a full ISO instant, and this column stated the chip
    string instead (#503 S2 M5, the sixth site of the D4 class).

    The absent-`start_at` fallback does NOT reach for `label`. That field
    is only ever the yearless chip, so falling back to it re-introduced
    the exact string the fix removed — and neither D4 tripwire could see
    it, because one scans the six share-builder modules (which do not
    include `_cctally_dashboard_sources.py`, where the chip is formatted)
    and the other scans committed goldens (no golden covers this panel).
    A row with no parseable start falls back to its own `resets_at`,
    stated as a full ISO instant and labelled as a reset so the column is
    not read as a start. `(unknown)` discarded information the row still
    carried and left the block unidentifiable in the artifact; it remains
    only for a row that carries neither field (#503 S2 second review N4,
    third review).
    """
    for field, prefix in (("start_at", ""), ("resets_at", "resets ")):
        rendered = _codex_block_instant(ls, row, field)
        if rendered is not None:
            return prefix + rendered
    return _CODEX_BLOCK_LABEL_UNKNOWN


def _codex_block_instant(ls, row, field: str) -> "str | None":
    """One of the row's instants as `…Z`, or None when it has none."""
    raw = row.get(field)
    if raw:
        try:
            parsed = parse_iso_datetime(str(raw), f"codex.block.{field}")
        except ValueError:
            pass
        else:
            # NORMALIZED to UTC before formatting. `parse_iso_datetime`
            # ends with a bare `astimezone()`, so it hands back a
            # host-local datetime, and `_format_generated_at_iso` keeps
            # whatever offset it is given — the cell would otherwise read
            # `+03:00` on one machine and `Z` on another, where every
            # other blocks artifact states `…Z`.
            return ls._format_generated_at_iso(
                parsed.astimezone(dt.timezone.utc))
    return None


def _share_codex_current_week_rows(hero, rows: tuple, display_tz: str) -> tuple:
    """The weekly row a current-week export states (#1222).

    An account can hold two live weekly windows, and the row that started last
    is then not always the one its card and modal show. The hero names the
    resolved cycle. Periods end where the next one starts, except the live one,
    so at most one row holds the cycle's start. None does while the cycle has
    no spend, because a row exists only for a period with accounting; the
    export then states the cycle at zero, as the card does. A merged "All
    accounts" body has a cycle per account and no single one, so it keeps the
    last row, as does a body with no cycle.
    """
    cycle = hero.get("cycle") if "cycles" not in hero else None
    if isinstance(cycle, Mapping):
        start = parse_iso_datetime(str(cycle["start_at"]), "codex.cycle.start_at")
        for row in rows:
            if row.get("start_at") and row.get("end_at") and (
                parse_iso_datetime(str(row["start_at"]), "codex.week.start_at")
                <= start
                < parse_iso_datetime(str(row["end_at"]), "codex.week.end_at")
            ):
                return (row,)
        zone = _resolve_tz(display_tz, fallback=dt.timezone.utc)
        return ({"label": start.astimezone(zone).strftime("%m-%d %H:%M"),
                 "start_at": cycle["start_at"]},)
    return rows[-1:]


def _build_codex_source_share_snapshot(ls, *, state, panel: str,
                                       template_id: str, options: dict):
    """Adapt S4 normalized data through canonical Codex share kernels."""
    data = state.data
    if not isinstance(data, Mapping) or state.availability == "unavailable":
        raise ValueError("source capability unavailable")
    required_domain = {
        "current-week": "hero",
        "trend": "periods",
        "forecast": "quota",
        "daily": "periods",
        "monthly": "periods",
        "weekly": "periods",
        "blocks": "quota",
        "sessions": "sessions",
        "projects": "projects",
    }.get(panel)
    if required_domain is None or required_domain not in data:
        raise ValueError("source capability unavailable")
    availability = state.availability if state.availability in ("ok", "empty") else "unavailable"
    reason = "source data unavailable" if availability == "unavailable" else None
    hero = data.get("hero") if isinstance(data.get("hero"), Mapping) else {}
    if panel == "current-week":
        periods = data.get("periods")
        weekly = periods.get("weekly") if isinstance(periods, Mapping) else None
        if not isinstance(weekly, Mapping):
            raise ValueError("source capability unavailable")
        command = "codex-weekly"
        # RESOLVED, never passed through (#503 S2 review F9). The panel
        # value is a display label, and `_lib_view_models._display_tz_label`
        # returns the literal `local` for a `None` zone — so a caller that
        # omits `options["display_tz"]` would put `(local)` back into an
        # artifact, which D7 exists to prevent.
        display_tz = _share_resolved_display_tz(
            weekly.get("display_tz") or options.get("display_tz"))
        source_rows = _share_codex_current_week_rows(
            hero, tuple(weekly.get("rows", ())), display_tz)
    elif panel in ("daily", "monthly", "weekly", "trend"):
        periods = data.get("periods")
        period_key = "weekly" if panel == "trend" else panel
        panel_data = periods.get(period_key) if isinstance(periods, Mapping) else {}
        if not isinstance(panel_data, Mapping):
            raise ValueError("source capability unavailable")
        source_rows = tuple(panel_data.get("rows", ()))
        command = f"codex-{period_key}"
        # Resolved, never passed through — see the `current-week` branch.
        display_tz = _share_resolved_display_tz(
            panel_data.get("display_tz") or options.get("display_tz"))
    elif panel == "forecast":
        quota = data.get("quota")
        panel_data = quota if isinstance(quota, Mapping) else {}
        source_rows = tuple(panel_data.get("histories", ())) if isinstance(panel_data, Mapping) else ()
        start, end = _share_codex_period_bounds(
            state=state, panel="weekly", options=options, rows=source_rows,
        )
        rows = []
        for row in source_rows:
            if not isinstance(row, Mapping):
                continue
            forecast = row.get("forecast") if isinstance(row.get("forecast"), Mapping) else {}
            current = row.get("current_percent")
            # #350 spec §3.6 — "Projections blank. Actuals stay." BOTH the build
            # and the idle clock deliberately preserve `projected_percent`
            # alongside a non-ok `status`, and this site formatted it with no
            # status check at all. That was masked while a stale Codex source
            # collapsed to `unavailable` here; §3.4 keeps the source coherent, so
            # a shared forecast would otherwise publish a stale projection.
            projected = (
                forecast.get("projected_percent")
                if forecast.get("status") == "ok" else None
            )
            rows.append(ls.Row(cells={
                "limit": ls.TextCell(str(row.get("label") or "Codex quota")),
                "current": ls.TextCell("—" if current is None else f"{float(current):.1f}%"),
                "projected": ls.TextCell("—" if projected is None else f"{float(projected):.1f}%"),
            }))
        return ls.ShareSnapshot(
            cmd="codex-quota", title="Codex Quota Forecast", subtitle=None,
            period=ls.PeriodSpec(
                start=start, end=end, label=None,
                display_tz=_share_resolved_display_tz(options.get("display_tz")),
            ),
            columns=(
                ls.ColumnSpec(key="limit", label="Limit"),
                ls.ColumnSpec(key="current", label="Current", align="right"),
                ls.ColumnSpec(key="projected", label="Projected", align="right"),
            ),
            rows=tuple(rows), chart=None, totals=(),
            notes=_share_budget_notes(data), generated_at=end,
            version=sys.modules["cctally"]._share_resolve_version(),
            template_id=template_id, source="codex", source_label="Codex",
            availability=availability, availability_reason=reason,
        )
    elif panel == "sessions":
        panel_data = data.get(panel) if isinstance(data.get(panel), Mapping) else {}
        source_rows = tuple(panel_data.get("rows", ())) if isinstance(panel_data, Mapping) else ()
        command = "codex-session"
        display_tz = _share_resolved_display_tz(options.get("display_tz"))
    elif panel == "projects":
        panel_data = data.get("projects") if isinstance(data.get("projects"), Mapping) else {}
        source_rows = tuple(panel_data.get("rows", ())) if isinstance(panel_data, Mapping) else ()
        start, end = _share_codex_period_bounds(
            state=state, panel=panel, options=options, rows=source_rows,
        )
        rows = tuple(ls.Row(cells={
            "project": ls.ProjectCell(
                str(row.get("label", "Project")),
                float(row.get("cost_usd", 0.0) or 0.0),
                identity=str(row.get("key")),
            ),
            "tokens": ls.TextCell(f"{int(row.get('total_tokens', 0) or 0):,}"),
            "cost": ls.MoneyCell(float(row.get("cost_usd", 0.0) or 0.0)),
        }) for row in source_rows if isinstance(row, Mapping))
        return ls.ShareSnapshot(
            cmd="project", title="Codex Project Usage", subtitle=None,
            period=ls.PeriodSpec(
                start=start, end=end, label=None,
                display_tz=_share_resolved_display_tz(options.get("display_tz")),
            ),
            columns=(
                ls.ColumnSpec(key="project", label="Project"),
                ls.ColumnSpec(key="tokens", label="Tokens", align="right"),
                ls.ColumnSpec(key="cost", label="$ Cost", align="right"),
            ),
            rows=rows, chart=None,
            totals=(ls.Totalled(label="Total", value=f"${float(panel_data.get('total_cost_usd', 0.0) or 0.0):,.2f}"),),
            notes=(), generated_at=end, version=sys.modules["cctally"]._share_resolve_version(),
            template_id=template_id, source="codex", source_label="Codex",
            availability=availability, availability_reason=reason,
        )
    elif panel == "blocks":
        # NAMED rather than left as the chain's `else`. The three
        # `PeriodSpec` sites in this function are addressed BY ORDINAL
        # from the test suite, and an unnamed branch cannot be attributed
        # to a panel from the source, so the driver's ordinal-to-panel
        # mapping was unassertable (#503 S2 third review). Naming it also
        # turns an unrecognised panel into an error rather than silently
        # rendering it as a blocks artifact; `required_domain` above
        # already rejects every panel this chain does not list.
        quota = data.get("quota")
        panel_data = quota if isinstance(quota, Mapping) else {}
        source_rows = tuple(panel_data.get("blocks", ())) if isinstance(panel_data, Mapping) else ()
        start, end = _share_codex_period_bounds(
            state=state, panel=panel, options=options, rows=source_rows,
        )
        columns = (
            ls.ColumnSpec(key="label", label="Quota", align="left"),
            ls.ColumnSpec(key="usage", label="Usage", align="right"),
            ls.ColumnSpec(key="resets", label="Resets", align="right"),
        )
        def cells(row):
            percent = row.get("current_percent", 0.0)
            # #1074: one model's separate limit is not the account's usage.
            scope = (f" ({row.get('model_pool')} only)"
                     if row.get("model_scoped") else "")
            return {
                "label": ls.TextCell(_codex_block_label(ls, row) + scope),
                "usage": ls.TextCell(f"{float(percent or 0.0):.1f}%"),
                "resets": ls.TextCell(str(row.get("resets_at", "—"))),
            }
        rows = tuple(ls.Row(cells=cells(row)) for row in source_rows if isinstance(row, Mapping))
        return ls.ShareSnapshot(
            cmd="codex-quota", title="Codex Quota Windows", subtitle=None,
            period=ls.PeriodSpec(
                start=start, end=end, label=None,
                display_tz=_share_resolved_display_tz(options.get("display_tz")),
            ),
            columns=columns, rows=rows, chart=None,
            totals=(), notes=(), generated_at=end,
            version=sys.modules["cctally"]._share_resolve_version(),
            template_id=template_id, source="codex", source_label="Codex",
            availability=availability, availability_reason=reason,
        )
    else:
        raise ValueError(f"unsupported codex source panel: {panel}")

    start, end = _share_codex_period_bounds(
        state=state, panel=panel, options=options, rows=source_rows,
        display_tz=display_tz,
    )
    normalized_rows = tuple(
        SimpleNamespace(
            bucket=str(row.get("label", "—")),
            total_tokens=int(row.get("total_tokens", 0) or 0),
            cost_usd=float(row.get("cost_usd", 0.0) or 0.0),
            last_activity=parse_iso_datetime(str(row.get("last_activity")), "codex.session.last_activity")
            if command == "codex-session" else None,
        )
        for row in source_rows if isinstance(row, Mapping)
    )
    view = SimpleNamespace(
        rows=normalized_rows,
        total_cost_usd=stable_sum(row.cost_usd for row in normalized_rows),
        total_tokens=sum(row.total_tokens for row in normalized_rows),
        period_start=start,
        period_end=end,
        display_tz_label=display_tz,
    )
    codex_module = sys.modules["cctally"]._load_sibling("_cctally_codex")
    # The canonical CLI adapter derives availability from its row count, but
    # this source-aware path has an authoritative provider state. Project the
    # normalized state after adapting the rows so all nine panels carry the
    # same source chrome and built-snapshot digest signal (#533).
    return replace(
        codex_module._build_codex_share_snapshot(command, view, normalized_rows),
        template_id=template_id,
        availability=availability,
        availability_reason=reason,
    )


def _share_current_week_evidence_is_stale(state) -> bool:
    """Whether ONE provider's own current-cycle evidence is stale (#556 §4.7).

    This used to read the shared ``domain_freshness.hero`` axis, which #556 S1
    repointed to accounting resolvability. The aggregate ``quota`` axis is not
    the substitute: a stale five-hour row stales it independently of the weekly
    cycle this note describes. So each provider is read on its own field —
    Claude's percent-observation label under ``hero.current_week.freshness``,
    Codex's additive ``hero.cycle_freshness``, which is omitted while fresh.
    """
    data = getattr(state, "data", None)
    hero = data.get("hero") if isinstance(data, Mapping) else None
    if not isinstance(hero, Mapping):
        return False
    if getattr(state, "source", None) == "claude":
        current_week = hero.get("current_week")
        freshness = (
            current_week.get("freshness")
            if isinstance(current_week, Mapping) else None
        )
        return isinstance(freshness, Mapping) and freshness.get("label") == "stale"
    return hero.get("cycle_freshness") == "stale"


def _share_apply_current_week_freshness(snapshot, state, panel: str):
    """Qualify retained current-week actuals with provider-local evidence age."""
    if panel != "current-week" or not _share_current_week_evidence_is_stale(state):
        return snapshot
    return _share_note_stale_week(
        snapshot, "Claude" if state.source == "claude" else "Codex")


def _share_note_stale_week(snapshot, provider: str):
    note = (
        f"{provider} current-week spend is based on stale provider-cycle evidence."
    )
    return replace(snapshot, notes=tuple(snapshot.notes) + (note,))


# The meaning of `data_digest`, as a stored value (#503 S3 §4).
#
# `data_digest_at_add` lives in localStorage basket items and is replayed at
# compose time, so redefining what the digest hashes would mark every stored
# section outdated exactly once. Version 2 is that redefinition: two digests
# are compared ONLY when the stored version equals this one. A missing or
# older version is NOT COMPARABLE, which is not drifted — no badge, no third
# badge state. `KERNEL_VERSION` is untouched: it versions the RENDERER
# contract (`_lib_share.py`), which has not changed.
#
# Version 3 (#862 §4.2 item 3): the dashboard's money nodes became exact sums
# rounded once, so a hashed total can move by an ulp from the old left fold's
# spelling. An item saved under 2 is therefore not comparable rather than a
# false `drift_detected`. Every later change to a value the digest hashes bumps
# it again, so one number never names two digest definitions.
#
# Version 4 (#960): the focused Claude account joined the digest input.
_SHARE_DATA_DIGEST_VERSION = 4


def _share_digest_value(ls, value):
    """Structurally project one value for `_data_digest` (#503 S3 §4).

    `_data_digest` serializes with `default=str`, and its own contract warns
    that arbitrary objects then hash as a per-process-unstable `repr`. The
    projected snapshot fields are nested frozen dataclasses — cells, `Row`,
    `ColumnSpec`, the chart union, chart points — so handing them over
    directly is exactly that hazard. This converts them instead:

    - a `PeriodSpec` becomes its CIVIL dates plus zone and label, never its
      raw `start`/`end` instants (`period_civil_dates` already honours S2's
      `civil_bucket` discriminator, so a `daily` bucket is not shifted a day
      west of UTC);
    - any other dataclass becomes a mapping of its declared fields, carrying
      `__type__` so the cell and chart unions stay discriminated (a
      `TextCell("5")` must not hash as a `DateCell("5")`);
    - mappings recurse structurally and tuples/lists preserve order;
    - a `datetime` outside a `PeriodSpec` becomes a normalized UTC ISO string;
    - anything else RAISES, so the callers' empty-digest fallback stays
      defensive rather than silently hashing a `repr`.
    """
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, ls.PeriodSpec):
        start_civil, end_civil = ls.period_civil_dates(value)
        return {
            "__type__": "PeriodSpec",
            "civil": [start_civil, end_civil],
            "display_tz": value.display_tz,
            "label": value.label,
        }
    if _dataclasses.is_dataclass(value) and not isinstance(value, type):
        projected = {"__type__": type(value).__name__}
        for field in _dataclasses.fields(value):
            projected[field.name] = _share_digest_value(
                ls, getattr(value, field.name))
        return projected
    if isinstance(value, Mapping):
        return {str(key): _share_digest_value(ls, item)
                for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_share_digest_value(ls, item) for item in value]
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.timezone.utc).isoformat()
    raise TypeError(
        f"share digest cannot serialize {type(value).__name__}")


def _share_snapshot_digest_projection(ls, snapshot):
    """The canonical projection of ONE built, pre-toggle `ShareSnapshot`.

    Two snapshot fields are excluded BY NAME. `generated_at` is a wall clock,
    and hashing a wall clock is what made every section drift with elapsed
    time. `version` is a renderer concern `KERNEL_VERSION` already covers.
    Nothing from the ambient process state enters — no `data_version`, no raw
    provider domain, no clock.
    """
    return {
        "title": snapshot.title,
        "subtitle": snapshot.subtitle,
        "period": _share_digest_value(ls, snapshot.period),
        "columns": _share_digest_value(ls, snapshot.columns),
        "rows": _share_digest_value(ls, snapshot.rows),
        "chart": _share_digest_value(ls, snapshot.chart),
        "totals": _share_digest_value(ls, snapshot.totals),
        "notes": _share_digest_value(ls, snapshot.notes),
        "template_id": snapshot.template_id,
        "source": snapshot.source,
        "source_label": snapshot.source_label,
        "availability": snapshot.availability,
        "availability_reason": snapshot.availability_reason,
    }


def _share_digest_input(*, panel: str, template_id: str, source: str,
                        snapshots, account: "str | None" = None, ls=None,
                        claude_account: "str | None" = None):
    """The digest payload: a projection of the built snapshots, and nothing else.

    `snapshots` MUST be the PRE-toggle tuple. `_share_apply_content_toggles`
    strips `chart` and `columns`/`rows` per `show_chart`/`show_table`, and a
    Codex `blocks` section carries its window identity ONLY in its rows — its
    title and period label are constants — so hashing the toggled tuple
    collapses two different five-hour windows on one civil day into one
    digest. Hashing pre-toggle also makes both toggles genuinely render-only,
    which is what the render handler's comment has always promised.

    One definition for every request: version 1 forked on `source_explicit`
    and kept a separate legacy payload, which left that branch carrying the
    defect this rewrite removes. `_SHARE_DATA_DIGEST_VERSION` is how a stored
    digest's meaning moves; see `docs/share-gotchas.md`.
    """
    ls = ls if ls is not None else _share_load_lib()
    # #341 Task 4: the captured account participates in the digest so switching
    # the focused account registers as data drift in the composer (spec §4).
    # It stays TOP-LEVEL rather than being read off the snapshots: an
    # account-focus change must change identity even when two scoped snapshots
    # happen to hold equal values. Absent → omitted.
    # #960: the focused Claude account likewise, under its own key.
    account_key = {"account": account} if account is not None else {}
    if claude_account is not None:
        account_key["claude_account"] = claude_account
    return {
        "panel": panel,
        "template_id": template_id,
        "source": source,
        "snapshots": [
            _share_snapshot_digest_projection(ls, snapshot)
            for snapshot in snapshots
        ],
        **account_key,
    }


_CODEX_ACCOUNT_SCOPED_DOMAINS = (
    "periods", "sessions", "projects", "cache_report", "budget", "quota",
    "alerts",
)


def _share_scope_codex_state(state, account: "str | None", *,
                             require_forecast_child: bool = False):
    """Restrict a Codex source state to ONE account's child (#416 §5.6, F16).

    The share handler has always parsed `account` and stamped it on the digest,
    the response and the history metadata — but never passed it to the snapshot
    builder, so a focused user exported an ALL-ACCOUNT body LABELLED with the
    focused account. That is a disclosure defect, not a missing feature, and it
    is worse than an unlabelled export because the label asserts a scope the
    body does not have.

    Substitutes the per-account children the source already publishes, so the
    share reads exactly what the focused dashboard reads — one read model, not a
    second re-derivation that could drift from it.

    FAILS CLOSED. A decorated source that does not know this account raises
    rather than falling back to the merged body: falling back is precisely the
    leak. An UNDECORATED source (<=1 real account) publishes no children and
    needs none — its merged body IS that account's body. For a dual-focus
    Forecast the caller requires the child unconditionally: the published
    shape alone cannot establish that the account is the only one.
    """
    if account is None:
        return state
    data = state.data if isinstance(state.data, Mapping) else {}
    scopes = data.get("account_scopes")
    if not isinstance(scopes, Mapping):
        if require_forecast_child:
            raise ValueError("source capability unavailable")
        return state
    scope = scopes.get(account)
    if not isinstance(scope, Mapping):
        raise ValueError("source capability unavailable")
    if require_forecast_child:
        # #1230: a failed registry read also omits account_scopes. A dual
        # focus needs affirmative evidence for both accounts, and neither
        # the quota nor an optional budget may come from the merged body.
        if not isinstance(scope.get("quota"), Mapping):
            raise ValueError("source capability unavailable")
        return replace(state, data=scope)
    scoped = {
        key: scope[key] for key in _CODEX_ACCOUNT_SCOPED_DOMAINS if key in scope
    }
    # #1222: the merged hero describes the first account, so its cycle and its
    # evidence age are not this account's. The account's entry in `cycles` and
    # its own card state those.
    hero = data.get("hero")
    if isinstance(hero, Mapping):
        cycle = next(
            (entry for entry in hero.get("cycles") or ()
             if isinstance(entry, Mapping)
             and entry.get("accountKey") == account), None)
        hero = {**{key: value for key, value in hero.items()
                   if key not in ("cycle_freshness", "cycles")},
                "cycle": cycle}
        freshness = next(
            (card.get("cycleFreshness") for card in data.get("accounts") or ()
             if isinstance(card, Mapping) and card.get("accountKey") == account),
            None)
        if freshness is not None:
            hero["cycle_freshness"] = freshness
        scoped["hero"] = MappingProxyType(hero)
    return replace(state, data=MappingProxyType({**dict(data), **scoped}))


def _share_budget_notes(data) -> tuple[str, ...]:
    """The configured-budget status, as an artifact note (#556 S5 §5.12).

    The Forecast artifact carried quota projections and nothing about the
    CONFIGURED budget, so a shared Forecast said less than the panel it was
    taken from — and after S5 the panel renders both side by side. The note is
    ADDITIVE and omitted when no status is published, so an install with no
    budget produces a byte-identical artifact.

    ``data`` is already the ACCOUNT-SCOPED provider body when the request named
    an account (`_share_scope_codex_state` rewrites the scoped
    domains before this runs), so a focused share carries that account's own
    budget and never the vendor-wide one.
    """
    budget = data.get("budget") if isinstance(data, Mapping) else None
    status = budget.get("status") if isinstance(budget, Mapping) else None
    if not isinstance(status, Mapping):
        return ()
    try:
        spent = float(status["spent_usd"])
        target = float(status["budget_usd"])
        consumed = float(status["consumption_pct"])
        period = str(status["period"])
        verdict = str(status["verdict"])
    except (KeyError, TypeError, ValueError):
        return ()
    return (
        f"Budget ({period}): ${spent:,.2f} of ${target:,.2f} "
        f"({consumed:.1f}%) — {verdict}",
    )


# ---- Antigravity (#1146 §6.10): sections over its published state ----

_ANTIGRAVITY_SHARE_TITLES = {
    "current-week": "Antigravity Current Week",
    "forecast": "Antigravity Quota Forecast",
    "daily": "Antigravity Token Usage — Daily",
    "weekly": "Antigravity Token Usage — Weekly",
    "monthly": "Antigravity Token Usage — Monthly",
    "blocks": "Antigravity Quota Windows",
    "sessions": "Antigravity Token Usage — Sessions",
    "projects": "Antigravity Project Usage",
}
_ANTIGRAVITY_QUOTA_PANELS = ("forecast", "blocks")
_ANTIGRAVITY_NOT_READ = "Antigravity data has not been read yet"
_ANTIGRAVITY_RESETS_PENDING = "Antigravity quota is being checked for earlier resets"


def _share_antigravity_state_for_period(data_snap, *, panel: str, options: dict):
    """The Antigravity state a request shows: the published one, or for a
    period override one built over the requested range. It reads through
    query sessions, starts no read of Antigravity's files, and carries no
    accounting while no finished read vouches for the store."""
    now_override, start_override, err = _share_resolve_period(panel, options)
    if err is not None:
        raise ValueError("source capability unavailable")
    if now_override is None:
        return _source_state_for_share(data_snap, "antigravity")
    import _cctally_core
    import _cctally_dashboard_antigravity as antigravity
    c = sys.modules["cctally"]
    config = c.load_config()
    stats_conn = _share_stats_reader()
    try:
        with antigravity.read_context(
                stats_conn=stats_conn, now_utc=now_override.astimezone(dt.timezone.utc),
                range_start=_share_codex_range_start(
                    panel, now_override, start_override).astimezone(dt.timezone.utc),
                display_tz_name=_share_resolved_display_tz(options.get("display_tz")),
                week_start_idx=c.WEEKDAY_MAP[_cctally_core.get_week_start_name(config)],
                raw_config=config, weeks_as_of=data_snap.generated_at,
                weeks_start=(start_override.astimezone(dt.timezone.utc)
                             if panel == "weekly" and start_override is not None
                             else None)) as ctx:
            return antigravity.build_antigravity_state(
                ctx, worker=antigravity.DISABLED_VIEW).state
    finally:
        stats_conn.close()


def _antigravity_share_missing(state, panel: str) -> "str | None":
    """Why ``state`` does not hold what ``panel`` shows, or None."""
    data = state.data
    if not isinstance(data, Mapping):
        return _ANTIGRAVITY_NOT_READ
    if panel not in _ANTIGRAVITY_QUOTA_PANELS and data.get("coverage") is None:
        return _ANTIGRAVITY_NOT_READ
    if panel not in (*_ANTIGRAVITY_QUOTA_PANELS, "weekly"):
        return None
    from _cctally_dashboard_antigravity import RESETS_PENDING
    return (_ANTIGRAVITY_RESETS_PENDING
            if data["quota"]["installation_state"] == RESETS_PENDING else None)


def _antigravity_share_figures(figures) -> "tuple[str, str]":
    """``(tokens, cost)`` as the CLI writes them: ``—`` for a value nothing
    reported, a trailing ``*`` on a cost that misses calls."""
    from _lib_fmt import _fmt_num
    tokens, cost = figures["total_tokens"], figures["cost_usd"]
    return ("—" if tokens is None else _fmt_num(tokens),
            "—" if cost is None else
            f"${cost:,.2f}" + ("*" if figures["unpriced_calls"] else ""))


def _antigravity_share_notes(totals, coverage, aliases) -> "tuple[str, ...]":
    """What ``totals`` leave out. The calls without a price or a verified
    token count are named under the artifact's own model names;
    ``coverage["notes"]`` holds what was not read at all and names none."""
    import _lib_antigravity_report as report
    models = totals["models"]
    shim = SimpleNamespace(
        unpriced_calls=totals["unpriced_calls"],
        unverified_calls=totals["unverified_calls"],
        unpriced_models=[m["model"] for m in models if m["unpriced_calls"]],
        unverified_models=[m["model"] for m in models if m["unverified_calls"]],
        unpriced_by_reason={m["unpriced_reason"]: 1 for m in models})
    return (
        *filter(None, (report.unpriced_line(shim, aliases.get),
                       report.unverified_line(shim, aliases.get))),
        *coverage["notes"], report.LOWER_BOUND_LINE, report.PRICE_BASIS_LINE)


def _antigravity_budget_notes(data) -> "tuple[str, ...]":
    """`_share_budget_notes` for a spend that is a priced lower bound."""
    status = (data.get("budget") or {}).get("status")
    if not status:
        return ()
    head = f"Budget ({status['period']}): "
    spent, target = status["priced_lower_bound_usd"], status["amount_usd"]
    if spent is None or status["consumption_pct"] is None:
        return (f"{head}${target:,.2f} — what was spent is not known yet",)
    least = "" if status["coverage"]["state"] == "complete" else "at least "
    return (f"{head}{least}${spent:,.2f} of ${target:,.2f} "
            f"({status['consumption_pct']:.1f}%) — {status['verdict']}",)


def _antigravity_quota_labels(ls, quota) -> "dict[tuple, str]":
    """What a limit's row adds to its name so one account's or profile's
    reading is not taken for another's: a positional account name, as every
    shared Claude account has, and never the account's own label."""
    sets = quota["sets"]
    accounts = list(dict.fromkeys(
        one["account_key"] for one in sets if "account_key" in one))
    profiles = list(dict.fromkeys(one["profile_key"] for one in sets))
    labels = {}
    for one in sets:
        parts = []
        if len(profiles) > 1:
            parts.append(f"Profile {profiles.index(one['profile_key']) + 1}")
        if "account_key" in one:
            parts.append(ls.anonymize_account_label(
                one["account_label"], accounts.index(one["account_key"]), reveal=False))
        labels[one["profile_key"], one.get("account_key")] = " · ".join(parts)
    return labels


def _antigravity_week_labels(ls, weekly, quota) -> "dict[str, str]":
    """The name of each weekly limit by its key: a profile and an account by
    position, in the order that the quota panels number them in."""
    sets = quota["sets"]
    profiles = list(dict.fromkeys(one["profile_key"] for one in sets))
    accounts = list(dict.fromkeys(
        one["account_label"] for one in sets if "account_label" in one))
    labels = {}
    for limit in weekly["limits"]:
        parts = [limit["label"].split(" · ")[0]]
        prefix = (limit["profile_label"] or "").removeprefix("profile ")
        if prefix:
            parts.append("Profile " + str(1 + next(
                (index for index, key in enumerate(profiles) if key.startswith(prefix)), 0)))
        if limit["account_label"] in accounts:
            parts.append(ls.anonymize_account_label(
                limit["account_label"], accounts.index(limit["account_label"]),
                reveal=False))
        elif limit["account_label"]:
            parts.append("No recorded account")
        labels[limit["key"]] = " · ".join(parts)
    return labels


def _antigravity_week_starts(rows, instant, zone) -> "dict[str, str]":
    """Each week's start by its key, named inside its limit as the command
    names it: two weeks of one date show their times."""
    from _lib_weekly_periods import week_start_labels
    named: dict = {}
    for limit in dict.fromkeys(row["limit_key"] for row in rows):
        mine = [row for row in rows if row["limit_key"] == limit]
        named.update(zip((row["key"] for row in mine), week_start_labels(
            [instant(row["start_at"]) for row in mine], zone)))
    return named


def _antigravity_weeks_total(rows) -> dict:
    """The figures of the shown weeks together, as `_figures` shapes them."""
    known = [row for row in rows if row["calls"] is not None]

    def total(name: str):
        values = [row[name] for row in known if row[name] is not None]
        return sum(values) if values else None
    models: dict = {}
    for child in (model for row in known for model in row["models"]):
        mine = models.setdefault(child["model"], {**child, "unpriced_calls": 0,
                                                  "unverified_calls": 0})
        mine["unpriced_calls"] += child["unpriced_calls"]
        mine["unverified_calls"] += child["unverified_calls"]
        mine["unpriced_reason"] = mine["unpriced_reason"] or child["unpriced_reason"]
    return {"total_tokens": total("total_tokens"), "cost_usd": total("cost_usd"),
            "unpriced_calls": total("unpriced_calls") or 0,
            "unverified_calls": total("unverified_calls") or 0,
            "models": [models[name] for name in sorted(models)]}


def _antigravity_week_notes(weekly, labels) -> "tuple[str, ...]":
    """What the listed weeks do not say: usage outside them, weeks that are
    not listed and why a limit has calendar weeks or none."""
    import _cctally_antigravity as antigravity
    import _cctally_antigravity_weeks as weeks
    from _lib_fmt import _fmt_num

    def amount(one) -> str:
        parts = [f"{_fmt_num(one['calls'])} call{'' if one['calls'] == 1 else 's'}"]
        if one["total_tokens"] is not None:
            parts.append(f"{_fmt_num(one['total_tokens'])} tokens")
        if one["cost_usd"] is not None:
            parts.append(f"${one['cost_usd']:,.2f}")
        return " · ".join(parts)
    notes = []
    for limit in weekly["limits"]:
        name = labels[limit["key"]]
        if limit["message"]:
            notes.append(f"{name}: {limit['message']}")
        if limit["outside"] is not None:
            notes.append(f"{name}: {amount(limit['outside'])} outside its weeks,"
                         " not in the total.")
        unclear = len(limit["withheld"])
        if unclear:
            notes.append(f"{name}: {unclear} quota week{'' if unclear == 1 else 's'} with an"
                         f" unclear reset time {'is' if unclear == 1 else 'are'} not listed.")
    for one in weekly["unassigned"]:
        whose = f"{weeks._pool_label(one['pool_id'])}: " if one["pool_id"] else ""
        notes.append(f"{whose}{amount(one)} in no week, because "
                     f"{antigravity._unassigned_text(one['reason'])}.")
    if any(row["figures_withheld_reason"] == weeks.COUNTED_ELSEWHERE
           for row in weekly["rows"]):
        notes.append("Usage is counted once, in the profile with the newest reading,"
                     " because local usage does not name its profile.")
    return tuple(notes)


def _build_antigravity_source_share_snapshot(ls, *, state, panel: str,
                                             template_id: str, options: dict,
                                             as_of: "dt.datetime",
                                             unavailable: "str | None" = None):
    """One panel of the Antigravity source as a share section, under the S1
    rules for shared output: models through `artifact_model_labels`, projects
    as `ProjectCell`s, sessions and accounts by position, and no path,
    conversation or profile identity. ``as_of`` is the served frame's
    instant; ``unavailable`` names why the section has no rows."""
    if panel not in _ANTIGRAVITY_SHARE_TITLES:
        raise ValueError("source capability unavailable")      # Trend (§6.10)
    display_tz = _share_resolved_display_tz(options.get("display_tz"))
    zone = _resolve_tz(display_tz, fallback=dt.timezone.utc)
    ready = unavailable is None
    data = state.data if ready else None
    quota_panel = panel in _ANTIGRAVITY_QUOTA_PANELS
    text = ls.TextCell

    def instant(raw) -> "dt.datetime":
        return parse_iso_datetime(str(raw), "antigravity.instant").astimezone(
            dt.timezone.utc)

    def right(key, label):
        return ls.ColumnSpec(key=key, label=label, align="right")

    rows: list = []
    starts: list = []
    totals_out: tuple = ()
    notes: "tuple[str, ...]" = ()
    if quota_panel:
        columns = ((ls.ColumnSpec(key="limit", label="Limit"), right("current", "Current"),
                    right("projected", "Projected"), right("resets", "Resets"))
                   if panel == "forecast" else
                   (ls.ColumnSpec(key="limit", label="Limit"),
                    ls.ColumnSpec(key="start", label="Window start"),
                    right("usage", "Usage"), right("resets", "Resets")))
        if ready:
            quota = data["quota"]
            owners = _antigravity_quota_labels(ls, quota)

            def limit(row) -> str:
                owner = owners.get((row["profile_key"], row.get("account_key")))
                name = row["label"].split(" · ")[0]
                return f"{name} · {owner}" if owner else name

            def percent(value) -> str:
                return "—" if value is None else f"{value:.1f}%"

            def stamp(raw) -> str:
                return "—" if raw is None else ls._format_generated_at_iso(instant(raw))

            if panel == "forecast":
                projections = {row["key"]: row for row in quota["forecasts"]}
                counted: "tuple[str, ...]" = ()
                for window in (w for one in quota["sets"] for w in one["windows"]):
                    projection = projections.get(window["key"]) or {}
                    current = window["used_percent"] if window["state"] == "usable" else None
                    part = window.get("segment")
                    if part is not None:
                        starts.append(instant(part["start_at"]))
                        if part["opened_by"] is not None:
                            counted += (f"{limit(window)} is counted from its reset at"
                                        f" {stamp(part['start_at'])}.",)
                    elif window["resets_at"] is not None:
                        starts.append(instant(window["resets_at"]) - dt.timedelta(
                            minutes=window["window_minutes"]))
                    rows.append({
                        "limit": text(limit(window)), "current": text(percent(current)),
                        # #350 §3.6: a projection that is not current is blank.
                        "projected": text(percent(
                            projection.get("projected_percent")
                            if projection.get("status") == "ok" else None)),
                        "resets": text(stamp(window["resets_at"]))})
                notes = counted + _antigravity_budget_notes(data)
            else:
                now_override, start_override, _err = _share_resolve_period(panel, options)
                since = (None if now_override is None else _share_codex_range_start(
                    panel, now_override, start_override))
                for row in quota["blocks"]["rows"]:
                    if since is not None and instant(row["ends_at"]) <= since:
                        continue
                    starts.append(instant(row["nominal_start_at"]))
                    rows.append({
                        "limit": text(limit(row)),
                        "start": text(stamp(row["nominal_start_at"])),
                        "usage": text(percent(row["current_percent"])),
                        "resets": text(stamp(row["reset_at"]))})
                unclear = sum(since is None or instant(item["reset_at"]) > since
                              for item in quota["blocks"]["withheld"])
                if unclear:
                    notes = (f"{unclear} quota window{'' if unclear == 1 else 's'} with an unclear"
                             f" reset time {'is' if unclear == 1 else 'are'} not listed.",)
            if state.domain_freshness.get("quota") == "stale":
                notes += ("Antigravity quota readings may be out of date.",)
    else:
        first = {"current-week": "Week", "daily": "Date", "weekly": "Week",
                 "monthly": "Month", "sessions": "Session", "projects": "Project"}[panel]
        weekly = panel == "weekly"
        extra = {"sessions": (ls.ColumnSpec(key="last", label="Last Activity"),),
                 "projects": ()}.get(
                     panel, (ls.ColumnSpec(key="models", label="Models", kind="model"),))
        columns = (*((ls.ColumnSpec(key="limit", label="Limit"),) if weekly else ()),
                   ls.ColumnSpec(key="bucket", label=first), *extra,
                   right("tokens", "Tokens"), right("cost", "$ Cost"),
                   *((right("used", "Used %"), right("rate", "$/1%")) if weekly else ()))
        if ready:
            hero = data["hero"]
            body = (None if panel == "current-week" else
                    data[panel] if panel in ("sessions", "projects", "weekly")
                    else data["periods"][panel])
            totals = (hero if body is None else
                      _antigravity_weeks_total(body["rows"]) if weekly else body["totals"])
            limits = (_antigravity_week_labels(ls, body, data["quota"]) if weekly else {})
            weeks = _antigravity_week_starts(body["rows"], instant, zone) if weekly else {}
            # One alias map for the table and the notes (S1 §6.13).
            aliases = ls.artifact_model_labels([m["model"] for m in totals["models"]])
            for index, row in enumerate((hero,) if body is None else body["rows"], start=1):
                tokens, cost = _antigravity_share_figures(row)
                cells = {"tokens": text(tokens), "cost": text(cost)}
                if panel == "projects":
                    cells["bucket"] = ls.ProjectCell(
                        row["label"], rank_cost=row["cost_usd"] or 0.0, identity=row["key"])
                    began = row["first_seen"]
                elif panel == "sessions":
                    cells["bucket"] = text(f"Session {index}")
                    cells["last"] = text(
                        instant(row["last_activity"]).astimezone(zone).date().isoformat())
                    began = row["last_activity"]
                elif weekly:
                    import _lib_antigravity_report as report
                    used, rate = report.quota_cells(
                        row["used_percent"], row["dollars_per_percent"])
                    cells.update(
                        limit=text(limits[row["limit_key"]]), bucket=text(weeks[row["key"]]),
                        used=text(used), rate=text(rate),
                        models=text(", ".join(dict.fromkeys(
                            aliases[m["model"]] for m in row["models"] or ()))))
                    starts.append(instant(row["start_at"]))
                    rows.append(cells)
                    continue
                else:
                    began = (hero["period"]["start_at"] if body is None else row["label"])
                    cells["bucket"] = text(
                        instant(began).astimezone(zone).date().isoformat()
                        if body is None else row["label"])
                    cells["models"] = text(", ".join(dict.fromkeys(
                        aliases[m["model"]] for m in row["models"])))
                began = _share_parse_bucket_start(
                    "monthly" if panel == "monthly" else "daily", began, zone)
                if began is not None:
                    starts.append(began)
                rows.append(cells)
            tokens, cost = _antigravity_share_figures(totals)
            totals_out = (ls.Totalled(label="Tokens", value=tokens),
                          ls.Totalled(label="Total", value=cost))
            notes = _antigravity_share_notes(
                totals, hero["coverage"] if body is None else body["coverage"] if weekly
                else data["coverage"], aliases)
            if weekly:
                notes = (*_antigravity_week_notes(body, limits), *notes)
            hidden = data["sessions"]["total_sessions"] - len(rows)
            if panel == "sessions" and hidden > 0:
                notes = (f"{hidden} older sessions are counted in the total and not"
                         " listed.", *notes)
            if state.freshness == "stale":
                notes += ("Antigravity figures are from its last finished read and may"
                          " be out of date.",)
    now_override, start_override, _err = _share_resolve_period(panel, options)
    end = now_override or max(filter(None, (
        state.last_success_at,
        instant(data["quota"]["last_reading_at"])
        if (quota_panel or panel == "weekly") and ready
        and data["quota"]["last_reading_at"] else None)),
        default=as_of)
    end = made_at = min(end, as_of).astimezone(dt.timezone.utc)
    if panel == "weekly" and ready:
        # The weeks are whole, so they and not the request give the period.
        import _cctally_dashboard_antigravity as antigravity
        end = min([end, max((instant(row["end_at"]) for row in data["weekly"]["rows"]),
                            default=end)])
        start = min(starts, default=start_override or end - antigravity.WEEKS_SPAN)
    else:
        start = start_override or min(starts, default=end)
    end = max(start, end)       # a week or a window can open after the last read
    return ls.ShareSnapshot(
        cmd="antigravity", title=_ANTIGRAVITY_SHARE_TITLES[panel], subtitle=None,
        period=ls.PeriodSpec(start=start.astimezone(dt.timezone.utc), end=end, label=None,
                             display_tz=display_tz),
        columns=columns, rows=tuple(ls.Row(cells=cells) for cells in rows), chart=None,
        totals=totals_out, notes=notes, generated_at=max(made_at, end),
        version=sys.modules["cctally"]._share_resolve_version(),
        template_id=template_id, source="antigravity", source_label="Antigravity",
        availability="unavailable" if unavailable else "ok" if rows else "empty",
        availability_reason=unavailable,
    )


def _share_build_antigravity_section(ls, *, data_snap, panel: str, template_id: str,
                                     options: dict, alone: bool):
    """``(snapshot, state)`` of the Antigravity section. ``alone`` answers a
    store no finished read vouches for with the retryable refusal; beside
    Claude and Codex it is a section that says so, so it never costs their
    report."""
    if panel not in _ANTIGRAVITY_SHARE_TITLES:
        raise ValueError("source capability unavailable")
    reason = None
    try:
        state = _share_antigravity_state_for_period(
            data_snap, panel=panel, options=options)
        reason = _antigravity_share_missing(state, panel)
    except (sqlite3.Error, OSError) as exc:
        if alone:
            raise _share_read_refusal(exc)
        state = _source_state_for_share(data_snap, "antigravity")
        reason = "Antigravity data could not be read"
    if alone and reason is not None:
        import _cctally_dashboard_antigravity as antigravity
        raise (antigravity.resets_pending_refusal()
               if reason == _ANTIGRAVITY_RESETS_PENDING else antigravity.not_read_refusal())
    return _build_antigravity_source_share_snapshot(
        ls, state=state, panel=panel, template_id=template_id, options=options,
        as_of=data_snap.generated_at, unavailable=reason), state


def _share_all_title(panel: str, snapshots) -> str:
    """An All report's title: the providers whose sections it holds."""
    providers = " + ".join(dict.fromkeys(one.source_label for one in snapshots))
    return f"{providers} {panel.replace('-', ' ').title()}"


def _share_refuse_failed_reads(failed, needed) -> None:
    """Refuse a share one of whose ``needed`` panel reads is in ``failed``."""
    if not set(needed).isdisjoint(failed):
        raise _share_read_refusal()


def _share_build_source_snapshots(*, ls, template, template_id: str,
                                  panel: str, options: dict, source: str,
                                  source_explicit: bool, data_snap,
                                  account: "str | None" = None,
                                  claude_account: "str | None" = None):
    """Branch by provider before invoking any provider-specific builder."""
    claude_snapshot = None
    claude_state = None
    panel_data = None
    # #862 §5.6 (R4): a period override re-reads the provider's accounting
    # from the store; while that provider is being refilled the request is
    # refused (``SourceRebuilding``) rather than rendering a partial refill.
    # The current period renders the published (frozen) snapshot.
    _now_override, _start, _period_err = _share_resolve_period(panel, options)
    if _period_err is None and _now_override is not None:
        import _cctally_read_model_serving
        _cctally_read_model_serving.refuse_rebuilding((source,))
    if source == "antigravity":
        # No account selector: a request that names an account cannot be
        # answered with figures that belong to none.
        if account not in (None, "*", "unattributed"):
            raise ValueError("source capability unavailable")
        section, state = _share_build_antigravity_section(
            ls, data_snap=data_snap, panel=panel, template_id=template_id,
            options=options, alone=True)
        return (section,), (state,), None
    if source in ("claude", "all"):
        try:
            claude_data_snap, period_err = _share_apply_period_override(
                panel, options, data_snap,
            )
        except sqlite3.Error as exc:
            raise _share_read_refusal(exc)
        if period_err is not None:
            raise _SharePeriodError(period_err)
        account_week = None
        if claude_account is None:
            claude_account = _share_card_owner_account(data_snap, panel)
        if claude_account is None:
            if _now_override is None:
                _share_refuse_failed_reads(
                    getattr(data_snap, "panel_read_failures", ()),
                    # The unscoped card report lists the merged daily rows.
                    (panel, "daily") if panel == "current-week" else (panel,))
            panel_data = _build_share_panel_data(
                panel, options, claude_data_snap)
        else:
            import _cctally_read_model_serving
            _cctally_read_model_serving.refuse_rebuilding(("claude",))
            account_week = _share_claude_account_week(
                data_snap, claude_account, now_utc=_share_now_utc())
            if panel == "forecast":
                # Match canShareForecast on the served generation. An open
                # preview or basket can outlive the tick that admitted it.
                claude_state = _source_state_for_share(data_snap, "claude")
                for warning in claude_state.warnings:
                    if warning.domain in ("ingest", "read_model"):
                        raise _cctally_read_model_serving.SourceRebuilding(
                            ("claude",), warning=warning)
                panel_data = _build_forecast_share_panel_data(
                    options, None, account_week=account_week)
            else:
                panel_data = _build_claude_account_week_share_panel_data(
                    options, account_week, as_of=data_snap.generated_at)
        claude_snapshot = replace(
            template.builder(panel_data=panel_data, options=options),
            template_id=template_id,
        )
        if source_explicit or source == "all":
            claude_snapshot = replace(
                claude_snapshot, source="claude", source_label="Claude",
            )
        # A source-less request is the shipped legacy Claude contract.  It
        # must remain usable by callers whose synthetic/older DataSnapshot
        # does not carry the additive S4 source bundle.
        if source_explicit or source == "all":
            if claude_state is None:
                claude_state = _source_state_for_share(data_snap, "claude")
            if account_week is None:
                claude_snapshot = _share_apply_current_week_freshness(
                    claude_snapshot, claude_state, panel,
                )
            # #556 S5 §5.12 (Unit 2 review F7). The budget note was wired into
            # the Codex builder only, while §5.12 says "the configured-budget
            # sections" and the Claude Forecast panel renders one after S5 — so
            # a shared Claude Forecast said less than the panel it came from.
            # Gated exactly like the freshness stamp above: a source-less
            # request is the shipped legacy Claude contract and stays
            # byte-identical, because it has no source state to read at all.
            # Claude's published budget is vendor-wide. No scoped artifact
            # can inherit its figures, even when the owner is selected.
            if panel == "forecast" and account_week is None:
                notes = _share_budget_notes(
                    getattr(claude_state, "data", None) or {},
                )
                if notes:
                    claude_snapshot = replace(
                        claude_snapshot,
                        notes=tuple(claude_snapshot.notes) + notes,
                    )

        if account_week is not None:
            # Always the positional name: the reveal toggle and the export
            # status line promise project names, never an account's label.
            if panel == "forecast":
                # Use this generation's roster, even after a registry change.
                position = data_snap.claude_account_weeks.index(account_week)
                subtitle = ls.anonymize_account_label(
                    account_week.account_label, position, reveal=False)
                from _cctally_dashboard_envelope import current_week_freshness
                precompute = data_snap.envelope_precompute or {}
                freshness = current_week_freshness(
                    account_week.current_week.latest_weekly_reading_at,
                    now_utc=_share_now_utc(), oauth_usage_cfg=sys.modules[
                        "cctally"]._get_oauth_usage_config(precompute.get("config") or {}))
                stale = freshness is not None and freshness["label"] == "stale"
            else:
                subtitle = _share_account_display_label(
                    "claude", claude_account, reveal=False)
                stale = account_week.current_week.freshness_label == "stale"
            claude_snapshot = replace(claude_snapshot, subtitle=subtitle)
            if stale:
                # The account's own evidence, not the owner's card's.
                claude_snapshot = _share_note_stale_week(
                    claude_snapshot, "Claude")

    codex_snapshot = None
    codex_state = None
    if source in ("codex", "all"):
        merged_state = _share_codex_state_for_period(
            data_snap, panel=panel, options=options,
        )
        codex_state = _share_scope_codex_state(
            merged_state, account,
            require_forecast_child=panel == "forecast" and claude_account is not None)
        # An undecorated source can still serve its unqualified merged body.
        _share_refuse_failed_reads(
            source_read_failures(
                merged_state,
                None if codex_state is merged_state else account),
            ("weekly",) if panel in ("current-week", "trend") else (panel,))
        codex_snapshot = _build_codex_source_share_snapshot(
            ls,
            state=codex_state,
            panel=panel,
            template_id=template_id,
            options=options,
        )
        codex_snapshot = _share_apply_current_week_freshness(
            codex_snapshot, codex_state, panel,
        )

    if source == "claude":
        return (claude_snapshot,), (claude_state,), panel_data
    if source == "codex":
        return (codex_snapshot,), (codex_state,), None
    snapshots, states = (claude_snapshot, codex_snapshot), (claude_state, codex_state)
    antigravity = data_snap.source_bundle.sources.get("antigravity")
    if (panel in _ANTIGRAVITY_SHARE_TITLES
            and getattr(antigravity, "participation", None) == "participating"):
        section, state = _share_build_antigravity_section(
            ls, data_snap=data_snap, panel=panel, template_id=template_id,
            options=options, alone=False)
        snapshots, states = (*snapshots, section), (*states, state)
    return snapshots, states, panel_data


def _share_source_rebuilding():
    """The exception a share build raises for a provider being refilled."""
    import _cctally_read_model_serving
    return _cctally_read_model_serving.SourceRebuilding


class _SharePeriodError(ValueError):
    """Carry the established period-validation envelope across dispatch."""

    def __init__(self, payload: Mapping):
        super().__init__(str(payload.get("error", "invalid period")))
        self.payload = dict(payload)


def _share_public_failure(handler, exc: Exception, *, phase: str,
                          capability: bool = False) -> None:
    # A privacy refusal is logged by CLASS ONLY (#503 S1 R10). Since the
    # refusal message widened to name the matched value, a `%r` of the
    # exception can put an absolute path, a UUID or an email address into the
    # dashboard log — and a log is a plausible thing to paste into a bug
    # report. The data is the user's own and the HTTP response below is
    # generic either way, so nothing reaches a remote client; this is about
    # what the log file accumulates. Every raise site in `_lib_share` sets
    # `classes`, and `SharePrivacyViolation` defaults it to a non-empty
    # sentinel, so this branch cannot fall through to the `%r` for a privacy
    # refusal even if a future raise site forgets the keyword. Any OTHER
    # exception is still logged in full, because its repr is the only
    # diagnostic there is.
    classes = getattr(exc, "classes", None)
    if classes:
        handler.log_error("/api/share/%s failed: %s: %s", phase,
                          type(exc).__name__, ", ".join(classes))
    else:
        handler.log_error("/api/share/%s failed: %r", phase, exc)
    if capability:
        handler._respond_json(400, {
            "code": "source_capability_unavailable",
            "error": "source capability unavailable",
        })
    else:
        handler._respond_json(500, {
            "code": "source_render_failed",
            "error": "source render failed",
        })

def _handle_share_templates_get_impl(handler) -> None:
    """List share templates registered for the requested panel.

    Query: ?panel=<id>. Rejects missing or non-share-capable panels
    (e.g., `alerts`) with 400 + {error, field} envelope (matches
    existing dashboard error shape; see spec §5.5).
    """
    import urllib.parse as _urlparse
    qs = _urlparse.urlparse(handler.path).query
    params = _urlparse.parse_qs(qs)
    panel = (params.get("panel", [""])[0] or "").strip()
    if not panel:
        handler._respond_json(400, {
            "error": "missing query param: panel",
            "field": "panel",
        })
        return
    tpl_mod = handler._share_load_templates_module()
    if panel not in tpl_mod.SHARE_CAPABLE_PANELS:
        handler._respond_json(400, {
            "error": f"unknown share panel: {panel!r}",
            "field": "panel",
        })
        return
    templates = [
        {
            "id": t.id,
            "label": t.label,
            "description": t.description,
            "default_options": dict(t.default_options),
        }
        for t in tpl_mod.templates_for_panel(panel)
    ]
    handler._respond_json(200, {"panel": panel, "templates": templates})

def _handle_share_render_post_impl(handler) -> None:
    """Render a panel-section to body via the share kernel.

    Body shape: ``{panel, template_id, options}``. Validates panel +
    template_id against the registry, dispatches to the per-panel
    `_build_<panel>_share_panel_data` helper to assemble the
    builder-shaped dict from the current dashboard snapshot, runs the
    template's builder, then renders via `_lib_share.render`, which
    prepares the RAW snapshot it is handed — anonymizing project labels
    when ``options.reveal_projects`` is False. Response:
    ``{body, content_type, snapshot}``
    where `snapshot` carries `kernel_version` + `data_digest` for the
    v2 composer's drift detection (spec §5.2).

    CSRF: Origin/Host parity via `_check_origin_csrf` — same gate as
    `/api/sync`, `/api/settings`, `/api/alerts/test`.
    """
    if not handler._check_origin_csrf():
        return
    try:
        length = int(handler.headers.get("Content-Length", "0") or "0")
    except ValueError:
        length = 0
    if length > _SHARE_POST_MAX_BYTES:
        # #279 S1 F3: bound the body before reading it (memory/slow-loris).
        # length == 0 stays allowed below (empty body -> {}); cap only the top.
        handler._respond_json(400, {"error": "body too large (max 64 KiB)"})
        return
    try:
        raw = handler.rfile.read(length) if length > 0 else b""
        req = json.loads(raw) if raw else {}
    except (ValueError, json.JSONDecodeError):
        handler._respond_json(400, {"error": "malformed json"})
        return
    if not isinstance(req, dict):
        handler._respond_json(400, {"error": "expected JSON object"})
        return
    try:
        source, source_explicit = _share_source_selection(req)
        account = _share_account_selection(req)
        claude_account = _share_claude_account_selection(
            req, panel=req.get("panel"), source=source)
    except ValueError:
        handler._respond_json(400, {
            "code": "source_capability_unavailable",
            "error": "source capability unavailable",
        })
        return
    panel = req.get("panel")
    template_id = req.get("template_id")
    options = req.get("options") or {}
    if not isinstance(options, dict):
        handler._respond_json(400, {
            "error": "options must be an object",
            "field": "options",
        })
        return
    # Client `ShareOptions` (dashboard/web/src/share/types.ts) does
    # not carry `display_tz`; server-side config is the source of
    # truth. Inject before `_share_apply_period_override` so the
    # daily panel rebuild and per-day cross-tab bucketing both see
    # the user's display tz instead of falling back to UTC.
    #
    # RESOLVED here, once (#503 S2 D7). `get_display_tz_pref` returns a
    # configuration TOKEN whose default is the literal `local`, and that
    # token used to travel all the way into `PeriodSpec.display_tz`, so
    # the artifact stated a zone that names no zone. The resolution is
    # unconditional rather than gated on the key being absent, because a
    # caller-supplied token is a token too.
    options["display_tz"] = _share_resolved_display_tz(options.get("display_tz"))
    if not isinstance(panel, str) or not panel:
        handler._respond_json(400, {
            "error": "missing or non-string panel",
            "field": "panel",
        })
        return
    if not isinstance(template_id, str) or not template_id:
        handler._respond_json(400, {
            "error": "missing or non-string template_id",
            "field": "template_id",
        })
        return
    fmt = options.get("format", "html")
    if fmt not in ("md", "html", "svg"):
        handler._respond_json(400, {
            "error": f"unknown format: {fmt!r}",
            "field": "options.format",
        })
        return
    theme = options.get("theme", "light")
    if theme not in ("light", "dark"):
        handler._respond_json(400, {
            "error": f"unknown theme: {theme!r}",
            "field": "options.theme",
        })
        return
    try:
        reveal = _share_json_bool(options, "reveal_projects")
    except TypeError:
        handler._respond_json(400, {
            "error": "reveal_projects must be a boolean",
            "field": "options.reveal_projects",
        })
        return
    # `top_n` may be explicit-null when the UI's Top-N input is
    # cleared (Knobs.tsx:43); treat null as "use template default"
    # rather than 400-ing every preview/export until the user types
    # a number.
    if options.get("top_n") is not None:
        top_n_raw = options["top_n"]
        if not isinstance(top_n_raw, int) or isinstance(top_n_raw, bool) or top_n_raw < 1:
            handler._respond_json(400, {
                "error": f"top_n must be a positive integer, got {top_n_raw!r}",
                "field": "options.top_n",
            })
            return

    tpl_mod = handler._share_load_templates_module()
    if panel not in tpl_mod.SHARE_CAPABLE_PANELS:
        handler._respond_json(400, {
            "error": f"unknown share panel: {panel!r}",
            "field": "panel",
        })
        return
    try:
        template = tpl_mod.get_template(template_id)
    except KeyError:
        handler._respond_json(400, {
            "error": f"unknown template_id: {template_id!r}",
            "field": "template_id",
        })
        return
    if template.panel != panel:
        handler._respond_json(400, {
            "error": (
                f"template_id {template_id!r} belongs to panel "
                f"{template.panel!r}, not {panel!r}"
            ),
            "field": "template_id",
        })
        return

    snap_ref = type(handler).snapshot_ref
    data_snap = snap_ref.get() if snap_ref is not None else None
    ls = _share_load_lib()
    try:
        source_snaps, _source_states, _panel_data = _share_build_source_snapshots(
            ls=ls,
            template=template,
            template_id=template_id,
            panel=panel,
            options=options,
            source=source,
            source_explicit=source_explicit,
            data_snap=data_snap,
            # #416 §5.6: the captured account has always reached the digest and
            # the response label; it must reach the BODY too.
            account=account,
            claude_account=claude_account,
        )
    except _SharePeriodError as exc:
        handler._respond_json(400, exc.payload)
        return
    except _share_source_rebuilding() as exc:
        sys.modules["_cctally_dashboard"]._send_source_rebuilding(handler, exc)
        return
    except ValueError as exc:
        _share_public_failure(handler, exc, phase="render provider", capability=True)
        return
    except Exception as exc:
        _share_public_failure(handler, exc, phase="render provider")
        return
    # TWO tuples, and the order is the whole point (#503 S3 §4). The digest
    # hashes what the BUILDERS produced; `render()` receives the toggled
    # versions. Reassigning `source_snaps` first — which is what this site
    # did — hands the digest a snapshot whose rows a render knob erased.
    digest_snaps = source_snaps
    source_snaps = tuple(
        _share_apply_content_toggles(item, options) for item in source_snaps
    )
    # FAIL CLOSED (#503 S1 F3). HTTP genuinely has an absent-field case, so
    # a default belongs here; it must resolve to anonymize, matching
    # /api/share/compose, which already defaulted closed. The kernel itself
    # has no default at all, so a fourth site cannot get this wrong.
    # No pre-scrub: the kernel's `render()` / `compose()` own the privacy
    # contract and require RAW snapshots (#503 S1). Pre-scrubbing here
    # renumbers aliases on the legacy path, and in the `source=all` branch it
    # merges two distinct projects that each mapped locally to `project-1`
    # into a single alias.
    try:
        if source == "all":
            body = ls.compose(
                tuple(
                    ls.ComposedSection(snap=item, drift_detected=False)
                    for item in source_snaps
                ),
                opts=ls.ComposeOptions(
                    title=_share_all_title(panel, source_snaps),
                    theme=options.get("theme", "light"), format=fmt,
                    no_branding=bool(options.get("no_branding", False)),
                    reveal_projects=reveal,
                ),
            )
        else:
            body = ls.render(
                source_snaps[0],
                format=fmt,
                theme=options.get("theme", "light"),
                branding=not options.get("no_branding", False),
                reveal_projects=reveal,
            )
    except Exception as exc:
        _share_public_failure(handler, exc, phase="render kernel")
        return
    content_type = {
        "md":   "text/markdown",
        "html": "text/html",
        "svg":  "image/svg+xml",
    }[fmt]

    # data_digest hashes a canonical projection of the BUILT, PRE-TOGGLE
    # snapshots — what the artifact is made of — and nothing else. NOT the
    # rendering toggles (theme / branding / reveal_projects / format /
    # show_chart / show_table), and NOT the wall clock or the raw provider
    # state. Used by the composer to detect "section data has drifted since
    # add-time" (spec §5.2 / §7.1); flipping anon-on-export must not register
    # as drift, since the underlying data is identical.
    try:
        # The projection is INSIDE the guard, matching the compose site.
        # `_share_digest_value` raises on a value it cannot serialize, and
        # `do_POST` has no exception guard of its own, so building the input
        # outside this `try` turned a projection failure into a dropped
        # connection instead of the empty digest the fallback promises.
        data_digest = ls._data_digest(_share_digest_input(
            panel=panel,
            template_id=template_id,
            source=source,
            snapshots=digest_snaps,
            account=account,
            claude_account=claude_account,
            ls=ls,
        ))
    except Exception:
        # Defensive: digest is non-blocking for the response — fall
        # back to an empty string and let the composer treat it as
        # "always drifted" rather than failing the whole render.
        data_digest = ""

    # #341 Task 4: the captured account + its reveal-aware anonymized label
    # (fail-closed via the kernel chokepoint). Present only when an account was
    # captured, so a legacy/account-agnostic share's response is byte-stable.
    account_label = _share_account_display_label(source, account, reveal=reveal)
    account_meta = {}
    if account is not None:
        account_meta["account"] = account
        if account_label is not None:
            account_meta["account_label"] = account_label
    # #960: echoed because an older server ignores the qualifier and answers
    # with the owner's figures; the client refuses a body without the echo.
    if claude_account is not None:
        account_meta["claude_account"] = claude_account
        if panel == "forecast":
            account_meta["source"] = source
            claude_label = source_snaps[0].subtitle
        else:
            claude_label = _share_account_display_label(
                "claude", claude_account, reveal=reveal)
        if claude_label is not None:
            account_meta["claude_account_label"] = claude_label

    # #503 S1 B1 — does this export contain project names at all?
    #
    # The share modal's status line said "Export will show real project names"
    # on every panel. Some renders produce artifacts that are byte-identical in
    # both privacy modes apart from the `anonymized:` frontmatter line, so on
    # those the line was making a false statement — and a warning users learn to
    # disregard on Forecast is one they may disregard on Projects. The client
    # renders a third, neutral state from this flag.
    #
    # Which renders those are is derived per render from the snapshot in hand,
    # never counted or listed: it depends on the data the panel actually holds,
    # and it varies within a single panel. Do not state a number here.
    #
    # ADDITIVE per `docs/cli-contract.md`: an optional key does not bump a
    # schema version, and consumers must tolerate unknown keys. Derived from
    # the same RAW snapshots the renderer was just handed, through the kernel's
    # `_map_project_display` enumeration — never from a panel list, which would
    # be a second source of truth and wrong at template granularity.
    has_project_names = any(
        ls.has_project_identities(item) for item in source_snaps)

    handler._respond_json(200, {
        "body": body,
        "content_type": content_type,
        "has_project_names": has_project_names,
        "snapshot": {
            "kernel_version": ls.KERNEL_VERSION,
            "panel": panel,
            "template_id": template_id,
            "options": options,
            "generated_at": _share_now_utc_iso(),
            "data_digest": data_digest,
            "data_digest_version": _SHARE_DATA_DIGEST_VERSION,
            **({"source": source} if source_explicit else {}),
            **account_meta,
        },
    })

# ---- /api/share/compose — stitch many basket sections (spec §5.3) ----

def _handle_share_compose_post_impl(handler) -> None:
    """Stitch multiple panel sections into one composed document.

    Recipe-only. The server re-renders every section from its
    ``(panel, template_id, options)`` recipe — never accepting a client-
    supplied ``body``. Per-section drift detection compares the fresh
    ``data_digest`` against the client's ``data_digest_at_add``;
    mismatches surface as ``section_results[i].drift_detected = true``
    for the composer's "Outdated" badge.

    Spec §5.3, §10.3. CSRF-gated.
    """
    if not handler._check_origin_csrf():
        return
    try:
        length = int(handler.headers.get("Content-Length", "0") or "0")
    except ValueError:
        length = 0
    if length > _SHARE_POST_MAX_BYTES:
        # #279 S1 F3: bound the body before reading it (memory/slow-loris).
        # length == 0 stays allowed below (empty body -> {}); cap only the top.
        handler._respond_json(400, {"error": "body too large (max 64 KiB)"})
        return
    try:
        raw = handler.rfile.read(length) if length > 0 else b""
        req = json.loads(raw) if raw else {}
    except (ValueError, json.JSONDecodeError):
        handler._respond_json(400, {"error": "malformed json"})
        return
    if not isinstance(req, dict):
        handler._respond_json(400, {"error": "expected JSON object"})
        return

    title = req.get("title")
    theme = req.get("theme", "light")
    fmt = req.get("format", "html")
    no_branding = bool(req.get("no_branding", False))
    try:
        reveal_projects = _share_json_bool(req, "reveal_projects")
    except TypeError:
        handler._respond_json(400, {
            "error": "reveal_projects must be a boolean",
            "field": "reveal_projects",
        })
        return
    sections_in = req.get("sections")
    if not isinstance(title, str) or not title:
        handler._respond_json(400, {"error": "missing title", "field": "title"})
        return
    if theme not in ("light", "dark"):
        handler._respond_json(400, {"error": f"unknown theme: {theme!r}",
                                  "field": "theme"})
        return
    if fmt not in ("md", "html", "svg"):
        handler._respond_json(400, {"error": f"unknown format: {fmt!r}",
                                  "field": "format"})
        return
    if not isinstance(sections_in, list) or not sections_in:
        handler._respond_json(400, {
            "error": "sections must be a non-empty array",
            "field": "sections",
        })
        return

    tpl_mod = handler._share_load_templates_module()
    ls = _share_load_lib()
    snap_ref = type(handler).snapshot_ref
    data_snap = snap_ref.get() if snap_ref is not None else None
    # Resolve display_tz from config once (client `ShareOptions`
    # does not carry it); applied to every section's options below
    # so daily panel rebuilds and per-day cross-tab cells bucket in
    # the user's display tz, not UTC. Resolved to a CONCRETE IANA zone
    # (#503 S2 D7) so no section states the token `local` as its zone.
    composite_display_tz = _share_resolved_display_tz()

    composed_sections: list = []
    section_results: list[dict] = []

    for idx, sec in enumerate(sections_in):
        if not isinstance(sec, dict):
            handler._respond_json(400, {
                "error": f"sections[{idx}] must be an object",
                "field": f"sections[{idx}]",
            })
            return
        # Explicit: client-supplied `body` and `content_type` are
        # silently IGNORED. This is the privacy chokepoint — the
        # regression test in tests/test_api_share.py guards it.
        snap_recipe = sec.get("snapshot") or {}
        panel = snap_recipe.get("panel")
        template_id = snap_recipe.get("template_id")
        sec_opts = snap_recipe.get("options") or {}
        digest_at_add = snap_recipe.get("data_digest_at_add") or ""
        try:
            source, source_explicit = _share_source_selection(
                {"source": snap_recipe["source"]}
                if "source" in snap_recipe else {}
            )
            # #416 §5.6: a section that captured an account must be BODY-scoped
            # to it, exactly as the render path is. Absent (every section the
            # shipped composer posts today) → account-agnostic and byte-stable;
            # malformed → the same fail-closed rejection as `source`.
            section_account = _share_account_selection(snap_recipe)
            section_claude_account = _share_claude_account_selection(
                snap_recipe, panel=panel, source=source)
        except ValueError:
            handler._respond_json(400, {
                "code": "source_capability_unavailable",
                "error": "source capability unavailable",
            })
            return
        if (not isinstance(panel, str)
                or panel not in tpl_mod.SHARE_CAPABLE_PANELS):
            handler._respond_json(400, {
                "error": (
                    f"sections[{idx}].snapshot.panel invalid: {panel!r}"
                ),
                "field": f"sections[{idx}].snapshot.panel",
            })
            return
        try:
            template = tpl_mod.get_template(template_id)
        except KeyError:
            handler._respond_json(400, {
                "error": (
                    f"sections[{idx}].snapshot.template_id "
                    f"unknown: {template_id!r}"
                ),
                "field": f"sections[{idx}].snapshot.template_id",
            })
            return
        if template.panel != panel:
            handler._respond_json(400, {
                "error": (f"sections[{idx}].snapshot.template_id "
                          f"{template_id!r} belongs to panel "
                          f"{template.panel!r}, not {panel!r}"),
                "field": f"sections[{idx}].snapshot.template_id",
            })
            return

        # Force the composite reveal_projects across every section
        # (spec §8.5: per-section anon at add-time is ignored at compose).
        composite_opts = {**sec_opts, "reveal_projects": reveal_projects,
                          "theme": theme, "format": fmt,
                          "no_branding": no_branding}
        # Not `setdefault`: a section that arrived carrying its own
        # `display_tz` is carrying a TOKEN, which must be resolved too.
        composite_opts["display_tz"] = (
            _share_resolved_display_tz(sec_opts["display_tz"])
            if isinstance(sec_opts.get("display_tz"), str) and sec_opts["display_tz"]
            else composite_display_tz
        )
        try:
            source_snaps, _source_states, _panel_data = _share_build_source_snapshots(
                ls=ls,
                template=template,
                template_id=template_id,
                panel=panel,
                options=composite_opts,
                source=source,
                source_explicit=source_explicit,
                data_snap=data_snap,
                account=section_account,
                claude_account=section_claude_account,
            )
        except _SharePeriodError as exc:
            handler._respond_json(400, {
                "error": f"sections[{idx}]: {exc.payload['error']}",
                "field": f"sections[{idx}].snapshot.{exc.payload['field']}",
            })
            return
        except _share_source_rebuilding() as exc:
            sys.modules["_cctally_dashboard"]._send_source_rebuilding(
                handler, exc)
            return
        except ValueError as exc:
            _share_public_failure(
                handler, exc, phase=f"compose section {idx} provider", capability=True,
            )
            return
        except Exception as exc:
            _share_public_failure(
                handler, exc, phase=f"compose section {idx} provider",
            )
            return
        # Same content toggles as the single-section render path, and the
        # same two-tuple ordering (#503 S3 §4): `digest_snaps` is what the
        # builders produced, `source_snaps` is what `compose()` renders.
        # Per-section `show_chart`/`show_table` from the basket
        # recipe are applied here; the composite anon flag is
        # already merged into composite_opts upstream.
        digest_snaps = source_snaps
        source_snaps = tuple(
            _share_apply_content_toggles(item, composite_opts)
            for item in source_snaps
        )
        # No pre-scrub (#503 S1): `compose()` prepares every section itself,
        # under one merged alias namespace. Scrubbing per section here is what
        # made `project-1` denote a different project in each section.
        #
        # The digest below is unaffected by the removal, and the reason has
        # changed with version 2. `_share_digest_input` now reads `title`,
        # `subtitle`, `columns`, `rows`, `chart`, `totals` and `notes` off each
        # snapshot, labels included — so the claim can no longer rest on "it
        # never reads a label". It rests on ORDER instead: the digest hashes
        # `digest_snaps`, the snapshots the builders produced, and every
        # anonymization happens later inside `compose()`. Nothing scrubbed can
        # reach the digest, so no basket section spuriously reads "Outdated".

        # Defensive: digest is non-blocking metadata — fall back to
        # "" on failure rather than 500-ing the whole compose
        # (mirrors the render handler at bin/cctally:33402-33408).
        try:
            digest_now = ls._data_digest(_share_digest_input(
                panel=panel,
                template_id=template_id,
                source=source,
                snapshots=digest_snaps,
                ls=ls,
                # #341 Task 4: carry the section's captured account so a
                # focus-changed section re-digests as drift (matching render).
                account=section_account,
                claude_account=section_claude_account,
            ))
        except Exception:
            digest_now = ""
        # Two digests are comparable only when they mean the same thing
        # (#503 S3 §4). A section stored before `_SHARE_DATA_DIGEST_VERSION`
        # existed, or under an older one, is NOT COMPARABLE — and not
        # comparable is not drifted, so it carries no badge rather than a
        # spurious "Outdated" the user cannot clear. An absent field is the
        # legacy case and reads as not comparable, which is the fail-safe
        # direction: it under-reports drift once instead of over-reporting it
        # for every stored section.
        digest_comparable = (
            snap_recipe.get("data_digest_version_at_add")
            == _SHARE_DATA_DIGEST_VERSION
        )
        drift_detected = digest_comparable and digest_now != digest_at_add
        composed_sections.extend(
            ls.ComposedSection(snap=item, drift_detected=drift_detected)
            for item in source_snaps
        )
        identity = {}
        if panel == "forecast" and section_claude_account is not None:
            identity["claude_account"] = section_claude_account
            if section_account is not None:
                identity["account"] = section_account
        section_results.append({
            **identity,
            "snapshot_id": f"{idx:02d}",
            "source": source,
            "drift_detected": drift_detected,
            "data_digest_at_add": digest_at_add,
            "data_digest_now": digest_now,
            # ADDITIVE (docs/cli-contract.md): a consumer that does not know
            # this key keeps reading `drift_detected`, which is already
            # false whenever this is false.
            "digest_comparable": digest_comparable,
            "data_digest_version": _SHARE_DATA_DIGEST_VERSION,
        })

    compose_opts = ls.ComposeOptions(
        title=title, theme=theme, format=fmt,
        no_branding=no_branding, reveal_projects=reveal_projects,
    )
    try:
        body = ls.compose(tuple(composed_sections), opts=compose_opts)
    except Exception as exc:
        _share_public_failure(handler, exc, phase="compose kernel")
        return

    content_type = {
        "md":   "text/markdown",
        "html": "text/html",
        "svg":  "image/svg+xml",
    }[fmt]
    handler._respond_json(200, {
        "body": body,
        "content_type": content_type,
        "snapshot": {
            "kernel_version": ls.KERNEL_VERSION,
            "composed_at": _share_now_utc_iso(),
            "section_results": section_results,
        },
    })

# ---- /api/share/presets — saved-recipe CRUD (spec §5.1, §11.3) ----
#
# GET    /api/share/presets                       → list, grouped by panel
# POST   /api/share/presets                       → upsert (panel, name)
# DELETE /api/share/presets/{panel}/{name}        → remove one preset
#
# Persistence: `config.json` under `share.presets[<panel>][<name>]` so
# the CLI can read them later (CLI consumer is designed for, not
# shipped — out of scope per spec §15). GET is unauthenticated like
# `/api/share/templates`; POST + DELETE go through `_check_origin_csrf`
# (same gate as `/api/sync`, `/api/settings`, `/api/alerts/test`).
# Write discipline: `config_writer_lock` + `_load_config_unlocked` +
# `save_config` (atomic `os.replace`). Never call `load_config` from
# inside the writer lock — `fcntl.flock` is per-fd and would
# self-deadlock; see `_cmd_config_set` for the established pattern.

def _handle_share_presets_get_impl(handler) -> None:
    """List saved share presets, grouped by panel (spec §5.1, §11.3).

    Read-only — no CSRF gate. `config.json` may not contain the
    `share.presets` key on first run; returns `{"presets": {}}` then.
    """
    cfg = sys.modules["cctally"].load_config()
    presets = (cfg.get("share") or {}).get("presets") or {}
    # Old records predate S4. Resolve them as Claude on read without mutating
    # config (a GET must remain read-only).
    resolved = {
        panel: {
            name: ({**record, "source": record.get("source", "claude")}
                   if isinstance(record, dict) else record)
            for name, record in bucket.items()
        }
        for panel, bucket in presets.items() if isinstance(bucket, dict)
    }
    handler._respond_json(200, {"presets": resolved})

def _handle_share_presets_post_impl(handler) -> None:
    """Create or overwrite a preset (idempotent on `(panel, name)`).

    Body: ``{panel, name, template_id, options}``. CSRF-gated.

    Persistence is a read-modify-write under ``config_writer_lock`` +
    ``_load_config_unlocked``. The plain ``load_config`` would
    self-deadlock on the same fcntl.flock fd; see the CLAUDE.md
    config-write invariant and `_cmd_config_set` for the canonical
    pattern.
    """
    if not handler._check_origin_csrf():
        return
    try:
        length = int(handler.headers.get("Content-Length", "0") or "0")
    except ValueError:
        length = 0
    if length > _SHARE_POST_MAX_BYTES:
        # #279 S1 F3: bound the body before reading it (memory/slow-loris).
        # length == 0 stays allowed below (empty body -> {}); cap only the top.
        handler._respond_json(400, {"error": "body too large (max 64 KiB)"})
        return
    try:
        raw = handler.rfile.read(length) if length > 0 else b""
        req = json.loads(raw) if raw else {}
    except (ValueError, json.JSONDecodeError):
        handler._respond_json(400, {"error": "malformed json"})
        return
    if not isinstance(req, dict):
        handler._respond_json(400, {"error": "expected JSON object"})
        return
    panel = req.get("panel")
    name = req.get("name")
    template_id = req.get("template_id")
    options = req.get("options")
    try:
        source, _ = _share_source_selection(req)
    except ValueError:
        handler._respond_json(400, {
            "code": "source_capability_unavailable",
            "error": "source capability unavailable",
        })
        return
    if not isinstance(panel, str) or not panel:
        handler._respond_json(400, {
            "error": "missing or non-string panel",
            "field": "panel",
        })
        return
    tpl_mod = handler._share_load_templates_module()
    if panel not in tpl_mod.SHARE_CAPABLE_PANELS:
        handler._respond_json(400, {
            "error": f"unknown share panel: {panel!r}",
            "field": "panel",
        })
        return
    if not isinstance(name, str) or not name or "/" in name or len(name) > 64:
        handler._respond_json(400, {
            "error": "name must be 1-64 chars and contain no '/'",
            "field": "name",
        })
        return
    if not isinstance(template_id, str) or not template_id:
        handler._respond_json(400, {
            "error": "missing or non-string template_id",
            "field": "template_id",
        })
        return
    try:
        template = tpl_mod.get_template(template_id)
    except KeyError:
        handler._respond_json(400, {
            "error": f"unknown template_id: {template_id!r}",
            "field": "template_id",
        })
        return
    if template.panel != panel:
        handler._respond_json(400, {
            "error": (
                f"template_id {template_id!r} belongs to panel "
                f"{template.panel!r}, not {panel!r}"
            ),
            "field": "template_id",
        })
        return
    if not isinstance(options, dict):
        handler._respond_json(400, {
            "error": "options must be an object",
            "field": "options",
        })
        return

    # #503 S3 §1. Absent means false, which is the fail-safe direction and is
    # what makes this compatible with a caller written before the field
    # existed: an unwitting save can no longer destroy a stored recipe.
    try:
        overwrite = _share_json_bool(req, "overwrite")
    except TypeError:
        handler._respond_json(400, {
            "error": "overwrite must be a boolean", "field": "overwrite",
        })
        return

    saved_at = _share_now_utc_iso()
    record = {
        "template_id": template_id, "options": options,
        "source": source, "saved_at": saved_at,
    }

    # The OUTCOME is decided under the lock; the RESPONSE is written after it.
    # `config_writer_lock` is a cross-process `fcntl.flock`, and a client that
    # reads its socket slowly would otherwise hold it for the length of that
    # write, blocking every other config writer in every other process.
    conflict = False
    with sys.modules["cctally"].config_writer_lock():
        cfg = _load_config_unlocked()
        share = cfg.setdefault("share", {})
        presets = share.setdefault("presets", {})
        panel_bucket = presets.setdefault(panel, {})
        # Decided INSIDE the writer lock (spec §1): a client-side name-list
        # preflight can go stale between its GET and this write, so the
        # preflight is an optimisation and this is the authority. Nothing is
        # persisted on this branch — `save_config` is the only writer.
        if name in panel_bucket and not overwrite:
            conflict = True
        else:
            panel_bucket[name] = record
            save_config(cfg)
    if conflict:
        handler._respond_json(409, _SHARE_PRESET_CONFLICT("name", name))
        return
    handler._respond_json(200, {"panel": panel, "name": name, **record})


# The one conflict body both preset mutations answer with (spec §1). Stable
# machine-readable `code`, the offending field, and a message that names only
# the preset the caller already sent.
def _SHARE_PRESET_CONFLICT(field: str, name: str) -> dict:
    return {
        "code": "preset_name_conflict",
        "error": f"a preset named {name!r} already exists",
        "field": field,
    }


def _share_preset_name_error(field: str) -> dict:
    return {
        "error": "name must be 1-64 chars and contain no '/'",
        "field": field,
    }


def _handle_share_presets_rename_post_impl(handler) -> None:
    """Rename a preset atomically, keeping its identity (#503 S3 §1).

    Body: ``{panel, from_name, to_name, overwrite}``. CSRF-gated.

    Rename was not an operation: the client issued ``savePreset`` then
    ``deletePreset``, rebuilding the record from the four fields it happened
    to hold. That dropped ``source`` (the server defaults it to ``claude``,
    so a renamed Codex preset started showing a Claude chip), reset
    ``saved_at`` even though the recipe had not changed, and silently
    overwrote any preset already holding the target name.

    So this MOVES THE STORED RECORD WHOLE — ``bucket[to] = bucket.pop(from)``
    — under ONE ``config_writer_lock`` with one ``save_config``. Nothing
    reconstructs the record, so every field it carries survives, including
    fields added later.

    A self-rename is rejected explicitly: a move-then-delete on one key
    deletes the record, and the client-side guard is not sufficient because
    this endpoint is independently reachable.

    Write discipline is the presets POST's: ``config_writer_lock`` +
    ``_load_config_unlocked`` + ``save_config``. Never ``load_config`` inside
    the lock — ``fcntl.flock`` is per-fd and self-deadlocks.
    """
    if not handler._check_origin_csrf():
        return
    try:
        length = int(handler.headers.get("Content-Length", "0") or "0")
    except ValueError:
        length = 0
    if length > _SHARE_POST_MAX_BYTES:
        handler._respond_json(400, {"error": "body too large (max 64 KiB)"})
        return
    try:
        raw = handler.rfile.read(length) if length > 0 else b""
        req = json.loads(raw) if raw else {}
    except (ValueError, json.JSONDecodeError):
        handler._respond_json(400, {"error": "malformed json"})
        return
    if not isinstance(req, dict):
        handler._respond_json(400, {"error": "expected JSON object"})
        return

    panel = req.get("panel")
    from_name = req.get("from_name")
    to_name = req.get("to_name")
    try:
        overwrite = _share_json_bool(req, "overwrite")
    except TypeError:
        handler._respond_json(400, {
            "error": "overwrite must be a boolean", "field": "overwrite",
        })
        return

    if not isinstance(panel, str) or not panel:
        handler._respond_json(400, {
            "error": "missing or non-string panel",
            "field": "panel",
        })
        return
    tpl_mod = handler._share_load_templates_module()
    if panel not in tpl_mod.SHARE_CAPABLE_PANELS:
        handler._respond_json(400, {
            "error": f"unknown share panel: {panel!r}",
            "field": "panel",
        })
        return
    for value, field in ((from_name, "from_name"), (to_name, "to_name")):
        if (not isinstance(value, str) or not value
                or "/" in value or len(value) > 64):
            handler._respond_json(400, _share_preset_name_error(field))
            return
    if from_name == to_name:
        handler._respond_json(400, {
            "error": "from_name and to_name are the same preset",
            "field": "to_name",
        })
        return

    # Outcome decided under the lock, response written after it — the same
    # rule the save handler above states, for the same reason.
    outcome = "ok"
    record = None
    with sys.modules["cctally"].config_writer_lock():
        cfg = _load_config_unlocked()
        share = cfg.get("share") or {}
        presets = share.get("presets") or {}
        panel_bucket = presets.get(panel) or {}
        if from_name not in panel_bucket:
            outcome = "missing"
        # The target is checked under the SAME lock that performs the move,
        # so two renames racing onto one name cannot both win.
        elif to_name in panel_bucket and not overwrite:
            outcome = "conflict"
        else:
            record = panel_bucket.pop(from_name)
            panel_bucket[to_name] = record
            save_config(cfg)
    if outcome == "missing":
        handler._respond_json(404, {"error": "no such preset"})
        return
    if outcome == "conflict":
        handler._respond_json(409, _SHARE_PRESET_CONFLICT("to_name", to_name))
        return
    handler._respond_json(200, {
        "panel": panel, "name": to_name,
        **(record if isinstance(record, dict) else {"record": record}),
    })

def _handle_share_presets_delete_impl(handler) -> None:
    """Remove a preset by `(panel, name)`.

    Path: ``/api/share/presets/{panel}/{name}``. Missing → 404 so
    DELETE stays meaningful for idempotency-aware clients. CSRF-gated.
    """
    if not handler._check_origin_csrf():
        return
    import urllib.parse as _urlparse
    # Strip the query string defensively; the spec only uses path
    # segments but a stray "?" shouldn't poison the name token.
    path_only = handler.path.split("?", 1)[0]
    parts = path_only.split("/")
    # Expected: ["", "api", "share", "presets", "<panel>", "<name>"]
    if (
        len(parts) != 6
        or parts[1] != "api"
        or parts[2] != "share"
        or parts[3] != "presets"
        or not parts[4]
        or not parts[5]
    ):
        handler._respond_json(400, {"error": "malformed delete path"})
        return
    panel = _urlparse.unquote(parts[4])
    name = _urlparse.unquote(parts[5])
    # Outcome decided under the lock, response written after it — the same
    # rule the save and rename handlers state, for the same reason.
    missing = False
    with sys.modules["cctally"].config_writer_lock():
        cfg = _load_config_unlocked()
        share = cfg.get("share") or {}
        presets = share.get("presets") or {}
        panel_bucket = presets.get(panel) or {}
        if name not in panel_bucket:
            missing = True
        else:
            del panel_bucket[name]
            # Tidy empty buckets so GET stays clean.
            if not panel_bucket:
                presets.pop(panel, None)
            save_config(cfg)
    if missing:
        handler._respond_json(404, {"error": "no such preset"})
        return
    handler.send_response(204)
    handler.send_header("Content-Length", "0")
    handler.end_headers()

# ---- /api/share/history — export-recipe ring buffer (spec §5.1, §11.4) ----
#
# GET    /api/share/history  → list (newest last) of last 20 export recipes
# POST   /api/share/history  → append; server-side FIFO trim to 20
# DELETE /api/share/history  → clear the entire buffer
#
# Persisted under `share.history` in `config.json`. Write discipline
# matches the presets handlers above: `config_writer_lock` +
# `_load_config_unlocked` + `save_config`. GET is unauthenticated
# like `/api/share/templates`; POST + DELETE go through
# `_check_origin_csrf`. The frontend posts fire-and-forget after
# every successful export — history failures are non-fatal.

# #503 S3 §3 — a history row is a discriminated union on `kind`.
#
# `"panel"` is every field the row has always carried. `"composed"` is one
# multi-section export: `panel: null`, a bounded `sections[]`, and the
# composite knobs. There is NO migration and none is needed: a missing `kind`
# READS as `"panel"` (normalized in the GET response only, never written
# back), and a composed row's `panel: null` makes an older client's
# `h.panel === panel` filter false, so it hides the row rather than
# mis-rendering it. `docs/share-gotchas.md` records that `share.*` keys need
# no formal migration; this shape keeps that true.
_SHARE_HISTORY_KINDS = ("panel", "composed")

# Twenty is the composer basket cap, so a composed row is bounded by
# construction — this is the server saying so rather than trusting it.
_SHARE_HISTORY_COMPOSED_MAX_SECTIONS = 20

# The fields that belong to exactly one branch. A row carrying the other
# branch's fields is rejected rather than silently half-read.
_SHARE_HISTORY_PANEL_ONLY_FIELDS = ("template_id", "options", "source",
                                    "account", "claude_account")
_SHARE_HISTORY_COMPOSED_ONLY_FIELDS = ("sections", "composite")


class _ShareHistoryError(ValueError):
    """Carry a 400 envelope out of the history validators."""

    def __init__(self, payload: Mapping):
        super().__init__(str(payload.get("error", "invalid history row")))
        self.payload = dict(payload)


def _share_history_read_kind(record) -> str:
    """The branch a STORED row belongs to. Absent is the legacy panel row."""
    if not isinstance(record, Mapping):
        return "panel"
    kind = record.get("kind")
    return kind if kind in _SHARE_HISTORY_KINDS else "panel"


def _share_history_normalize_record(record):
    """The read-side shape of one stored row (response only, never written).

    A panel row keeps its S4 `source` default; a composed row has no
    top-level source to default, and inventing one would put a provider
    label on a document that has one per section.
    """
    if not isinstance(record, Mapping):
        return record
    kind = _share_history_read_kind(record)
    if kind == "composed":
        return {**record, "kind": "composed", "panel": record.get("panel")}
    return {**record, "kind": "panel",
            "source": record.get("source", "claude")}


def _share_history_validate_section(tpl_mod, sec, idx: int) -> dict:
    """One composed section, held to the same invariants a panel row is."""
    field = f"sections[{idx}]"
    if not isinstance(sec, Mapping):
        raise _ShareHistoryError({
            "error": f"{field} must be an object", "field": field})
    panel = sec.get("panel")
    template_id = sec.get("template_id")
    options = sec.get("options")
    if options is None:
        options = {}
    if not isinstance(panel, str) or panel not in tpl_mod.SHARE_CAPABLE_PANELS:
        raise _ShareHistoryError({
            "error": f"unknown share panel: {panel!r}",
            "field": f"{field}.panel"})
    if not isinstance(template_id, str) or not template_id:
        raise _ShareHistoryError({
            "error": "missing or non-string template_id",
            "field": f"{field}.template_id"})
    try:
        template = tpl_mod.get_template(template_id)
    except KeyError:
        raise _ShareHistoryError({
            "error": f"unknown template_id: {template_id!r}",
            "field": f"{field}.template_id"}) from None
    if template.panel != panel:
        raise _ShareHistoryError({
            "error": (f"template_id {template_id!r} belongs to panel "
                      f"{template.panel!r}, not {panel!r}"),
            "field": f"{field}.template_id"})
    if not isinstance(options, Mapping):
        raise _ShareHistoryError({
            "error": "options must be an object",
            "field": f"{field}.options"})
    try:
        source, _ = _share_source_selection(dict(sec))
    except ValueError:
        raise _ShareHistoryError({
            "code": "source_capability_unavailable",
            "error": "source capability unavailable",
            "field": f"{field}.source"}) from None
    try:
        account = _share_account_selection(dict(sec))
    except ValueError:
        raise _ShareHistoryError({
            "error": "malformed account key",
            "field": f"{field}.account"}) from None
    try:
        claude_account = _share_claude_account_selection(
            sec, panel=panel, source=source)
    except ValueError:
        raise _ShareHistoryError({
            "code": "source_capability_unavailable",
            "error": "source capability unavailable",
            "field": f"{field}.claude_account"}) from None
    return {
        "panel": panel, "template_id": template_id,
        "options": dict(options), "source": source,
        **({"account": account} if account is not None else {}),
        **({"claude_account": claude_account}
           if claude_account is not None else {}),
    }


def _share_history_validate_composite(composite) -> dict:
    """The composite knobs a composed row states about the document."""
    if composite is None:
        composite = {}
    if not isinstance(composite, Mapping):
        raise _ShareHistoryError({
            "error": "composite must be an object", "field": "composite"})
    title = composite.get("title")
    if not isinstance(title, str) or not title or len(title) > 200:
        raise _ShareHistoryError({
            "error": "composite.title must be 1-200 chars",
            "field": "composite.title"})
    theme = composite.get("theme", "light")
    if theme not in ("light", "dark"):
        raise _ShareHistoryError({
            "error": f"unknown theme: {theme!r}", "field": "composite.theme"})
    knobs = {}
    for key in ("reveal_projects", "no_branding"):
        value = composite.get(key, False)
        if not isinstance(value, bool):
            raise _ShareHistoryError({
                "error": f"composite.{key} must be a boolean",
                "field": f"composite.{key}"})
        knobs[key] = value
    return {"title": title, "theme": theme, **knobs}


def _handle_share_history_get_impl(handler) -> None:
    """Return the recent-shares ring buffer (newest last, spec §11.4)."""
    cfg = sys.modules["cctally"].load_config()
    history = (cfg.get("share") or {}).get("history") or []
    handler._respond_json(200, {"history": [
        _share_history_normalize_record(record) for record in history
    ]})

def _handle_share_history_post_impl(handler) -> None:
    """Append a recipe to the ring buffer; FIFO trim to 20.

    Body: ``{panel, template_id, options, format, destination}``. The
    server stamps ``recipe_id`` (random hex) and ``exported_at``
    (UTC ISO-8601) so the client doesn't need a clock or a UUID lib.
    CSRF-gated. Read-modify-write under ``config_writer_lock`` —
    same pattern as the presets POST.
    """
    if not handler._check_origin_csrf():
        return
    try:
        length = int(handler.headers.get("Content-Length", "0") or "0")
    except ValueError:
        length = 0
    if length > _SHARE_POST_MAX_BYTES:
        # #279 S1 F3: bound the body before reading it (memory/slow-loris).
        # length == 0 stays allowed below (empty body -> {}); cap only the top.
        handler._respond_json(400, {"error": "body too large (max 64 KiB)"})
        return
    try:
        raw = handler.rfile.read(length) if length > 0 else b""
        req = json.loads(raw) if raw else {}
    except (ValueError, json.JSONDecodeError):
        handler._respond_json(400, {"error": "malformed json"})
        return
    if not isinstance(req, dict):
        handler._respond_json(400, {"error": "expected JSON object"})
        return
    # #503 S3 §3. An absent `kind` is the legacy panel row and validates
    # exactly as it always has; an unknown value is refused rather than
    # silently filed as one of the two branches.
    kind = req.get("kind", "panel")
    if kind not in _SHARE_HISTORY_KINDS:
        handler._respond_json(400, {
            "error": f"unknown history kind: {kind!r}",
            "field": "kind",
        })
        return
    tpl_mod = handler._share_load_templates_module()
    if kind == "composed":
        try:
            record = _share_history_composed_record(tpl_mod, req)
        except _ShareHistoryError as exc:
            handler._respond_json(400, exc.payload)
            return
        _share_history_append(handler, record)
        return
    for field in _SHARE_HISTORY_COMPOSED_ONLY_FIELDS:
        if field in req:
            handler._respond_json(400, {
                "error": f"{field} belongs to a composed row",
                "field": field,
            })
            return
    panel = req.get("panel")
    template_id = req.get("template_id")
    options = req.get("options") or {}
    # `fmt` and `destination` are read below from
    # `_share_history_advisory_strings(req)`, which validates them.
    try:
        source, _ = _share_source_selection(req)
        account = _share_account_selection(req)
        claude_account = _share_claude_account_selection(
            req, panel=panel, source=source)
    except ValueError:
        handler._respond_json(400, {
            "code": "source_capability_unavailable",
            "error": "source capability unavailable",
        })
        return
    if not isinstance(panel, str) or not panel:
        handler._respond_json(400, {
            "error": "missing or non-string panel",
            "field": "panel",
        })
        return
    if panel not in tpl_mod.SHARE_CAPABLE_PANELS:
        handler._respond_json(400, {
            "error": f"unknown share panel: {panel!r}",
            "field": "panel",
        })
        return
    if not isinstance(template_id, str) or not template_id:
        handler._respond_json(400, {
            "error": "missing or non-string template_id",
            "field": "template_id",
        })
        return
    try:
        template = tpl_mod.get_template(template_id)
    except KeyError:
        handler._respond_json(400, {
            "error": f"unknown template_id: {template_id!r}",
            "field": "template_id",
        })
        return
    if template.panel != panel:
        handler._respond_json(400, {
            "error": (
                f"template_id {template_id!r} belongs to panel "
                f"{template.panel!r}, not {panel!r}"
            ),
            "field": "template_id",
        })
        return
    if not isinstance(options, dict):
        handler._respond_json(400, {
            "error": "options must be an object",
            "field": "options",
        })
        return
    try:
        fmt, destination = _share_history_advisory_strings(req)
    except _ShareHistoryError as exc:
        handler._respond_json(400, exc.payload)
        return

    record = {
        "recipe_id": _share_history_recipe_id(),
        "kind": "panel",
        "panel": panel,
        "template_id": template_id,
        "options": options,
        "source": source,
        **({"account": account} if account is not None else {}),
        **({"claude_account": claude_account}
           if claude_account is not None else {}),
        "format": fmt,
        "destination": destination,
        "exported_at": _share_now_utc_iso(),
    }
    _share_history_append(handler, record)


def _share_history_advisory_strings(req: Mapping) -> tuple:
    """`format` and `destination` — display hints, not contracts.

    Any non-empty string is accepted; the frontend uses them only as row
    labels in the dropdown. None/missing is allowed (mirrors how the CLI
    doesn't always know which destination produced the export).
    """
    values = []
    for field in ("format", "destination"):
        value = req.get(field)
        if value is not None and not isinstance(value, str):
            raise _ShareHistoryError({
                "error": f"{field} must be a string if provided",
                "field": field,
            })
        values.append(value)
    return tuple(values)


def _share_history_composed_record(tpl_mod, req: Mapping) -> dict:
    """Validate and build ONE composed history row (#503 S3 §3).

    Every section is held to exactly the invariants a panel row is — panel
    membership, template ownership, options shape, source and account —
    applied per section, because a section that would 400 on replay is the
    same poisoned dropdown row a bad panel row would be.
    """
    for field in _SHARE_HISTORY_PANEL_ONLY_FIELDS:
        if field in req:
            raise _ShareHistoryError({
                "error": f"{field} belongs to a panel row",
                "field": field,
            })
    panel = req.get("panel")
    if panel is not None:
        raise _ShareHistoryError({
            "error": "a composed row carries no panel",
            "field": "panel",
        })
    sections_in = req.get("sections")
    if (not isinstance(sections_in, list) or not sections_in
            or len(sections_in) > _SHARE_HISTORY_COMPOSED_MAX_SECTIONS):
        raise _ShareHistoryError({
            "error": (
                "sections must hold 1-"
                f"{_SHARE_HISTORY_COMPOSED_MAX_SECTIONS} entries"
            ),
            "field": "sections",
        })
    sections = [
        _share_history_validate_section(tpl_mod, sec, idx)
        for idx, sec in enumerate(sections_in)
    ]
    composite = _share_history_validate_composite(req.get("composite"))
    fmt, destination = _share_history_advisory_strings(req)
    return {
        "recipe_id": _share_history_recipe_id(),
        "kind": "composed",
        # EXPLICIT null, not an absent key: it is what makes an older
        # client's `h.panel === panel` filter hide this row.
        "panel": None,
        "sections": sections,
        "composite": composite,
        "format": fmt,
        "destination": destination,
        "exported_at": _share_now_utc_iso(),
    }


def _share_history_append(handler, record: dict) -> None:
    """Append one row to the ring buffer and answer with it.

    Write discipline matches the presets handlers: `config_writer_lock` +
    `_load_config_unlocked` + `save_config`.
    """
    with sys.modules["cctally"].config_writer_lock():
        cfg = _load_config_unlocked()
        share = cfg.setdefault("share", {})
        history = share.setdefault("history", [])
        history.append(record)
        # Ring buffer: trim from the front so the newest is always
        # last. `del history[:n]` keeps the same list instance, so
        # callers holding a reference (none in this scope, but a
        # safe invariant) see the same object mutated in place.
        _ring_cap = sys.modules["cctally"]._SHARE_HISTORY_RING_CAP
        if len(history) > _ring_cap:
            del history[: len(history) - _ring_cap]
        save_config(cfg)
    handler._respond_json(200, record)

def _handle_share_history_delete_impl(handler) -> None:
    """Empty the share-history ring buffer (spec §11.4)."""
    if not handler._check_origin_csrf():
        return
    with sys.modules["cctally"].config_writer_lock():
        cfg = _load_config_unlocked()
        share = cfg.get("share")
        if isinstance(share, dict) and "history" in share:
            share["history"] = []
            save_config(cfg)
    handler.send_response(204)
    handler.send_header("Content-Length", "0")
    handler.end_headers()
