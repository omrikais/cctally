"""TUI subsystem for cctally (live terminal dashboard).

Eager I/O sibling: bin/cctally loads this at startup. Owns the entire
``cctally tui`` user-facing surface plus the shared dataclasses used
by both the TUI and the dashboard (Phase F #22 deferred these to this
extraction so the dashboard's existing 5 dataclass shims can resolve
through cctally's re-exported namespace transparently):

- ``cmd_tui`` — ``cctally tui`` entry point. Lazy-imports ``rich``
  inside the function body (CLAUDE.md TUI gotcha: keeps the rest of
  the script zero-dep). Resolves ``--variant`` (2x2 grid vs
  expressive hero), the sync/refresh interval pair, ``--render-once``
  / ``--snapshot-module`` fixture path, the alternate-screen / cursor
  / SIGWINCH lifecycle, and the main render loop.
- ``TuiKeyReader`` — raw-mode keyboard reader. Uses
  ``termios.tcgetattr`` / ``setcbreak`` + ``select.select`` to read
  one keystroke at a time without blocking the render loop.
  Re-installs the saved tty mode on ``__exit__`` even when the loop
  raises.
- ``_TuiSyncThread`` — periodic snapshot-rebuilder. Shared base
  class subclassed inline by the dashboard's
  ``_DashboardSyncThread`` (in ``bin/_cctally_dashboard.py`` via
  ``c._TuiSyncThread`` resolution at class-definition time). Owns
  the sync-interval cadence + the ``request_sync()`` / monotonic
  budget loop.
- ``_tui_handle_key`` — central keymap dispatcher. Routes single
  keystrokes through the filter / search input mode, the modal
  open/close lifecycle, and the global hotkeys (panel switching,
  sort cycling, help, refresh, quit). Honors
  CLAUDE.md "Global hotkeys need modal guard" — every global
  binding gates on ``openModal is None``.
- ``_tui_build_*`` snapshot builder family —
  ``_tui_build_current_week``, ``_tui_build_forecast``,
  ``_tui_build_trend``, ``_tui_build_weekly_history``,
  ``_tui_build_sessions``, ``_tui_build_session_detail``,
  ``_tui_build_percent_milestones``, ``_tui_build_snapshot`` —
  read from SQLite + the cache DB and produce one immutable
  ``DataSnapshot``. ``_tui_build_snapshot`` is the orchestrator;
  the rest are per-panel builders the dashboard's sync thread
  also calls (re-exported through cctally so the dashboard's
  ``c.X`` resolution lands).
- ``_tui_empty_snapshot`` — minimal placeholder ``DataSnapshot``
  used by the dashboard at boot before the first sync lands; also
  by the panel-level test harnesses via ``ns["_tui_empty_snapshot"]``.
- ``_tui_panel_*`` panel renderer family —
  ``_tui_panel_current_week``, ``_tui_panel_current_week_hero``,
  ``_tui_panel_forecast``, ``_tui_panel_trend``,
  ``_tui_panel_sessions``. Each takes a ``DataSnapshot`` + the
  current ``RuntimeState`` + width/height/focus hints and returns
  a list of rich-tagged text lines (NOT a rich.Panel — the variant
  renderers box them).
- ``_tui_modal_*`` modal renderer family —
  ``_tui_modal_current_week``, ``_tui_modal_forecast``,
  ``_tui_modal_trend``, ``_tui_modal_session``. Each rebuilds its
  body from the latest ``DataSnapshot`` every tick (CLAUDE.md
  "TUI v2 modal/input lifecycle" gotcha: modals are NOT frozen at
  open time; sync continues while open).
- ``_tui_render_variant_a`` / ``_tui_render_variant_b`` —
  full-frame composers for the two layout variants
  (``variant_a`` is the 2x2 grid; ``variant_b`` is the expressive
  hero). Each owns the focused-border ribbon, the toast slot, the
  modal/overlay positioning, and the header strip.
- ``_tui_render_help`` — full-frame help overlay (a rich.Panel
  bordered with the keymap legend).
- ``_tui_render_modal`` — modal dispatcher; selects the
  per-modal renderer by ``runtime.open_modal`` slot.
- ``_tui_render_once`` — dev hook for the
  ``--render-once --snapshot-module`` fixture path
  (argparse-SUPPRESSed; powers ``bin/cctally-tui-test``). Builds
  the console with ``record=True``, runs one frame, exports
  text/SVG, and writes to stdout. Honors ``RUNTIME_OVERRIDES``
  dict on the snapshot module per the spec's allow-list.
- ``_tui_header_strip_a`` / ``_tui_footer_keys`` /
  ``_tui_render_input_prompt`` — chrome helpers for header/footer
  rows and the in-prompt input line (filter ``f`` / search ``/``).
- ``_tui_render_toast`` — bottom-anchored toast notification line.
- ``_tui_colortag`` / ``_tui_escape_tags`` / ``_tui_strip_tags`` /
  ``_tui_tagged_box_lines`` / ``_tui_lines_to_text`` — markup
  helpers for the in-house ``{name}…{/}`` tag grammar (avoids
  rich's ``[…]`` syntax so panel content can embed literal
  square brackets verbatim).
- ``_tui_box_lines`` / ``_tui_bar_string`` / ``_tui_bar_color`` /
  ``_tui_sparkline_inline`` / ``_tui_sparkline_big`` /
  ``_tui_width_bucket`` — drawing primitives.
- ``_tui_verdict_of`` / ``_tui_session_model_cls`` /
  ``_tui_format_started`` / ``_tui_format_dur`` /
  ``_tui_sort_sessions`` / ``_tui_next_sort_key`` /
  ``_tui_apply_session_filter`` / ``_tui_sessions_title`` —
  data-presentation helpers for the sessions panel.
- ``_tui_sync_interval_type`` / ``_tui_refresh_interval_type`` —
  argparse type validators for the two CLI interval flags.
- ``_make_run_sync_now`` / ``_make_run_sync_now_locked`` —
  shared snapshot-rebuilder closures consumed by BOTH the TUI
  loop and the dashboard's ``POST /api/sync`` handler + periodic
  thread (re-exported through cctally so the dashboard's
  shim chain lands; the test harness patches
  ``ns["_tui_build_snapshot"]`` to stub the rebuild).

- Shared dataclasses (consumed by BOTH the TUI and the dashboard,
  via cctally's eager re-export → the dashboard's existing 5
  dataclass shims at ``bin/_cctally_dashboard.py:487-504``
  continue resolving transparently through
  ``sys.modules["cctally"].X``):
  ``DataSnapshot``, ``RuntimeState``, ``TuiCurrentWeek``,
  ``TuiTrendRow``, ``TuiSessionRow``, ``TuiSessionDetail``,
  ``TuiPercentMilestone``, ``WeeklyPeriodRow``,
  ``MonthlyPeriodRow``, ``BlocksPanelRow``, ``DailyPanelRow``.

What stays in bin/cctally:
- ``ForecastInputs``, ``ForecastOutput``, ``BudgetRow`` — the
  forecast inputs/output/budget dataclasses. Used by ``_compute_forecast``
  (whose definition stays in cctally alongside the forecast subcommand)
  and by the TUI builder which constructs them via the module-level
  callable shims below.
- ``_compute_forecast``, ``_resolve_forecast_now``,
  ``_fetch_current_week_snapshots``, ``_load_forecast_inputs``,
  ``_apply_midweek_reset_override``, ``_sum_cost_for_range``,
  ``_compute_cost_for_weekref``, ``_week_ref_has_reset_event`` —
  forecast/cost-aggregation helpers, called from this sibling via
  module-level shims (each resolves
  ``sys.modules["cctally"].X`` at call time).
- The ``Block`` / ``SubWeek`` dataclasses live in ``_lib_blocks``
  and ``_lib_subscription_weeks`` (Phase A lib siblings); accessed
  via cctally's re-export.

§5.6 audit on this extraction's monkeypatch surface
(``tests/test_dashboard_*.py`` + ``tests/test_tui_*.py``: 11
distinct ``ns["X"]`` direct-dict reads on moved symbols —
``ns["DataSnapshot"]`` (6 sites), ``ns["WeeklyPeriodRow"]`` (3),
``ns["MonthlyPeriodRow"]`` (3), ``ns["BlocksPanelRow"]`` (3),
``ns["DailyPanelRow"]`` (3), ``ns["TuiCurrentWeek"]`` (2),
``ns["_tui_empty_snapshot"]`` (2), ``ns["_tui_build_snapshot"]`` (1),
``ns["_make_run_sync_now"]`` (1), ``ns["_make_run_sync_now_locked"]`` (1),
plus ``monkeypatch.setitem`` on ``_tui_build_snapshot`` in
``tests/test_dashboard_api_sync_refresh.py``). Forces the **eager
re-export** carve-out per spec §4.8 (same precedent as Phase E
#19/#20 + Phase F #21/#22):

- ``ns["X"]`` dict-key reads on dataclass / function / class
  objects propagate via eager re-export at sibling-load time;
  PEP 562 ``__getattr__`` does NOT fire on ``ns["X"]`` (``ns`` is
  the module's ``__dict__``, not the module proxy).
- ``monkeypatch.setitem(ns, "_tui_build_snapshot", mock)`` mutates
  cctally's namespace. ``_make_run_sync_now_locked`` calls
  ``_tui_build_snapshot`` bare-name, which resolves in THIS
  sibling's ``__dict__`` — so the mock would not propagate.
  Pattern matches Phase D #17/#18 + F #21/#22: cross-call from
  one moved function to another moved function that's also a
  monkeypatch target routes through the
  ``sys.modules['cctally']._tui_build_snapshot`` callable shim
  at call time, ensuring the latest binding wins.

Except-clause audit (Phase F #22's P1 lesson): all ``except`` clauses
in the moved region are stdlib classes (``Exception``, ``ValueError``,
``ImportError``, ``FileNotFoundError``) — NO cross-module exception
classes. The ``except sys.modules["cctally"].X:`` form used in
``_cctally_dashboard.py`` for ``UpdateError`` is NOT required here.

``rich`` import policy: ``rich`` is lazy-imported INSIDE function
bodies (``cmd_tui``, ``_tui_build_theme``, ``_tui_render_*``,
``_tui_panel_*``, ``_tui_modal_*``, etc.) per CLAUDE.md TUI gotcha.
The module level intentionally carries NO ``import rich`` or
``from rich…`` line; ``Panel`` annotations on
``_tui_render_help`` / ``_tui_render_modal`` are pure string
annotations (lazy resolution via ``from __future__ import
annotations``).

``_TUI_VALID_STYLE_NAMES`` / ``_TUI_THEME_KEYS`` drift assertions
(CLAUDE.md TUI gotcha: keep style names in sync with theme) move
intact alongside the theme builder; the module-level assert at
load time + the function-level cross-check inside
``_tui_build_theme`` are preserved verbatim.

``RUNTIME_OVERRIDES`` allow-list (CLAUDE.md TUI gotcha: dev-only
fixture override) is inside ``_tui_render_once``; moved with the
rest. Same for the ``--render-once --snapshot-module`` argparse
dev path.

Spec: docs/superpowers/specs/2026-05-13-bin-cctally-split-design.md §7.2
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import dataclasses
import datetime as dt
import functools
import hashlib
import io
import json
import math
import os
import re
import signal as _signal
import sqlite3
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple, Sequence


def _cctally():
    """Resolve the current ``cctally`` module at call-time (spec §5.5)."""
    return sys.modules["cctally"]


# === Honest imports from extracted homes ===================================
# Spec 2026-05-17-cctally-core-kernel-extraction.md §3.3.
import _cctally_core
from _cctally_core import (
    eprint,
    parse_iso_datetime,
    _now_utc,
    open_db,
    get_latest_usage_for_week,
    _canonicalize_optional_iso,
    _latest_reset_event_for_end,
    make_week_ref,
    without_tracebacks,
)
from _lib_display_tz import (
    format_display_dt,
    resolve_display_tz,
    normalize_display_tz_value,
    _compute_display_block,
)
from _lib_accounts import UNATTRIBUTED
from _lib_aggregators import _aggregate_monthly, codex_path_scope
from _lib_json_envelope import _iso_z
from _lib_fmt import _fmt_usd_accounting, stable_sum
# Opt-in backend phase-instrumentation collector (issue #276, Session A). Pure
# stdlib leaf; near-noop when CCTALLY_PERF_TRACE is unset (phase() returns a
# shared no-op singleton), so the _tui_build_snapshot seam wraps below cost
# nothing on the default path.
import _lib_cpu_pacer
import _lib_data_dir
import _lib_perf as _perf
import _lib_tick_stats as _tick_stats
import _lib_write_io
import _cctally_read_model_query
import _lib_log

import importlib.util as _ilu


def _ensure_sibling_loaded(name: str) -> None:
    """Register a NON-eager-loaded ``_lib_*`` sibling in ``sys.modules``.

    ``_lib_forecast`` (#279 S4 F2) is a NEW consumer-only sibling — kept out
    of ``bin/cctally``'s eager-load block so ``bin/cctally`` stays
    byte-untouched (spec §2). Under the ``SourceFileLoader`` harness path
    (``bin/`` absent from ``sys.path``) a bare ``from _lib_forecast import``
    would miss, so this pre-registers the sibling ``__file__``-relative when
    it is not already importable (mirrors ``_cctally_cache._load_lib``). The
    honest import that follows is a ``sys.modules`` hit in every load context.
    """
    if name in sys.modules:
        return
    try:
        __import__(name)  # bin/ on sys.path: prod script / conftest / pytest
        return
    except ModuleNotFoundError:
        pass
    _p = os.path.join(os.path.dirname(__file__), f"{name}.py")
    _spec = _ilu.spec_from_file_location(name, _p)
    _mod = _ilu.module_from_spec(_spec)
    sys.modules[name] = _mod
    _spec.loader.exec_module(_mod)


_ensure_sibling_loaded("_lib_forecast")
from _lib_forecast import (
    _compute_forecast, ForecastInputs, ForecastOutput, BudgetRow,
    corrected_percent_point, projection_base,
)
_ensure_sibling_loaded("_lib_dashboard_sources")
_ensure_sibling_loaded("_cctally_dashboard_sources")
from _cctally_dashboard_sources import (
    _CODEX_BUDGET_PROJECTED_KEY,
    DashboardReadContext,
    _claude_accounts_wire,
    claude_account_roster,
    _refresh_budget_status_clock,
    accounts_identity_digest,
    build_codex_source_state_from_capture,
    build_codex_source_state,
    charge_legacy_source_states,
    codex_accounting_pending,
    capture_codex_source_state,
    codex_decision_deadline_passed,
    read_account_registry,
    refresh_codex_source_clock,
    refresh_codex_session_titles,
    note_source_states,
    resolve_dashboard_source_semantics,
)
# #496 S5b §4.7. Module level rather than lazy, unlike this module's other
# `_cctally_quota` uses: an `except` clause needs the name bound before the
# `try`, and `_cctally_dashboard_sources` above already imports that module at
# ITS module level, so this adds no edge to the import graph.
from _cctally_quota import QuotaProjectionIncomplete
from _lib_dashboard_sources import (
    CURRENT_WEEK_DEPENDENT_READS,
    SOURCE_ORDER,
    SOURCE_SCHEMA_VERSION,
    CapabilityRecord,
    SourceDashboardBundle,
    SourceDashboardState,
    SourceDashboardWarning,
    aggregate_range,
    aggregate_scope_failed,
    aggregate_scope_identity,
    build_aggregate_scope,
    calibration_basis_digest,
    calibration_supersession_digest,
    claude_stats_digest,
    claude_weekly_retired_digest,
    codex_stats_digest,
    combined_accounting_version,
    compose_all_sources,
    dashboard_resource_key,
    default_source,
    degrade_source_state,
    reuse_coherent_source_state,
    settled_codex_cycle_unavailable,
    unavailable_source_state,
    unreadable_alert_times,
)
from _lib_source_retry import (
    EMPTY_RETRY_STATE,
    clear_partial_retry,
    plan_partial_retry,
)
# #1050: the stats.db Claude content revision (a stdlib-only leaf kernel).
import _lib_stats_content_revision as _content_revision


# === Module-level back-ref shims for helpers that STAY in bin/cctally ======
# Each shim resolves ``sys.modules['cctally'].X`` at CALL TIME (not bind
# time), so monkeypatches on cctally's namespace propagate into the moved
# code unchanged. `load_config` and `get_claude_session_entries` STAY as
# shims even though their natural homes are decentralized (_cctally_config
# / _cctally_cache) — tests monkeypatch them via `ns["X"]` (21 sites total,
# audited 2026-05-17); direct imports would silently bypass the patches.
# See spec §3.5 (carve-out) and §3.7 (stays-on-shim allowlist).
def load_config(*args, **kwargs):
    return sys.modules["cctally"].load_config(*args, **kwargs)


def get_claude_session_entries(range_start, range_end, *, project=None,
                               skip_sync=False, account_key=None,
                               consume=None):
    """The joined Claude entry read; a pure query read inside a query scope
    (#787 / #861 spec 5.11: the narrowed snapshot build, a request route),
    the owner facade in an owner phase.

    ``consume`` (#1157 §3.1, internal): fold the entries through this reducer
    inside the read's query session and return its value. The owner phase
    keeps its sync and recovery contract and honors ``skip_sync``."""
    import _cctally_store_access
    cache = _cctally()._load_sibling("_cctally_cache")
    if _cctally_store_access.reads_through_query():
        return cache.query_entries(
            "claude_session_entries", range_start, range_end,
            project=project, account_key=account_key, consume=consume)
    facade = sys.modules["cctally"].get_claude_session_entries
    if consume is None:
        return facade(range_start, range_end, project=project,
                      skip_sync=skip_sync, account_key=account_key)
    return cache.consume_owner_read(
        facade, consume, range_start, range_end, project=project,
        skip_sync=skip_sync, account_key=account_key)


def _resolve_display_tz_obj(*args, **kwargs):
    return sys.modules["cctally"]._resolve_display_tz_obj(*args, **kwargs)


def _apply_display_tz_override(*args, **kwargs):
    return sys.modules["cctally"]._apply_display_tz_override(*args, **kwargs)


def _apply_midweek_reset_override(*args, **kwargs):
    return sys.modules["cctally"]._apply_midweek_reset_override(*args, **kwargs)


def _resolve_forecast_now(*args, **kwargs):
    return sys.modules["cctally"]._resolve_forecast_now(*args, **kwargs)


def _fetch_current_week_snapshots(*args, **kwargs):
    return sys.modules["cctally"]._fetch_current_week_snapshots(*args, **kwargs)


def _current_week_five_hour_reading(*args, **kwargs):
    return sys.modules["cctally"]._current_week_five_hour_reading(*args, **kwargs)


def _load_forecast_inputs(*args, **kwargs):
    return sys.modules["cctally"]._load_forecast_inputs(*args, **kwargs)


def _sum_cost_for_range(*args, **kwargs):
    return sys.modules["cctally"]._sum_cost_for_range(*args, **kwargs)


def _sum_cost_and_tokens_for_range(*args, **kwargs):
    return sys.modules["cctally"]._sum_cost_and_tokens_for_range(*args, **kwargs)


def _compute_cost_for_weekref(*args, **kwargs):
    return sys.modules["cctally"]._compute_cost_for_weekref(*args, **kwargs)


def _week_ref_has_reset_event(*args, **kwargs):
    return sys.modules["cctally"]._week_ref_has_reset_event(*args, **kwargs)


def _freshness_label(*args, **kwargs):
    return sys.modules["cctally"]._freshness_label(*args, **kwargs)


def _get_oauth_usage_config(*args, **kwargs):
    return sys.modules["cctally"]._get_oauth_usage_config(*args, **kwargs)


def _aggregate_claude_sessions(*args, **kwargs):
    return sys.modules["cctally"]._aggregate_claude_sessions(*args, **kwargs)


def get_latest_cost_for_week(*args, **kwargs):
    return sys.modules["cctally"].get_latest_cost_for_week(*args, **kwargs)


def get_milestones_for_week(*args, **kwargs):
    return sys.modules["cctally"].get_milestones_for_week(*args, **kwargs)


def get_recent_weeks(*args, **kwargs):
    return sys.modules["cctally"].get_recent_weeks(*args, **kwargs)


def sync_cache(*args, **kwargs):
    return sys.modules["cctally"].sync_cache(*args, **kwargs)


def sync_codex_cache(*args, **kwargs):
    return sys.modules["cctally"].sync_codex_cache(*args, **kwargs)


def _discovery_sync(*args, **kwargs):
    """#789/#863 D12: every runtime sync goes through the cache module's
    adapter. Callers pass a lambda calling their own ``sync_cache`` /
    ``sync_codex_cache`` shim as ``sync_fn``, so this module's seam is
    unchanged and the call stays visible to the detector-access call graph."""
    return sys.modules["cctally"]._load_sibling(
        "_cctally_cache").discovery_sync(*args, **kwargs)


# ``_compute_forecast`` + the forecast dataclasses (``ForecastInputs`` /
# ``ForecastOutput`` / ``BudgetRow``) now live in ``bin/_lib_forecast.py``
# (#279 S4 F2) and are honest-imported at module top — used as bare-name
# constructors inside ``_tui_build_forecast``. Single class def per name in
# ``_lib_forecast``; everything imports it, so class identity stays unique.


# Dashboard back-refs consumed by the TUI's snapshot builders.
# These functions/classes live in bin/_cctally_dashboard.py (Phase F #22),
# re-exported through bin/cctally so the shim resolves correctly.
def _dashboard_build_blocks_panel(*args, **kwargs):
    return sys.modules["cctally"]._dashboard_build_blocks_panel(*args, **kwargs)


def _dashboard_build_blocks_view(*args, **kwargs):
    return sys.modules["cctally"]._dashboard_build_blocks_view(*args, **kwargs)


def _dashboard_build_daily_panel(*args, **kwargs):
    return sys.modules["cctally"]._dashboard_build_daily_panel(*args, **kwargs)


def _dashboard_build_monthly_periods(*args, **kwargs):
    return sys.modules["cctally"]._dashboard_build_monthly_periods(*args, **kwargs)


def _dashboard_build_weekly_periods(*args, **kwargs):
    return sys.modules["cctally"]._dashboard_build_weekly_periods(*args, **kwargs)


def _build_alerts_envelope_array(*args, **kwargs):
    return sys.modules["cctally"]._build_alerts_envelope_array(*args, **kwargs)


def _build_meter_rate_change_array(*args, **kwargs):
    return sys.modules["cctally"]._build_meter_rate_change_array(
        *args, **kwargs)


def _select_current_block_for_envelope(*args, **kwargs):
    return sys.modules["cctally"]._select_current_block_for_envelope(*args, **kwargs)


def _SnapshotRef(*args, **kwargs):
    return sys.modules["cctally"]._SnapshotRef(*args, **kwargs)


# Alerts back-refs.
# Module-level __getattr__ — lazy-resolves cctally globals at attribute-access
# time. PEP 562 fires on ``module.X``-shaped access from outside this module;
# bare-name lookups in function bodies bypass it. Used here for the
# non-callable ``_AlertsConfigError`` exception class (cross-module class
# identity is required for any future ``except _AlertsConfigError:`` site)
# and for ``Block`` / ``SubWeek`` dataclass type references that might land
# in annotations.
_LAZY_ATTRS = (
    "_AlertsConfigError",
    "Block",
    "SubWeek",
)


def __getattr__(name):  # pylint: disable=invalid-name
    if name in _LAZY_ATTRS:
        return getattr(sys.modules["cctally"], name)
    raise AttributeError(name)


# ============================================================
# ==== TUI ====                                              =
# ============================================================
# Live dashboard subcommand. Lazy rich import keeps the rest of the
# script dependency-free. All TUI-specific code lives in this block.

TUI_RICH_MISSING_MSG = (
    "tui: this subcommand requires the 'rich' package.\n"
    "install with: pip install rich\n"
    "(or: pipx inject cctally rich)"
)


# Palette — frozen TUI color values.
TUI_PALETTE = {
    "term_bg":      "#0a0b0d",
    "fg":           "#d7dce1",
    "fg_dim":       "#7a8290",
    "fg_faint":     "#4a5060",
    "fg_bright":    "#f4f6f8",
    "accent":       "#6fc5e0",
    "accent_dim":   "#3d7c92",
    "ok":           "#7bc47f",
    "ok_dim":       "#3f7f4e",
    "warn":         "#e8c76e",
    "warn_dim":     "#8a7735",
    "bad":          "#e07a7a",
    "bad_dim":      "#873f3f",
    "magenta":      "#c89acf",
    "blue":         "#8ab0d9",
    # Badge fg colors — dark tones for high contrast against the bg-dim
    # swatches.
    "badge_warn_fg": "#1b1405",
    "badge_ok_fg":   "#0a1a0c",
    "badge_bad_fg":  "#1b0808",
}


def _tui_build_theme():
    """Build a rich.theme.Theme mapping named styles to TUI_PALETTE colors.

    Named styles used by the renderer:
      fg, dim, faint, bright, accent, accent.dim,
      ok, warn, bad, magenta, blue,
      badge.ok, badge.warn, badge.bad,
      focused  (alias of accent, but semantically the "focused pane border"),
      bar.ok, bar.warn, bar.bad, bar.accent, bar.track
    """
    from rich.style import Style
    from rich.theme import Theme
    p = TUI_PALETTE
    styles_dict = {
        "fg":          Style(color=p["fg"]),
        "dim":         Style(color=p["fg_dim"]),
        "faint":       Style(color=p["fg_faint"]),
        "bright":      Style(color=p["fg_bright"], bold=True),
        "accent":      Style(color=p["accent"]),
        "accent.dim":  Style(color=p["accent_dim"]),
        "ok":          Style(color=p["ok"]),
        "warn":        Style(color=p["warn"]),
        "bad":         Style(color=p["bad"]),
        "magenta":     Style(color=p["magenta"]),
        "blue":        Style(color=p["blue"]),
        "badge.ok":    Style(color=p["badge_ok_fg"],  bgcolor=p["ok_dim"],   bold=True),
        "badge.warn":  Style(color=p["badge_warn_fg"], bgcolor=p["warn_dim"], bold=True),
        "badge.bad":   Style(color=p["badge_bad_fg"],  bgcolor=p["bad_dim"],  bold=True),
        "focused":     Style(color=p["accent"], bold=True),
        "bar.ok":      Style(color=p["ok"]),
        "bar.warn":    Style(color=p["warn"]),
        "bar.bad":     Style(color=p["bad"]),
        "bar.accent":  Style(color=p["accent"]),
        "bar.track":   Style(color=p["fg_faint"]),
        # v2 additions (spec §5.2)
        "chip":        Style(color=p["term_bg"], bgcolor=p["accent"], bold=True),
        "match":       Style(color=p["term_bg"], bgcolor=p["warn"], bold=True),
        "prompt":      Style(color=p["accent"], bold=True),
        "caret":       Style(color=p["term_bg"], bgcolor=p["fg"]),
    }
    # Function-level cross-check: the literal style dict above must match the
    # declarative _TUI_THEME_KEYS. Catches the case where someone edits the
    # dict but forgets to update the module-level set (or vice versa). The
    # module-level assert covers the validator↔keys axis; this covers the
    # keys↔actual-theme axis. We check the pre-Theme dict rather than
    # theme.styles because rich.Theme inherits DEFAULT_STYLES (markdown/log/
    # progress/traceback/…) which would dilute the equality check.
    assert frozenset(styles_dict.keys()) == _TUI_THEME_KEYS, (
        "theme/keys drift: "
        f"added={sorted(set(styles_dict) - _TUI_THEME_KEYS)} "
        f"removed={sorted(_TUI_THEME_KEYS - set(styles_dict))}"
    )
    return Theme(styles_dict)


# Style-name shorthand -> rich-style keyword. 'b', 'u', 'pulse' are CSS
# shorthands from the reference HTML; map them to rich equivalents.
_TUI_TAG_SHORTHAND = {
    "b": "bold",
    "u": "underline",
    "pulse": "blink",  # terminal blink — approximates the CSS pulse animation.
}

# Theme-defined style names accepted by _tui_colortag (mirrors the keys of
# _tui_build_theme()). Must be kept in sync with that function. Any tag part
# not in this set and not in _TUI_TAG_SHORTHAND raises ValueError.
_TUI_VALID_STYLE_NAMES = frozenset({
    "fg", "dim", "faint", "bright",
    "accent", "accent.dim",
    "ok", "warn", "bad", "magenta", "blue",
    "badge.ok", "badge.warn", "badge.bad",
    "focused",
    "bar.ok", "bar.warn", "bar.bad", "bar.accent", "bar.track",
    # v2 additions
    "chip", "match", "prompt", "caret",
})

# Declarative enumeration of every style key produced by _tui_build_theme().
# Single source of truth — the theme builder and the module-level drift guard
# both consult it, so adding a theme style means editing this set (and the
# function's dict literal) in one place.
_TUI_THEME_KEYS = frozenset({
    "fg", "dim", "faint", "bright",
    "accent", "accent.dim",
    "ok", "warn", "bad", "magenta", "blue",
    "badge.ok", "badge.warn", "badge.bad",
    "focused",
    "bar.ok", "bar.warn", "bar.bad", "bar.accent", "bar.track",
    # v2 additions
    "chip", "match", "prompt", "caret",
})

# Module-level drift guard (no rich required): every name recognised by the
# validator must be provided by the theme. Fires at first import — so
# `python3 -m py_compile` followed by any import of the script catches the
# case where someone edits one side of the pair without the other, without
# needing to launch the `tui` subcommand.
assert _TUI_VALID_STYLE_NAMES <= _TUI_THEME_KEYS, (
    "_TUI_VALID_STYLE_NAMES drift: "
    f"{sorted(_TUI_VALID_STYLE_NAMES - _TUI_THEME_KEYS)} not in theme keys"
)


def _tui_colortag(source: str):
    """Render a color-tag string to a rich.text.Text.

    Grammar:
      - "{name}...{/}" -> style 'name' over inner text
      - "{n1.n2}...{/}" -> joined styles "n1 n2" (e.g. "{ok.b}" -> "ok bold")
      - "{{" / "}}" -> literal "{" / "}"
      - Styles must be defined in the theme (Task 3) OR be in
        _TUI_TAG_SHORTHAND. Unknown style names raise ValueError.

    The function returns a rich.text.Text (not a string) so the caller
    can compose it into Layouts/Panels without double-escaping.
    """
    from rich.text import Text

    out = Text()
    stack: list[str] = []  # active style stack; top = innermost
    buf: list[str] = []    # pending chars for the current style run

    def _flush():
        if not buf:
            return
        style = " ".join(stack) if stack else ""
        out.append("".join(buf), style=style)
        buf.clear()

    i = 0
    n = len(source)
    while i < n:
        c = source[i]
        if c == "{" and i + 1 < n and source[i + 1] == "{":
            buf.append("{")
            i += 2
            continue
        if c == "}" and i + 1 < n and source[i + 1] == "}":
            buf.append("}")
            i += 2
            continue
        if c == "{":
            _flush()
            end = source.find("}", i + 1)
            if end < 0:
                raise ValueError(f"unterminated tag at offset {i}")
            tag = source[i + 1:end]
            if tag == "/":
                if not stack:
                    raise ValueError(f"unmatched closing tag at offset {i}")
                stack.pop()
            else:
                # Tag name resolution: try longest whole-tag match, peeling
                # trailing shorthands (.b/.u/.pulse) from the end. This supports
                # both `{ok.b}` (split/compose) AND `{bar.ok.b}` (peel `.b`,
                # then `bar.ok` is a valid whole theme key).
                if tag in _TUI_VALID_STYLE_NAMES:
                    stack.append(tag)
                else:
                    parts = tag.split(".")
                    resolved: str | None = None
                    # Try progressively shorter prefixes, peeling trailing
                    # shorthand parts off the back. `prefix` must be a valid
                    # whole theme key; all peeled parts must be in
                    # `_TUI_TAG_SHORTHAND`.
                    for k in range(len(parts) - 1, 0, -1):
                        prefix = ".".join(parts[:k])
                        suffix = parts[k:]
                        if prefix in _TUI_VALID_STYLE_NAMES and all(
                            s in _TUI_TAG_SHORTHAND for s in suffix
                        ):
                            resolved = prefix + " " + " ".join(
                                _TUI_TAG_SHORTHAND[s] for s in suffix
                            )
                            break
                    if resolved is None:
                        # Fallback: split-and-compose; every part must be a
                        # known shorthand or valid style name. This supports
                        # {ok.b} and raises on unknown names.
                        for p in parts:
                            if (
                                p not in _TUI_TAG_SHORTHAND
                                and p not in _TUI_VALID_STYLE_NAMES
                            ):
                                raise ValueError(
                                    f"unknown style name {p!r} in tag "
                                    f"{{{tag}}} at offset {i}"
                                )
                        resolved = " ".join(
                            _TUI_TAG_SHORTHAND.get(p, p) for p in parts
                        )
                    stack.append(resolved)
            i = end + 1
            continue
        buf.append(c)
        i += 1

    _flush()
    if stack:
        raise ValueError(f"unclosed tags remaining: {stack}")
    return out


def _tui_escape_tags(s: str) -> str:
    """Escape literal `{` and `}` so user input can be safely interpolated
    into a colortag-formatted string without being parsed as style tags.

    `_tui_colortag` treats `{name}…{/}` as style tags. Doubling `{` → `{{`
    and `}` → `}}` is the colortag grammar's literal-brace escape and the
    parser converts each pair back to a single brace. Apply this at the
    render boundary on any string sourced from user input or external data.
    """
    if not s:
        return s
    return s.replace("{", "{{").replace("}", "}}")


# Double-line box-drawing glyphs.
_TUI_BOX = {
    "tl": "╔", "tr": "╗", "bl": "╚", "br": "╝",
    "h":  "═", "v":  "║",
}


def _tui_box_lines(
    *,
    width: int,
    body: list[str],
    title: str | None = None,
    pin: str | None = None,
) -> list[str]:
    """Return a list of length-`width` strings forming a double-line box.

    Each body line is padded (right) or truncated to interior width (= width-2).
    Title goes left: ╔═ title ═══╗. Pin goes right-adjacent: ╔═ title ═ pin ═╗.
    If both won't fit, drop pin; if title won't fit, drop title.

    Callers who need colored glyphs should wrap the returned strings via
    _tui_colortag on the outside — this function emits plain text.
    """
    if width < 4:
        raise ValueError(f"box width too small: {width}")
    H, V, TL, TR, BL, BR = (
        _TUI_BOX["h"], _TUI_BOX["v"],
        _TUI_BOX["tl"], _TUI_BOX["tr"],
        _TUI_BOX["bl"], _TUI_BOX["br"],
    )
    interior = width - 2

    # Top border assembly
    def _top() -> str:
        if title is None:
            return TL + H * interior + TR
        t_seg = f" {title} "
        # Can we fit both title and pin?
        if pin is not None:
            p_seg = f" {pin} "
            # Layout: TL + H + t_seg + H*fill + p_seg + H + TR
            # width = 1 + 1 + len(t_seg) + fill + len(p_seg) + 1 + 1
            # fill = width - 4 - len(t_seg) - len(p_seg)
            fill = width - 4 - len(t_seg) - len(p_seg)
            if fill >= 1:
                return TL + H + t_seg + H * fill + p_seg + H + TR
        # Pin dropped (or absent) — fit just the title.
        # Layout: TL + H + t_seg + H*fill + TR
        # width = 1 + 1 + len(t_seg) + fill + 1
        fill = width - 3 - len(t_seg)
        if fill >= 1:
            return TL + H + t_seg + H * fill + TR
        # Title too long — fall back to plain border.
        return TL + H * interior + TR

    top = _top()
    bot = BL + H * interior + BR
    body_rows = []
    for line in body:
        if len(line) > interior:
            line = line[:interior - 1] + "…"
        body_rows.append(V + line + " " * (interior - len(line)) + V)
    return [top, *body_rows, bot]


def _tui_bar_string(pct: float, width: int) -> str:
    """Render a filled/empty bar as a string of `█` and `░`.

    Coloring is the caller's job — wrap with _tui_colortag or Text.append(style=).
    """
    if width <= 0:
        return ""
    p = max(0.0, min(100.0, float(pct)))
    full = round((p / 100.0) * width)
    return "█" * full + "░" * (width - full)


def _tui_bar_color(pct: float, *, thresholds=(70.0, 90.0)) -> str:
    """Return the theme style name for the bar based on usage thresholds.

    Default thresholds match the reference design (green <70, yellow 70-90,
    red >=90). Returns one of: 'bar.ok', 'bar.warn', 'bar.bad'.
    """
    low, high = thresholds
    if pct >= high:
        return "bar.bad"
    if pct >= low:
        return "bar.warn"
    return "bar.ok"


_TUI_SPARK_GLYPHS = ["▁", "▂", "▃", "▄", "▅", "▆", "▇", "█"]


def _tui_sparkline_inline(points: list[int]) -> str:
    """Map 1..8 to `_TUI_SPARK_GLYPHS`; clamp out-of-range into the 0..7 index."""
    if not points:
        return ""
    return "".join(_TUI_SPARK_GLYPHS[max(0, min(7, p - 1))] for p in points)


def _tui_sparkline_big(points: list[int]) -> str:
    """Render a 3-row block chart, 2 chars wide per point, space-separated.

    Point values 1..8 scaled to a 0..9 height; distributed top-down across
    three segments each taking values 0..3; height-per-segment maps to
    {0:'  ', 1:'▂▂', 2:'▄▄', 3:'██'}.
    """
    if not points:
        return "\n\n"
    rows: list[list[str]] = [[], [], []]
    glyph_map = ["  ", "▂▂", "▄▄", "██"]
    for p in points:
        h = max(1, min(8, int(p))) / 8 * 9  # 0..9
        pieces = [0, 0, 0]
        for i in (2, 1, 0):
            if h >= 3:
                pieces[i] = 3
                h -= 3
            elif h >= 2:
                pieces[i] = 2
                h = 0
            elif h >= 1:
                pieces[i] = 1
                h = 0
        for r_idx in range(3):
            rows[r_idx].append(glyph_map[pieces[r_idx]])
    return "\n".join(" ".join(r) for r in rows)


def _tui_width_bucket(width: int) -> str:
    """Pick a layout bucket from terminal width.

    - >= 120: 'wide'    (full design, 120×36 as primary)
    - 100..119: 'compact' (drops Model/Project in A sessions, 4wk trend in B)
    - 80..99:  'narrow'  (same rules as compact + shows a narrow-warning line)
    - < 80:    'refuse'  (error message, exit 1)
    """
    if width >= 120:
        return "wide"
    if width >= 100:
        return "compact"
    if width >= 80:
        return "narrow"
    return "refuse"


# -------- data layer -----------------------------------------------------
# Dataclasses produced by the sync thread and consumed by the render
# thread. Treat DataSnapshot as immutable — the sync thread publishes a
# new instance and the renderer swaps the reference atomically.


@dataclass
class TuiCurrentWeek:
    week_start_at: dt.datetime
    week_end_at: dt.datetime
    used_pct: float
    five_hour_pct: float | None
    five_hour_resets_at: dt.datetime | None
    spent_usd: float
    dollars_per_percent: float | None
    latest_snapshot_at: dt.datetime
    # Freshness fields (Task C6). Computed by `_tui_build_current_week` via
    # `_freshness_label` against the configured oauth_usage thresholds. Default
    # None so fixture modules that construct `TuiCurrentWeek` directly without
    # populating these stay backwards-compatible — the renderer treats `None`
    # the same as `"fresh"` and hides the chip. Refs spec §3.4.
    freshness_label: str | None = None
    freshness_age: int | None = None
    # Current 5h block snapshot for the dashboard envelope (spec §4.1). Snake-case
    # dict with keys: block_start_at, seven_day_pct_at_block_start,
    # seven_day_pct_delta_pp, crossed_seven_day_reset. Populated by
    # `_tui_build_current_week` via `_select_current_block_for_envelope`; the
    # default `None` keeps fixture modules that construct TuiCurrentWeek
    # directly (without this field) backwards-compatible.
    five_hour_block: dict | None = None
    # #556 S1 §3.3 — the current cycle's #104 token total, accumulated in the
    # SAME pass that produces `spent_usd` so the two halves describe one entry
    # set. Appended last with a default so fixture modules that construct
    # `TuiCurrentWeek` positionally stay valid.
    total_tokens: int = 0
    # #836 (spec 5.1): the displayed account, published as
    # `current_week.account_key` / `account_label` ONLY when Claude is
    # decorated (more than one real account, R8). Filled by the decorated
    # path of `_tui_build_current_week`; the undecorated card leaves all four
    # at their defaults. ``cycle_scope`` is that account's
    # `ClaudeCycleScope`, the one cycle identity the weekly milestones and the
    # scoped history index share with this card. Trailing defaults, for the
    # positional fixture constructors.
    account_key: "str | None" = None
    account_decorated: bool = False
    account_label: "str | None" = None
    cycle_scope: "Any | None" = None
    # #1018 twin (spec 5.3): the capture instant of the newest genuine reading
    # that confirms the displayed weekly value, and the server-private scope
    # it was selected under (`_cctally_oauth_samples.WeeklyReadingScope`,
    # never serialized), which idle ticks re-run. The freshness label and age
    # above age from THIS instant; `latest_snapshot_at` stays the stored
    # row's capture. Both None when the displayed row has no resolvable
    # originating observation. Trailing defaults, for fixture constructors.
    latest_weekly_reading_at: "dt.datetime | None" = None
    weekly_reading_scope: "Any | None" = None
    # #1018 twin review F1: the scope's inputs (`_TuiWeeklyReadingRequest`,
    # server-private), set only when the build's scope lookup FAILED, so the
    # idle refresh retries it instead of serving no freshness until the next
    # full build. None once a scope is resolved, or when it never failed.
    weekly_reading_retry: "Any | None" = None
    # #960: when the displayed five-hour reading stops holding — its stored
    # reset, else five hours after its capture — even when that has already
    # passed. Server-private: a focused account's child withholds the reading
    # from here on, while the unfocused card keeps showing it. None on an
    # undecorated card and without a reading.
    five_hour_expires_at: "dt.datetime | None" = None
    # #1230: Keep only the non-held segment's count, 24h coverage and
    # recent endpoint (reading and age), never its full observation series.
    forecast_sample_summary: "tuple | None" = None


# ---- View-model row dataclasses moved to bin/_lib_view_models.py ----
# Re-exported here so `from _cctally_tui import TuiTrendRow` and
# `ns["TuiTrendRow"]` direct-dict reads in tests keep resolving. The
# **extended** TuiTrendRow (spec §4.1: +10 nullable fields) is imported
# from the same module; the new fields default to None so existing TUI
# / dashboard fixtures that construct TuiTrendRow positionally stay
# byte-stable.
from _lib_view_models import (  # noqa: E402
    TuiTrendRow,
    WeeklyPeriodRow,
    MonthlyPeriodRow,
)


# BlocksPanelRow + DailyPanelRow + TuiSessionRow moved to
# bin/_lib_view_models.py — re-exported here so historical
# ``from _cctally_tui import BlocksPanelRow`` (or ``ns["BlocksPanelRow"]``
# direct-dict reads in tests) keep resolving.
from _lib_view_models import (  # noqa: E402
    BlocksPanelRow,
    DailyPanelRow,
    TuiSessionRow,
)

# The ONE projection decomposition every consumer shares (#661 S2 spec
# section 3.3). The TUI used to re-derive `p_now + rate * remaining` at three
# render sites, which is how a censored reading reached the screen as a
# number the kernel had already withheld.
from _lib_view_models import _forecast_projection_pcts  # noqa: E402


@dataclass
class TuiPercentMilestone:
    """One row in the Current-Week per-percent modal (spec §4.6.1)."""
    percent: int                           # 1..100
    crossed_at: dt.datetime                # captured_at_utc
    cumulative_cost_usd: float
    marginal_cost_usd: float | None
    five_hour_pct_at_crossing: float | None
    # #961: a later five-hour credit retired the reading above; the effective
    # percentage is set only where it is proven.
    five_hour_retired: bool = False
    effective_five_hour_pct_at_crossing: float | None = None


@dataclass(frozen=True)
class TuiClaudeAccountWeek:
    """One Claude account's Current Week on a decorated store (#960), what a
    client focused on that account shows. Built, frozen and restored whole.

    ``state`` is ``available`` (every other field is set), ``unattributed``
    (the bucket has no quota cycle), ``build_failed`` (a read failed; nothing
    else is known) or ``no_current_reading`` (no eligible sample, or its cycle
    ended; ``week_index`` then lists the finished cycles only)."""
    account_key: str
    account_label: str
    state: str
    current_week: "TuiCurrentWeek | None" = None
    percent_milestones: "tuple[TuiPercentMilestone, ...]" = ()
    five_hour_milestones: "tuple[dict, ...]" = ()
    week_index: "tuple[dict, ...]" = ()
    # #1230: A forecast error leaves this account's card readable. Frozen
    # children predating these fields have no forecast and no recorded error.
    forecast_view: "Any | None" = None
    forecast_failed: bool = False
    quota_rate_change: "dict | None" = None


def _tui_build_percent_milestones(
    conn: sqlite3.Connection,
    *,
    account_key: "str | None" = None,
    cycle_scope: "Any | None" = None,
) -> list[TuiPercentMilestone]:
    """Return per-percent crossings for the current week's ACTIVE
    segment, ascending by percent.

    #836 (spec 5.3): with ``account_key`` (a decorated store) the week, its
    active segment and the milestone rows all come from ``cycle_scope`` — the
    displayed account's `ClaudeCycleScope`, the identity the card was built
    from — and only that account's rows are read. A decorated build with no
    resolved scope publishes ``[]``, never a merged list. ``account_key=None``
    is today's merged read below, unchanged, including legitimate
    `unattributed` pre-attribution rows in the same week.

    Resolves `week_start_date` from the latest `weekly_usage_snapshots` row
    — the same path `cmd_percent_breakdown` takes. The post-override
    `TuiCurrentWeek.week_start_at` is NOT suitable here: after a mid-week
    reset, `_apply_midweek_reset_override` shifts that datetime forward to
    the reset instant, whose `.date()` no longer matches the `week_start_date`
    under which milestones were recorded.

    v1.7.2: when a `week_reset_events` row exists for the snapshot's
    `week_end_at`, narrow to the active segment so the dashboard /
    TUI milestone panel stays coherent with the already-credit-aware
    header. ``active_segment = 0`` (sentinel) preserves legacy
    behavior on un-credited weeks.

    Returns [] if no usage snapshot exists, OR if the active segment
    has no milestone rows yet (post-credit "fresh" state).
    """
    if account_key is not None:
        if cycle_scope is None or cycle_scope.account_key != account_key:
            return []
        # The scope's segment IS the active one (no second lookup): it was
        # resolved through the same chokepoint, scoped and as-of bounded.
        return _tui_percent_milestone_rows(
            conn, cycle_scope.week_start_date, int(cycle_scope.reset_event_id),
            account_key=account_key)
    latest = conn.execute(
        "SELECT week_start_date, week_end_at FROM weekly_usage_snapshots "
        "WHERE week_end_at IS NOT NULL "
        "ORDER BY captured_at_utc DESC, id DESC LIMIT 1"
    ).fetchone()
    if latest is None:
        # Legacy fallback: a snapshot without week_end_at can still have
        # milestones — keep the prior behavior in that path.
        latest = conn.execute(
            "SELECT week_start_date, NULL AS week_end_at "
            "FROM weekly_usage_snapshots "
            "ORDER BY captured_at_utc DESC, id DESC LIMIT 1"
        ).fetchone()
        if latest is None:
            return []

    # Resolve active segment via the canonical end_at.
    active_segment = 0
    if latest["week_end_at"]:
        try:
            canon_end = _canonicalize_optional_iso(
                latest["week_end_at"], "tui.pm.cur"
            )
        except (AttributeError, ValueError):
            canon_end = None
        if canon_end:
            # #750 S3, Unit B review: through the one chokepoint, which
            # orders on the reset INSTANT. This site kept its own `ORDER BY
            # id DESC`, which answers "the segment written last" — a backfill
            # row landing after a live-detected one makes that the older
            # reset, and the modal then filters milestones on a segment
            # nothing wrote to and renders empty.
            #
            # `account_key=None` is the EXPLICIT merged read, matching the two
            # reads either side of it: `latest` above and
            # `get_milestones_for_week` below are both account-blind, because
            # this path resolves no account at all. Scoping only the event
            # lookup would make the three disagree. Giving the TUI an account
            # is a feature, not this bugfix.
            seg_row = _latest_reset_event_for_end(
                conn, canon_end, account_key=None)
            if seg_row is not None:
                active_segment = int(seg_row["id"])

    return _tui_percent_milestone_rows(
        conn, latest["week_start_date"], active_segment, account_key=None)


def _tui_percent_milestone_rows(
    conn, week_start_date, segment, *, account_key,
) -> list[TuiPercentMilestone]:
    """One segment's `percent_milestones` rows as `TuiPercentMilestone`s, in
    row order."""
    with _tui_store_access().read_group(conn):
        rows = [
            r for r in get_milestones_for_week(
                conn, week_start_date, account_key=account_key)
            if int(r["reset_event_id"] or 0) == segment
        ]
        retired = sys.modules["cctally"].retired_five_hour_crossings(
            conn, rows)
    out: list[TuiPercentMilestone] = []
    for r in rows:
        fact = retired.get(r["id"])
        try:
            crossed = parse_iso_datetime(r["captured_at_utc"], "captured_at_utc")
        except ValueError:
            continue
        out.append(TuiPercentMilestone(
            percent=int(r["percent_threshold"]),
            crossed_at=crossed,
            cumulative_cost_usd=float(r["cumulative_cost_usd"]),
            marginal_cost_usd=(float(r["marginal_cost_usd"])
                               if r["marginal_cost_usd"] is not None else None),
            five_hour_pct_at_crossing=(float(r["five_hour_percent_at_crossing"])
                                       if r["five_hour_percent_at_crossing"] is not None
                                       else None),
            five_hour_retired=fact is not None,
            effective_five_hour_pct_at_crossing=(
                None if fact is None else fact.effective_percent),
        ))
    return out


def _tui_build_five_hour_milestones(
    conn: sqlite3.Connection,
    five_hour_window_key: int | None,
    account_key: "str | None" = None,
    *,
    block_id: "int | None" = None,
) -> list[dict]:
    """Return per-percent 5h-block milestones for the dashboard's live
    current-week route, in capture-time order. Spec §5.3 — drives the
    CurrentWeekModal's 5h-milestone timeline section.

    Bucket B per §3.2: NO ``reset_event_id`` filter — both pre- and
    post-credit segments render in the merged chronological stream so
    the user sees the full history of the active block including
    repeated threshold values after an in-place credit. The React layer
    differentiates rows by ``reset_event_id`` for key uniqueness.

    #834 S1 (#836): a thin caller of the ONE milestone read,
    ``_load_five_hour_milestones`` (bin/_cctally_five_hour.py). Its own query
    filtered on ``five_hour_window_key`` alone while block uniqueness is
    ``(account_key, five_hour_window_key)``, so one physical window's
    per-account blocks all showed every account's milestones. ``block_id`` is
    the precise selector and is preferred when the caller holds one; the
    ``(window key, account)`` pair is the same uniqueness expressed as its two
    parts and is what a caller holding only a window passes. ``account_key``
    None stays the merged read, byte-stable on a single-account install.

    The returned dicts carry the envelope's snake_case keys, including the
    additive ``effective_seven_day_pct_at_crossing``.

    Returns [] when the current week has no API-anchored 5h block.
    """
    if block_id is None and five_hour_window_key is None:
        return []
    c = sys.modules["cctally"]
    if block_id is not None:
        return c._load_five_hour_milestones(conn, block_id=int(block_id))
    return c._load_five_hour_milestones(
        conn, five_hour_window_key=int(five_hour_window_key),
        account_key=account_key)


@dataclass(frozen=True)
class SyncFailureAttribution:
    """Database ownership retained at the dashboard leg catch boundary.

    The raw compatibility string remains on ``DataSnapshot.last_sync_error``;
    this compact sidecar carries only the facts needed for truthful,
    privacy-safe envelope classification.
    """

    leg: str
    database: str
    corruption: bool
    # #583 S2 §7. True only when the exception's PRIMARY SQLite code is
    # SQLITE_BUSY or SQLITE_LOCKED. Defaulted so every existing construction
    # site is unchanged and no current input reaches the new classifier
    # branch; `_tui_capture_sync_failure` is the one normal site that supplies
    # the real value, and it already receives the exception.
    sqlite_busy: bool = False
    # #932 §4.1. True only where a caught `StatsRebuildDeferred` instance is
    # turned into a frame (`_tui_deferral_attribution`); never inferred from
    # text, the corruption flag, hydration or row counts. It is the one signal
    # a frozen dashboard's settle loop retries on, and the hydration latch
    # writers respect. `deferral_outcome` is that exception's admission result
    # (`spawned`, `pending` or `failed`).
    deferred: bool = False
    deferral_outcome: "str | None" = None
    # #1101: a live cache repair names maintenance / repair_marker.
    # #1199 §4.4. Why a stats.db open or read was refused: a `StoreUnavailable`
    # reason (`busy`, `maintenance`, ...), `replaced` for a file replaced
    # during the open, or None when it was not refused.
    # `refusal_source` is the proof the reason alone does not carry: `lock`
    # (another process holds the maintenance lock) or `rollback_required`.
    refusal: "str | None" = None
    refusal_source: "str | None" = None
    # #1215: only a typed schema_behind refusal of a cache whose dashboard
    # source read certified a healthy, still incomplete 050.
    cache_upgrade: tuple[int, int] | None = None


def _tui_deferral_attribution(exc: BaseException) -> SyncFailureAttribution:
    """The attribution for a caught `StatsRebuildDeferred` (#932 §4.1)."""
    return SyncFailureAttribution(
        leg="stats-open",
        database="stats",
        corruption=_stats_open_failure_is_corruption(exc),
        deferred=True,
        deferral_outcome=getattr(exc, "outcome", None),
    )


def _tui_snapshot_is_stats_deferral(snapshot) -> bool:
    """True iff the frame states an explicit stats deferral (#932 §4.1).

    Some attribution must carry ``database == "stats"``, ``leg ==
    "stats-open"`` and ``deferred``. Tolerates a snapshot without the field and
    dict-shaped items, as the envelope classifier does.
    """
    for item in getattr(snapshot, "sync_failures", None) or ():
        if isinstance(item, dict):
            database = item.get("database")
            leg = item.get("leg")
            deferred = item.get("deferred", False)
        else:
            database = getattr(item, "database", None)
            leg = getattr(item, "leg", None)
            deferred = getattr(item, "deferred", False)
        if database == "stats" and leg == "stats-open" and bool(deferred):
            return True
    return False


def _tui_snapshot_rebuild_unadmitted(snapshot) -> bool:
    """True iff the frame states a stats deferral whose admission failed, so
    no worker is rebuilding (#1179 §5.3): its empty panels are unread."""
    return any(
        getattr(item, "deferred", False)
        and getattr(item, "deferral_outcome", None) == "failed"
        for item in getattr(snapshot, "sync_failures", None) or ())


def _tui_snapshot_awaits_stats(snapshot) -> bool:
    """True iff the frame holds no data yet because stats.db could not be
    read, so a build that can read it must still replace it (#1199 §4.3): an
    explicit deferral, or the hydrating bootstrap bundle beside a refused
    stats read. A frozen dashboard's settle loop runs while it is true."""
    if _tui_snapshot_is_stats_deferral(snapshot):
        return True
    return (_tui_is_hydrating_source_bundle(
                getattr(snapshot, "source_bundle", None))
            and bool(_tui_snapshot_stats_refusals(snapshot)))


def _tui_snapshot_stats_refusals(snapshot) -> set:
    """``(refusal, refusal_source)`` of every stats.db read refusal
    ``snapshot`` reports (#1199 §4.4)."""
    refusals = set()
    for item in getattr(snapshot, "sync_failures", None) or ():
        read = (item.get if isinstance(item, dict)
                else functools.partial(getattr, item))
        if (read("database", None) == "stats"
                and read("refusal", None) is not None):
            refusals.add((read("refusal", None), read("refusal_source", None)))
    return refusals


def _tui_snapshot_retries_stats(snapshot) -> bool:
    """True iff a frozen dashboard must build again by itself: the frame
    awaits stats.db, or it kept older rows because another process held
    stats.db when the user saved a setting or refreshed (#1103): a writer, or
    maintenance proven by its lock. Any other refusal, a leftover repair
    marker included, needs a repair that a retry cannot give."""
    return _tui_snapshot_awaits_stats(snapshot) or any(
        refusal == "busy" or (refusal, source) == ("maintenance", "lock")
        for refusal, source in _tui_snapshot_stats_refusals(snapshot))


def _tui_stats_refusal_fields(
        exc: BaseException) -> "tuple[str | None, str | None]":
    """``(refusal, refusal_source)`` of the stats.db refusal ``exc`` is or
    was raised from (#1199 §4.4), ``(None, None)`` when stats.db was not
    refused. Decided by type and typed fields, never by text. Corruption is
    not a refusal: the ``corruption`` flag carries it."""
    db = _cctally()._cctally_db
    chain: list = []
    link: "BaseException | None" = exc
    while link is not None and link not in chain:
        chain.append(link)
        link = link.__cause__
    reason = source = None
    for link in chain:
        if isinstance(link, _cctally_core.StatsReadInterrupted):
            link = link.refusal
        # A routed bulk child reports its failure by class name alone.
        child = getattr(getattr(link, "failure", None), "exc_class", None)
        if isinstance(link, db.StatsDbBusyError) \
                or child == "StatsDbBusyError":
            found = "busy"
        elif isinstance(link, db.StatsDbMaintenanceError) \
                or child == "StatsDbMaintenanceError":
            found = "maintenance"
            if getattr(getattr(link, "blocked_by", None), "contended", False):
                source = "lock"
        elif (isinstance(link, _cctally_core.StoreUnavailable)
                and getattr(link, "query_refusal", False)
                and link.store == "stats" and link.reason != "corrupt"):
            # Without SQLite's own text it is `busy` for a replaced file:
            # nothing kept the store locked.
            found = ("replaced" if link.reason == "busy"
                     and not link.sqlite_text else link.reason)
            if link.rollback_required:
                source = "rollback_required"
            elif getattr(link, "maintenance_source", None) == "lock":
                source = "lock"
        else:
            continue
        reason = reason or found
    return reason, source


class _StatsSnapshotCorruption(Exception):
    """Internal control signal for one post-query stats heal attempt."""

    def __init__(self, cause: Exception) -> None:
        self.cause = cause
        super().__init__(str(cause))


def _tui_attribute_corruption(
    conn: sqlite3.Connection,
    exc: Exception,
    *,
    database: str,
) -> tuple[str, bool]:
    """Classify corruption against the actual database at the catch site.

    Mixed stats/cache builders can surface the same SQLite message from either
    family. Only after a corruption-shaped exception do we run the expensive
    stats ``quick_check``: a failed/non-ok result positively attributes stats;
    an intact stats family leaves the failure attributed to cache. Explicit
    third-store ownership, including ``conversations``, is preserved without a
    stats probe. No path or exception-text parsing is used for database
    identity.
    """

    corruption = bool(_cctally()._is_sqlite_corruption_error(exc))
    attributed = database
    if database == "conversations":
        return database, corruption
    if corruption and database == "stats_or_cache":
        try:
            rows = conn.execute("PRAGMA quick_check").fetchall()
            stats_ok = len(rows) == 1 and tuple(rows[0]) == ("ok",)
            attributed = "cache" if stats_ok else "stats"
        except sqlite3.DatabaseError:
            attributed = "stats"
    return attributed, corruption


def _tui_is_query_maintenance(exc: BaseException, store: str) -> bool:
    """Whether ``exc`` is a query session's maintenance refusal of ``store``
    (the typed `StoreUnavailable`, or the error a command session maps it
    to), never an owner open's."""
    for candidate in (exc, getattr(exc, "__cause__", None)):
        if (isinstance(candidate, _cctally_core.StoreUnavailable)
                and getattr(candidate, "query_refusal", False)
                and candidate.store == store
                and candidate.reason == "maintenance"):
            return True
    return False


def _tui_is_stats_query_maintenance(exc: BaseException) -> bool:
    """Whether ``exc`` is a query session's maintenance refusal of stats.db
    (the typed `StoreUnavailable`, or the `StatsDbMaintenanceError` a command
    session maps it to), never an owner open's."""
    return _tui_is_query_maintenance(exc, "stats")


#: Set by a publisher that holds a coherent frame for the build it runs
#: (`_tui_keeping_last_coherent`); a build with no such publisher (the very
#: first build, a partial, a CLI render) records its legs as before.
_TUI_KEEP_LAST_COHERENT: "contextvars.ContextVar" = contextvars.ContextVar(
    "cctally_tui_keep_last_coherent", default=False)


@contextlib.contextmanager
def _tui_keeping_last_coherent(keep: bool):
    """Run a build whose publisher can keep its last coherent frame."""
    token = _TUI_KEEP_LAST_COHERENT.set(bool(keep))
    try:
        yield
    finally:
        _TUI_KEEP_LAST_COHERENT.reset(token)


class _TuiStoreRefusalPending(Exception):
    """A narrowed read met an owner-resolved refusal while the publisher
    holds a coherent frame (#787 / #861 spec 5.11), or a refused stats.db
    read ended the build whatever the publisher holds (#1199 §4.3,
    `_tui_stats_read_pending`). Carries the legs the build recorded up to
    it, this one included, for the kept frame."""

    def __init__(self, refusal, *, errors, failures) -> None:
        self.refusal = refusal
        self.errors = tuple(errors)
        self.failures = tuple(failures)
        # The store-independent precomputes the aborted build refreshed
        # (`_tui_build_snapshot_once`); None keeps the kept frame's own.
        self.doctor_payload: "dict | None" = None
        self.envelope_precompute: "dict | None" = None
        # The aborted build's display zone (R32-V3), for the zone-formatted
        # text the kept frame redraws; `display_tz_known` is False until the
        # build records it (a None zone is the host-local one).
        self.display_tz = None
        self.display_tz_known = False
        super().__init__(str(refusal))


#: #1199 §4.3: a build that ended on a refused stats.db read may already have
#: consumed input of its own tick, so no later tick may reuse the memo frame
#: as idle until a full build has succeeded. Builds are serialized.
_TUI_IDLE_VETO = [False]


def _tui_stats_read_pending(exc, *, errors=(),
                            failures=()) -> _TuiStoreRefusalPending:
    """The pending signal of a build that ended because stats.db was refused
    (#1199 §4.3): ``exc`` is the query refusal, or the owner open's
    `StatsDbBusyError`. Vetoes idle reuse until a full build succeeds."""
    _TUI_IDLE_VETO[0] = True
    refusal, source = _tui_stats_refusal_fields(exc)
    return _TuiStoreRefusalPending(
        exc,
        errors=[*errors, f"stats-read: {exc}"],
        failures=[*failures, SyncFailureAttribution(
            leg="stats-read", database="stats", corruption=False,
            refusal=refusal, refusal_source=source)])


def _tui_owner_resolved_refusal(exc: BaseException):
    """The query refusal ``exc`` carries for a reason the owner resolves
    (`_cctally_core.OWNER_RESOLVED_REASONS`; a dashboard or TUI build keeps
    its publisher's last coherent frame for them and tells the owner), else
    None. Only a query session's refusal counts, never an owner open's."""
    for candidate in (exc, getattr(exc, "__cause__", None)):
        if (isinstance(candidate, _cctally_core.StoreUnavailable)
                and getattr(candidate, "query_refusal", False)
                and candidate.reason in _cctally_core.OWNER_RESOLVED_REASONS):
            return candidate
    return None


def _tui_stats_lock_pending(conn, exc) -> "_TuiStoreRefusalPending | None":
    """The pending signal for ``exc``, SQLite's busy error from a leg that
    reads stats.db over ``conn`` and other stores beside it, when a writer
    still has stats.db locked; None when it was not that lock."""
    db = _cctally()._cctally_db
    if not db._is_sqlite_busy_error(exc):
        return None
    waits_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.execute("PRAGMA busy_timeout=0")
    try:
        conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    except sqlite3.OperationalError as probe:
        if db._is_sqlite_busy_error(probe):
            busy = db.StatsDbBusyError()
            busy.__cause__ = exc
            return _tui_stats_read_pending(busy)
    finally:
        conn.execute(f"PRAGMA busy_timeout={int(waits_ms)}")
    return None


def _tui_redraw_zone_text(frame, display_tz) -> dict:
    """The kept frame's zone-formatted text redrawn in ``display_tz`` from
    the instants its retained rows carry, with no store read (#787 / #861
    revision 33, R32-V3), as ``dataclasses.replace`` fields.

    Only the Blocks labels are server-formatted from an instant the row
    keeps (its UTC ``start_at``). The rest of a kept frame's zone-dependent
    text cannot be redrawn without the refused store: the Daily, Monthly and
    cache-report rows are calendar buckets in the old zone, the trend and
    weekly-history labels may come from a date with no instant, and the
    source bundle and Projects envelope carry windows computed in the old
    zone. Those wait for the next coherent build. Text the envelope or the
    client formats at render time (the header week, the reset) already
    follows the new zone."""
    from _lib_view_models import blocks_row_label
    rows = list(getattr(frame, "blocks_panel", None) or ())
    if not rows:
        return {}
    redrawn = []
    for row in rows:
        try:
            start = dt.datetime.fromisoformat(row.start_at)
        except (TypeError, ValueError):
            redrawn.append(row)
            continue
        redrawn.append(dataclasses.replace(
            row, label=blocks_row_label(start, display_tz)))
    return {"blocks_panel": redrawn}


def _tui_carried_frame_settings(frame, display_tz_pref_override) -> dict:
    """The settings saved since ``frame`` was built, for a publication that
    carries its rows because no build could run (#1103), as
    ``dataclasses.replace`` fields: the envelope's config precompute, whose
    display zone every render-time text follows, and the text
    `_tui_redraw_zone_text` can redraw. Reads no store. Never raises: a
    failed read keeps the settings the frame has."""
    try:
        raw_config = load_config()
        with _tui_owner_precompute_scope():
            precompute = _tui_precompute_envelope_config(raw_config)
        return {
            "envelope_precompute": precompute,
            **_tui_redraw_zone_text(frame, _resolve_display_tz_obj(
                _apply_display_tz_override(
                    raw_config, display_tz_pref_override))),
        }
    except Exception:  # noqa: BLE001 - the refused build is what is reported
        return {}


def _tui_last_coherent_frame(prior, pending: _TuiStoreRefusalPending, *,
                             now_utc: dt.datetime):
    """The publisher's last coherent frame, marked pending (spec 5.11).

    Every store-derived panel is the prior frame's. The failure fields and
    the clock change: ``last_sync_error`` and ``sync_failures`` carry the
    refused legs (the existing sync-failure chip and TUI banner read them)
    and ``last_sync_at`` stays the last successful build's, so the sync age
    keeps growing until a build the owner's resolution permits replaces it.
    The Doctor block and the config / update-state precompute, which read no
    refused store (AD28), are the aborted build's when it refreshed them, so
    a setting changed meanwhile reaches the frame, and zone-formatted text
    the frame's rows can redraw follows the aborted build's display zone
    (`_tui_redraw_zone_text`).

    #1199 §4.3: a prior frame with no data yet (a hydrating seed or a #932
    deferral frame) is kept too and stays hydrating, as does a first ingest's
    partial frame (`_tui_frame_to_keep`), whose data is not whole.
    """
    bundle = getattr(prior, "source_bundle", None)
    data_less = bundle is None or _tui_is_hydrating_source_bundle(bundle)
    hydrating = (bool(getattr(prior, "hydrating", False))
                 and (data_less
                      or not _tui_snapshot_is_stats_deferral(prior)))
    # #1179: a kept frame that stays loading waits for the refusal to end, so
    # an unadmitted rebuild it reported before is no longer what it waits for.
    refreshed = _tui_unbuilt_frame_reads(prior, ()) if hydrating else {}
    if pending.display_tz_known:
        refreshed.update(_tui_redraw_zone_text(prior, pending.display_tz))
    if pending.doctor_payload is not None:
        refreshed["doctor_payload"] = pending.doctor_payload
    if pending.envelope_precompute is not None:
        refreshed["envelope_precompute"] = pending.envelope_precompute
    error = "; ".join(pending.errors)
    return dataclasses.replace(
        prior,
        last_sync_error=error,
        upgrade_error=(error if len(pending.errors) == len(pending.failures)
                       else None),
        sync_failures=pending.failures,
        generated_at=now_utc,
        hydrating=hydrating,
        **refreshed,
    )


def _tui_frame_to_keep(prior, held):
    """The frame an ingesting tick keeps when its final build was refused:
    ``prior``, held before the tick, or, when that one has no data yet, the
    partial frame ``held`` this ingest published over it (#1199 §4.3), so
    panels already filled do not go back to loading. The partial saw only
    part of the ingest, so it stays marked as loading."""
    def data_less(frame):
        bundle = getattr(frame, "source_bundle", None)
        return bundle is None or _tui_is_hydrating_source_bundle(bundle)

    if data_less(prior) and not data_less(held):
        return dataclasses.replace(held, hydrating=True)
    return prior


def _tui_frame_is_coherent(frame) -> bool:
    """Whether a TUI frame is the last coherent one (5.11): a completed
    build (every build stamps `last_sync_at`; the empty initial frame does
    not) whose store reads all succeeded, or a frame kept from one."""
    return (getattr(frame, "last_sync_at", None) is not None
            and not getattr(frame, "store_leg_failed", False))


def _tui_dashboard_frame_is_coherent(frame) -> bool:
    """Whether a dashboard frame holds a completed build's data (5.11).

    The sync-mode seed and a startup deferral frame carry the hydrating
    bootstrap bundle, and a crash over the seed carries none; every frame a
    complete build published, and every frame kept from one, carries its real
    source bundle. A build that recorded a refused or failed store read (a
    `--no-sync` launch or a settings rebuild during a repair) is complete but
    not coherent (`store_leg_failed`)."""
    bundle = getattr(frame, "source_bundle", None)
    return (bundle is not None
            and not _tui_is_hydrating_source_bundle(bundle)
            and not getattr(frame, "store_leg_failed", False))


def _tui_capture_sync_failure(
    conn: sqlite3.Connection,
    errors: list[str],
    failures: list[SyncFailureAttribution],
    *,
    leg: str,
    database: str,
    exc: Exception,
    stats_heal_attempted: bool,
) -> None:
    """Record one attributed leg failure or request the single stats retry.

    A narrowed stats read refused for maintenance (#787 / #861 5.3: the
    interactive admission refuses at once, as `maintenance`) is not a leg
    failure: it is re-raised, so the build publishes nothing of its own and
    its publisher keeps the prior frame or the #932 deferral frame, exactly
    as when base's owner stats open met maintenance at the build's start. A
    frame recording it per leg would mix fresh panels with emptied stats
    ones.

    A narrowed read refused for a reason the owner resolves (spec 5.11: an
    absent store, a schema behind or ahead, a pending recovery or bridge)
    tells the owner. When the publisher holds a coherent frame it ends the
    build (`_TuiStoreRefusalPending`), and the publisher keeps that frame
    marked pending; on the very first build it is recorded per leg."""

    if _tui_is_stats_query_maintenance(exc):
        raise exc
    # #1199 §4.4: a stats.db refusal is its own whatever leg met it (the Codex
    # ingest's projection check fails as `sync-codex-cache`).
    stats_refusal, stats_refusal_source = _tui_stats_refusal_fields(exc)
    refusal = _tui_owner_resolved_refusal(exc)
    progress = None
    if refusal is not None:
        build = _TUI_BUILD_QUERY.get()
        if (build is not None and refusal.store == "cache"
                and refusal.reason == "schema_behind"
                and stats_refusal is None):
            progress = build.cache_upgrade
        _cctally_core.notify_owner(refusal.store, _cctally_core.Readiness(
            refusal.store, False, refusal.reason, frozenset()))
        if _TUI_KEEP_LAST_COHERENT.get():
            raise _TuiStoreRefusalPending(
                refusal,
                errors=[*errors, f"{leg}: {exc}"],
                failures=[*failures, SyncFailureAttribution(
                    leg=leg, database=refusal.store, corruption=False,
                    refusal=stats_refusal, cache_upgrade=progress,
                    refusal_source=stats_refusal_source)],
            )
    if stats_refusal is not None:
        attributed_database, corruption = "stats", False
    else:
        attributed_database, corruption = _tui_attribute_corruption(
            conn, exc, database=database
        )
    # #583 S2 §7. Mask the primary code out of the extended one: SQLite
    # reports extended codes such as SQLITE_BUSY_SNAPSHOT (517), which this
    # repository already contends with in its multi-writer cache and
    # conversations locking, and an unmasked comparison would miss the most
    # likely case. Numeric only — a string-only hop carrying "database is
    # locked" must not set the flag, because Preserve 10 forbids widening raw
    # text matching. `_is_sqlite_corruption_error` is the precedent for
    # reading the code and is untouched.
    code = getattr(exc, "sqlite_errorcode", None)
    sqlite_busy = bool(
        isinstance(code, int)
        and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    )
    failure = SyncFailureAttribution(
        leg=leg,
        database=attributed_database,
        corruption=corruption,
        sqlite_busy=sqlite_busy,
        cache_upgrade=progress if not corruption and not sqlite_busy else None,
        refusal=stats_refusal,
        refusal_source=stats_refusal_source,
    )
    if (
        failure.database == "stats"
        and failure.corruption
        and not stats_heal_attempted
    ):
        raise _StatsSnapshotCorruption(exc)
    failures.append(failure)
    errors.append(f"{leg}: {exc}")


def _tui_store_access():
    """`_cctally_store_access`, resolved at call time (conftest reloads it)."""
    import _cctally_store_access
    return _cctally_store_access


def _tui_open_cache_read():
    """A cache.db handle for one read unit of a snapshot builder (#787 / #861
    spec 5.7, AD21).

    Inside a query scope (the narrowed snapshot build, a request route) it is
    one query session, handed back as a `HeldSessionConnection` whose
    ``close()`` ends it; its transaction is the read unit's snapshot. An
    owner phase (`process`) keeps the owner opener, unchanged."""
    # #862 §5.5 amendment 5a: inside a build's open cut handle every cache
    # read unit borrows the handle's snapshot (its rollback and close leave
    # the snapshot to the handle's release), so the dispatch stamps, the
    # read scope, the reconciles and the source bundle all describe the
    # state the build's projections read.
    held = _cctally_read_model_query.held_connection()
    if held is not None:
        return held
    access = _tui_store_access()
    if access.reads_through_query():
        return access.held_session("cache")
    return _cctally().open_cache_db()


def _tui_open_source_read():
    """#1215: only the dashboard's cold source reads can admit a pending
    Claude export. Leave cut acquisition and the dispatch memo strict."""
    build = _TUI_BUILD_QUERY.get()
    if (build is not None and build.precompute_envelope
            and not _cctally_read_model_query.held_build()):
        # A failed or current source read revokes any earlier observation.
        build.cache_upgrade = None
        conn = _tui_store_access().held_dashboard_cache()
        build.cache_upgrade = conn.session.cache_upgrade
        return conn
    return _tui_open_cache_read()


def _tui_projects_cache_views(conn) -> None:
    """The two TEMP views the Projects envelope reads cache.db through.

    session_entries / session_files live in cache.db; the builder reads them
    via raw SQL keyed by the unqualified table names. SQLite's name
    resolution prefers the `main` schema, so create temporary views in
    `main` that point at the attached schema's tables. Aliasing via VIEWs
    keeps the builder portable: unit tests pass one conn carrying both
    schemas; production wiring uses an attached cache."""
    conn.execute(
        "CREATE TEMP VIEW IF NOT EXISTS session_entries AS "
        "SELECT * FROM cache_db.session_entries"
    )
    conn.execute(
        "CREATE TEMP VIEW IF NOT EXISTS session_files AS "
        "SELECT * FROM cache_db.session_files"
    )


def _tui_build_owner_phase(*, skip_sync: bool):
    """The snapshot build's owner phase (#787 / #861 spec 5.12, AD21).

    At the enclosing `process` authority it runs exactly the opens today's
    build ran first: the owner `open_db()` (cutover, content revision,
    migration-error reconciliation, epoch deferral and its rebuild-worker
    launch, which keep today's frame and exceptions) and, when the build
    ingests nothing, the owner `open_cache_db()` (create, migrate, recover)
    that today's first cache read performed; an ingesting build opens it in
    its refresh. Returns ``(narrow, stats_reader)``: whether the build then
    narrows to `query(interactive)`, and the per-statement stats reader its
    narrowed reads use (a stats read never holds a build-long transaction).
    A caller already inside a query scope gets the reader without the owner
    opens; a thread with no established authority gets ``None`` and keeps
    the owner connection.

    #1216 §5.7: inside a build that offers a deferral slot
    (`_TUI_OWNER_PHASE_DEFERRAL`), the no-ingest owner cache open is
    deferred to that build's own doctor recompute when
    `_cache_attach_needs_owner_open` finds no owner work (a present, at-head
    store with no repair marker or pending quarantine). That classifier
    reads the file without the WAL, so the open is deferred, never dropped:
    a doctor memo miss in the same build runs it before gathering."""
    access = _tui_store_access()
    narrow = access.holds_owner_startup()
    if not (narrow or access.reads_through_query()):
        return False, None
    if narrow:
        open_db().close()
        if skip_sync:
            slot = _TUI_OWNER_PHASE_DEFERRAL.get()
            if slot is not None and not _tui_cache_needs_owner_open():
                slot.append(_tui_deferred_cache_owner_open)
            else:
                try:
                    _cctally().open_cache_db().close()
                except Exception:  # noqa: BLE001 — the reads report it
                    # An owner cache open that cannot complete leaves the
                    # store unreadable; each narrowed read then records its
                    # own failure leg, as today's reads did.
                    pass
    # #862 Task B: the reader keeps its connection between read units (each
    # unit still admitted, bound and ended), so the build's many small stats
    # reads do not each re-open and re-parse the stats schema; the build's
    # `finally` closes it.
    return narrow, access.statement_reader("stats", startup=False,
                                           reuse_connection=True)


def _tui_deferred_cache_owner_open() -> None:
    """The owner phase's cache open, run by the same build's doctor
    recompute (#1216 §5.7), with the owner phase's failure handling."""
    try:
        _cctally().open_cache_db().close()
    except Exception:  # noqa: BLE001 — the gather reports the store
        pass


def _tui_cache_needs_owner_open() -> bool:
    """`_cache_attach_needs_owner_open`, True when it cannot decide."""
    try:
        return bool(_cctally()._load_sibling(
            "_cctally_cache")._cache_attach_needs_owner_open())
    except Exception:  # noqa: BLE001 — undecided: open as before
        return True


#: #1216 §5.7: the slot a build offers its own owner phase for a deferred
#: owner cache open (a list the phase appends the opener to), set only
#: around that call.
_TUI_OWNER_PHASE_DEFERRAL: "contextvars.ContextVar" = contextvars.ContextVar(
    "cctally_tui_owner_phase_deferral", default=None)

#: #1218: the Doctor memo's dependency key that the running refresh read on
#: its ingest connection, for the build it starts, or ``None``.
_TUI_TICK_DOCTOR_DEPENDENCY: "contextvars.ContextVar" = contextvars.ContextVar(
    "cctally_tui_tick_doctor_dependency", default=None)


def _tui_cache_write_stamp():
    """What every commit to cache.db moves: the identity, size and mtime of
    the store and of its WAL. ``None`` when it cannot be read."""
    stamp = []
    try:
        for path in (str(_cctally_core.CACHE_DB_PATH),
                     f"{_cctally_core.CACHE_DB_PATH}-wal"):
            st = os.stat(path)
            stamp.append((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
    except OSError:
        return None
    return tuple(stamp)


def _tui_tick_doctor_dependency(conn):
    """``(stamp, key)``: `codex_quota_conflict_dependency` on the refresh's
    own connection, with the store's write stamp taken before it. The build
    uses the key only while the stamp still holds, so it is the key a read of
    its own would return. ``None`` when either cannot be read."""
    try:
        if conn.in_transaction:
            return None         # its snapshot may predate the stamp
        stamp = _tui_cache_write_stamp()
        if stamp is None:
            return None
        return stamp, _cctally()._load_sibling(
            "_cctally_doctor").codex_quota_conflict_dependency(conn)
    except Exception:  # noqa: BLE001 — the build falls back to its own read
        return None


#: #1216 §5.7: the deferred owner cache open of the build running in this
#: context, as a zero-argument callable, or ``None``. The build sets it for
#: its own doctor precompute only and resets it with its token in a
#: ``finally``; `_tui_precompute_doctor_payload`'s memo-miss computation runs
#: it before gathering. Every other caller of the doctor helper (owner
#: recovery, standalone gathers, other threads) sees ``None``.
_TUI_DEFERRED_CACHE_OWNER_OPEN: "contextvars.ContextVar" = (
    contextvars.ContextVar("cctally_tui_deferred_cache_owner_open",
                           default=None))


#: The snapshot build in progress on this thread, when it runs narrowed
#: (#787 / #861 spec 5.12). Read by a step the build must run at the owner's
#: authority (the Doctor precompute's diagnostic gather).
_TUI_BUILD_QUERY: "contextvars.ContextVar" = contextvars.ContextVar(
    "cctally_tui_build_query", default=None)


class _TuiCodexReadScopeOwner:
    """Owner-local state of the #1108 current-root read-scope resolver.

    ``retained`` is the canonical evidence the last resolution returned;
    ``sync_stats`` is this tick's Codex ingest result, handed from the
    decoupled ingest to the build that follows it and consumed once. One
    instance lives on the dashboard's locked rebuild body, next to its
    ingest frontier, and is reached only under that body's lock.
    """

    __slots__ = ("retained", "sync_stats", "codex_covered",
                 "codex_scope_memo", "codex_census_memo")

    def __init__(self) -> None:
        self.retained = None
        self.sync_stats = None
        # #789 spec 5.8: whether this owner's latest Codex accounting plan was
        # covered (a fallback plan discards the read-scope memo), and the
        # memo itself (`_cctally_cache.codex_read_scope_memo`).
        self.codex_covered = False
        self.codex_scope_memo = None
        # #789 fix round 1: the Doctor census's memoized container listing
        # (`_cctally_cache.codex_census_containers`), same validity.
        self.codex_census_memo = None


#: The owner state of the build running in this context (#1108). Set only by
#: the dashboard's locked rebuild body around its builds, so a request thread
#: never reads it; a build with none resolves from scratch and retains nothing.
_TUI_CODEX_SCOPE_OWNER: "contextvars.ContextVar" = contextvars.ContextVar(
    "cctally_tui_codex_scope_owner", default=None)


def _tui_codex_scope_clock() -> float:
    """The resolver's monotonic clock (a seam for the age-bound tests)."""
    return time.monotonic()


def _tui_resolve_codex_read_scope(sync_stats=None):
    """Resolve this tick's Codex read scope (#1108 spec §3.2)."""
    return _tui_resolve_codex_read_scope_evidence(sync_stats)[0]


def _tui_resolve_codex_read_scope_evidence(sync_stats=None):
    """This tick's Codex read scope and the evidence it was resolved from.

    Runs once per owner build, before the dispatch-key comparison, over one
    cache read unit. The clock is read BEFORE resolution, so a scope this
    call discovers is anchored no later than its discovery began. The
    evidence carries the discovery the source build re-checks the no-lag gate
    with on its own pinned read (`_tui_build_source_bundle`).
    """
    # #862 §5.5 amendment 5a: the read scope selects what the build
    # publishes, so a held build reads it in its cut handle.
    _cctally_read_model_query.require_handle("codex read scope")
    owner = _TUI_CODEX_SCOPE_OWNER.get()
    long_lived = owner is not None
    if owner is None:
        owner = _TuiCodexReadScopeOwner()
    stats = sync_stats if sync_stats is not None else owner.sync_stats
    now_monotonic = _tui_codex_scope_clock()
    cache_mod = _cctally()._load_sibling("_cctally_cache")
    conn = _tui_open_source_read()
    try:
        # #789 spec 5.8: only a long-lived (dashboard) owner memoizes its
        # discovery; a one-shot computes the scope once per invocation.
        scope, evidence = cache_mod.resolve_codex_read_scope(
            conn, sync_stats=stats, retained=owner.retained,
            now_monotonic=now_monotonic,
            memo_owner=owner if long_lived else None)
    finally:
        conn.close()
    # Consumed only by a resolution that succeeded: one that raised leaves
    # the tick's whole-walk scope for the build that follows it.
    owner.sync_stats = None
    owner.retained = evidence
    return scope, evidence


def _tui_codex_root_scope_identity(scope):
    return _cctally()._load_sibling(
        "_cctally_cache").codex_root_scope_identity(scope)


def _tui_published_codex_root_scope(bundle, attempted):
    """The read scope ``bundle``'s Codex generation was built under (#1108 V3).

    Read from the generation's own ``clock_data`` stamp, so a bundle retained
    across a lost race or a failed rebuild keeps ITS scope. ``attempted``
    (the scope this tick applied) answers only for a bundle whose Codex
    carries no stamp: none at all, an unavailable state, or the seed.
    """
    codex = (bundle.sources.get("codex")
             if isinstance(bundle, SourceDashboardBundle) else None)
    clock = getattr(codex, "clock_data", None)
    if isinstance(clock, Mapping) and _CODEX_ROOT_SCOPE_KEY in clock:
        return clock[_CODEX_ROOT_SCOPE_KEY]
    return attempted


def _tui_dispatch_key_with_applied_scope(dispatch_key, applied_scope):
    """``dispatch_key`` with its sixth element, the read-scope identity,
    naming the scope the published Codex was APPLIED under (#1108)."""
    return (*dispatch_key[:5], _tui_codex_root_scope_identity(applied_scope))


class _TuiBuildQueryScope:
    """The snapshot build's `query(interactive)` phase (#787 / #861 spec 5.12).

    Entered after the build's owner phase (the owner opens and the ingest, at
    `process`) and left before the post-query heal. A scope only narrows, so
    the Doctor precompute, whose gather narrows from the owner to
    `diagnostic`, leaves it for that gather and comes back (`outside`):
    sequential phases under one enclosing authority, as spec 5.1 permits."""

    def __init__(self, *, precompute_envelope: bool) -> None:
        self.precompute_envelope = precompute_envelope
        self.cache_upgrade: tuple[int, int] | None = None
        self._cm = None

    def enter(self) -> None:
        if self._cm is None:
            cm = _cctally_core.authority_scope("query", policy="interactive")
            cm.__enter__()
            self._cm = cm

    def exit(self) -> None:
        cm, self._cm = self._cm, None
        if cm is not None:
            cm.__exit__(None, None, None)

    @contextlib.contextmanager
    def outside(self):
        if self._cm is None:
            yield
            return
        self.exit()
        try:
            yield
        finally:
            self.enter()


@contextlib.contextmanager
def _tui_owner_precompute_scope():
    """The owner phase of the Doctor and envelope precomputes (#787 / #861
    spec 5.12, AD28): outside the snapshot build's narrowed query reads, at
    the owner's `process` authority. The Doctor gather's database-reading
    legs open their own diagnostic sessions, as CLI `doctor`'s do; its other
    legs (keychain, lock state, filesystem facts) are owner work. Entered
    inside a query scope that is not the build's (a request route) the
    `process` scope is a widening and raises, as it must: a request never
    gathers. #862 §5.5 amendment 5a: never inside a build's open cut handle
    (`HeldSnapshotViolation`)."""
    _cctally_read_model_query.forbid_owner_step("owner precompute")
    build = _TUI_BUILD_QUERY.get()
    with (build.outside() if build is not None
          else contextlib.nullcontext()):
        with _cctally_core.authority_scope("process"):
            yield


#: The Doctor gather's scope; one shape for every caller (AD28).
_tui_doctor_gather_scope = _tui_owner_precompute_scope


def _tui_heal_post_query_stats(exc: Exception) -> bool:
    """Invoke the existing stats replacement engine after all handles close."""

    import _cctally_store

    heal = getattr(_cctally_store, "HEAL_HOOK", None)
    if heal is None:
        return False
    try:
        return bool(heal("stats", exc, post_query=True))
    except Exception as heal_exc:  # noqa: BLE001 — snapshot must still degrade
        eprint(f"[heal] dashboard stats auto-heal failed: {heal_exc}")
        return False


# ── #1156: bounded retry of a failed panel read on the idle path ──────────
#: The wait after an unsuccessful retry, measured on `time.monotonic()`
#: from the completion of its outermost build call (spec §5.3). The same
#: interval as `_lib_source_retry.PARTIAL_RETRY_INTERVAL`.
_TUI_PANEL_RETRY_INTERVAL_S = 120.0
#: The read legs whose failure leaves a memoized frame's panels incomplete
#: (spec §5.1). An owner-resolved refusal recorded per leg uses the same
#: names. Refresh, dispatch, precompute and bookkeeping legs are absent on
#: purpose: their failure leaves every panel as complete as it was.
_TUI_PANEL_RETRY_LEGS = frozenset({
    "current-week", "forecast", "trend", "sessions", "milestones",
    "weekly-history", "weekly-periods", "monthly-periods",
    "blocks-panel", "daily-panel", "alerts",
    "meter_rate_changes", "quota_rate_change", "five-hour-milestones",
    "week-index",
    "projects-envelope", "projects-cross-nav-bind",
    "cache-report", "evidence-eligibility",
})
#: #1179 spec §5.2: failed root leg to the panel reads it empties. A read leg
#: absent here (the optional rate line, the cross-nav text, the evidence
#: instant) leaves no panel claiming emptiness.
_TUI_PANEL_READ_LEGS = {
    "alerts": ("alerts",),
    "blocks-panel": ("blocks",),
    "cache-report": ("cache-report",),
    "current-week": ("current-week", *CURRENT_WEEK_DEPENDENT_READS),
    "daily-panel": ("daily",),
    "five-hour-milestones": ("five-hour-milestones",),
    "forecast": ("forecast",),
    "meter_rate_changes": ("meter-rate-changes",),
    "milestones": ("milestones",),
    "monthly-periods": ("monthly",),
    "projects-envelope": ("projects",),
    "sessions": ("sessions",),
    "trend": ("trend",),
    "week-index": ("week-index",),
    "weekly-history": ("trend-history",),
    "weekly-periods": ("weekly",),
}
#: Every panel read ID of the wire's `panel_read_failures` (spec §5.1).
PANEL_READ_IDS: "tuple[str, ...]" = tuple(sorted(
    {read for reads in _TUI_PANEL_READ_LEGS.values() for read in reads}))


def _tui_panel_read_failures(legs) -> "tuple[str, ...]":
    """The panel reads the failed root ``legs`` emptied, sorted, unique."""
    return tuple(sorted({
        read for leg in legs for read in _TUI_PANEL_READ_LEGS.get(leg, ())}))


#: The tail leg: a keyed build whose source bundle failed with no bundle to
#: retain publishes none, so the source panels are incomplete (spec §5.1).
_TUI_PANEL_RETRY_TAIL_LEG = "source-bundle"
#: Legs the Claude source does not project from the legacy panels (spec
#: §5.5): the cross-nav `project_key` is stripped, the cache report is not
#: projected, evidence eligibility has its own `:e` version leg, and the
#: tail leg is the bundle itself.
_TUI_PANEL_RETRY_NOT_CLAUDE = frozenset({
    "projects-cross-nav-bind", "cache-report", "evidence-eligibility",
    _TUI_PANEL_RETRY_TAIL_LEG,
})
#: The carried entry's leg (spec §5.4). It matches none of the classifier's
#: present-tense branches, so carried-only evidence classifies `server_sync`.
_TUI_PANEL_RETRY_CARRIED_LEG = "panel-retry"


@dataclass(frozen=True)
class _TuiPanelRetry:
    """The outstanding failed legs of a memoized frame and its episode
    deadline (#1156 spec §5.1). Private: never journaled, stored or
    published, except as the envelope's derived Projects flag (§5.7).

    ``not_before`` is on `_tui_panel_retry_now()`'s clock: ``-inf`` is due
    now (a new episode), ``+inf`` is pending settlement (an attempt in
    flight, or a continuing frame its outermost call has not settled)."""
    legs: tuple[str, ...]
    not_before: float


def _tui_panel_retry_now() -> float:
    """The monotonic clock of the panel-retry episode (a test seam)."""
    return time.monotonic()


def _tui_claude_projection_legs(legs) -> tuple[str, ...]:
    """The legs of ``legs`` the Claude source projects (spec §5.5), sorted
    and unique: the qualifying legs minus `_TUI_PANEL_RETRY_NOT_CLAUDE`."""
    return tuple(sorted({
        leg for leg in legs
        if leg in _TUI_PANEL_RETRY_LEGS
        and leg not in _TUI_PANEL_RETRY_NOT_CLAUDE}))


def _tui_panel_retry_legs(attributions, *, read_failures_start: int,
                          tail_leg: bool,
                          inherited: "tuple[str, ...]") -> tuple[str, ...]:
    """A build's outstanding legs (spec §5.1), ordered and unique: its
    failed qualifying read legs from ``read_failures_start`` on, then the
    tail leg when ``tail_leg``, then ``inherited`` (the memo record's
    Claude-projection legs when the published Claude state was not
    constructed by this build)."""
    legs: list[str] = []
    for failure in list(attributions)[read_failures_start:]:
        leg = getattr(failure, "leg", None)
        if leg in _TUI_PANEL_RETRY_LEGS and leg not in legs:
            legs.append(leg)
    if tail_leg and _TUI_PANEL_RETRY_TAIL_LEG not in legs:
        legs.append(_TUI_PANEL_RETRY_TAIL_LEG)
    for leg in inherited:
        if leg not in legs:
            legs.append(leg)
    return tuple(legs)


def _tui_panel_retry_carried(rec: "_TuiPanelRetry") -> tuple:
    """The one carried ``(error text, attribution)`` entry of a frame with
    an outstanding record (spec §5.4). It names the legs, never a raw
    historical exception text."""
    return (
        f"{_TUI_PANEL_RETRY_CARRIED_LEG}: {', '.join(rec.legs)} "
        "awaiting recovery",
        SyncFailureAttribution(leg=_TUI_PANEL_RETRY_CARRIED_LEG,
                               database="other", corruption=False),
    )


def _tui_claude_failed_version_suffix(legs: "tuple[str, ...]") -> str:
    """The Claude version's `:f` provenance suffix (spec §5.5): a short
    stable digest of the sorted Claude-projection legs missing from the
    inputs, or ``""`` for none (every other store keeps its bytes)."""
    if not legs:
        return ""
    digest = hashlib.sha256(
        ",".join(sorted(legs)).encode("utf-8")).hexdigest()[:12]
    return f":f{digest}"


@dataclass
class DataSnapshot:
    """All data needed to render one TUI frame. Produced by sync thread,
    consumed by main thread. Treat as immutable."""
    current_week: TuiCurrentWeek | None
    forecast: Any | None          # ForecastOutput from _compute_forecast
    trend: list[TuiTrendRow]
    sessions: list[TuiSessionRow]
    last_sync_at: float | None    # monotonic (time.monotonic())
    last_sync_error: str | None
    generated_at: dt.datetime     # wall-clock UTC for displayed timestamps
    sync_failures: tuple[SyncFailureAttribution, ...] = ()
    # ---- v2 additions (spec §4.5) ----
    percent_milestones: list[TuiPercentMilestone] = field(default_factory=list)
    weekly_history: list[TuiTrendRow] = field(default_factory=list)
    # ---- v2.1 additions: dashboard Weekly / Monthly panels ----
    weekly_periods:  list[WeeklyPeriodRow]  = field(default_factory=list)
    monthly_periods: list[MonthlyPeriodRow] = field(default_factory=list)
    # ---- v2.2 additions: dashboard Blocks / Daily panels ----
    blocks_panel: list[BlocksPanelRow] = field(default_factory=list)
    daily_panel:  list[DailyPanelRow]  = field(default_factory=list)
    # ---- threshold-actions T5: snapshot alerts envelope array ----
    # Populated at sync-thread snapshot-build time by
    # `_build_alerts_envelope_array(conn)`. Single source of truth for
    # both the dashboard panel (slices to 10) and the modal (renders all
    # 100). Empty list when alerts feature is disabled, no rows have
    # `alerted_at` set, or DB read fails (sub-build catches the exception
    # and records it on `last_sync_error`). Stored as
    # already-envelope-shaped dicts so `snapshot_to_envelope` stays a
    # pure renderer (no DB I/O on the dashboard hot path; mirrors how
    # `current_week.five_hour_block` is precomputed via
    # `_select_current_block_for_envelope`).
    alerts: list[dict] = field(default_factory=list)
    # #575: the stored alerts whose time cannot be read, collected on every
    # build (`AlertTimeFinding`). No list shows them, and nothing failed, so
    # they are neither an alert nor a sync failure.
    alert_diagnostics: tuple = ()
    # #661 S2 §6.1: the non-threshold rate-change family's wire rows, built
    # beside `alerts` at sync time for the same reason — the envelope stays a
    # pure renderer.
    meter_rate_changes: list[dict] = field(default_factory=list)
    # #661 S2 §6.6: the DERIVED marker state — the active open regime has a
    # confirmed predecessor — read from the calibration file at sync time so
    # the envelope stays a pure renderer. `None` means no change is active,
    # which is also what an absent, malformed or quarantined calibration
    # renders. Distinct from `meter_rate_changes` above, which is the event
    # HISTORY; this is whether the current regime is a successor. With several
    # accounts it is the one `current_week` shows (#1038).
    quota_rate_change: "dict | None" = None
    # ---- 5h in-place credit (v1.7.x) ----
    # Already-envelope-shaped dicts for the CurrentWeekModal's new 5h
    # milestone timeline (spec §5.3, Codex r1 finding 3). Parallel to
    # ``percent_milestones`` (which carries the WEEKLY timeline). Loaded
    # at sync-thread time so ``snapshot_to_envelope`` stays a pure
    # renderer; empty list when no current 5h block is bound.
    five_hour_milestones: list[dict] = field(default_factory=list)
    # ---- hero-modal historical milestones (spec §1a/§3) ----
    # Compact per-week navigation index for the CurrentWeekModal's week
    # chip (build_claude_week_index). Built ONLY on the non-idle rebuild
    # and stored here so ``snapshot_to_envelope`` stays a pure serializer;
    # the idle path carries it forward via ``dataclasses.replace``. Empty
    # list on first paint / when the DB read fails.
    week_index: list[dict] = field(default_factory=list)
    # ---- view-model unification (Bundle 1): pre-computed totals ----
    # Populated by the sync thread as sum-over-visible-rows over the
    # panel rows ``_dashboard_build_{daily,monthly,weekly}_periods``
    # returned (see ``_tui_build_snapshot``); the dashboard envelope
    # adapter emits these as ``<domain>.total_cost_usd`` /
    # ``total_tokens`` so the React panels stop running
    # ``rows.reduce(...)`` in JS. Sum-over-visible-rows is a structural
    # invariant: ``total === sum(rows[*].cost_usd)`` by construction —
    # see ``test_weekly_envelope_total_matches_sum_of_visible_rows``.
    # ``trend_avg_dollars_per_pct`` is sourced from ``build_trend_view``
    # (3-sample-rule mean per spec §4.3). Defaults preserve
    # compatibility with pre-Bundle-1 fixture modules that construct
    # ``DataSnapshot`` positionally. Spec §6.6.
    daily_total_cost_usd: float = 0.0
    daily_total_tokens: int = 0
    monthly_total_cost_usd: float = 0.0
    monthly_total_tokens: int = 0
    weekly_total_cost_usd: float = 0.0
    weekly_total_tokens: int = 0
    # Blocks domain (issue #56). ``BlocksPanelRow`` doesn't carry token
    # columns, so the cost total alone preserves the structural
    # ``total === sum(visible rows).cost_usd`` invariant; ``blocks_total_tokens``
    # is sourced from the same ``BlocksView`` build so both scalars
    # come from a single typed pass.
    blocks_total_cost_usd: float = 0.0
    blocks_total_tokens: int = 0
    trend_avg_dollars_per_pct: float | None = None
    # Trend modal median (issue #59). Sourced from
    # ``build_trend_view``'s ``median_dpp_non_current_4w`` field — the
    # last-4-non-current dpp median TrendModal.tsx used to compute
    # client-side. Populated by the sync thread off the 12-row history
    # build (NOT the 8-row panel build); the dashboard envelope adapter
    # emits this as ``trend.history_median_dpp``. ``None`` for fixture
    # modules that construct ``DataSnapshot`` positionally without
    # going through ``_tui_build_snapshot``; the React modal keeps a
    # client-side fallback for that case.
    trend_history_median_dpp: float | None = None
    # Forecast domain (issue #57). ``ForecastView`` wraps
    # ``ForecastOutput`` and surfaces the per-method projection /
    # verdict / header-routing / budget fields the dashboard envelope
    # adapter used to re-derive inline. Field is ``None`` for fixture
    # modules that construct ``DataSnapshot`` directly without going
    # through ``_tui_build_snapshot``; the envelope adapter falls
    # back to the legacy inline routing in that case.
    forecast_view: Any | None = None
    # Projects panel + modal envelope block (spec §5.2 /
    # 2026-05-19-projects-panel-design.md). Populated on the sync
    # thread by ``_build_projects_envelope`` (per-tick DB-touching
    # aggregation that runs alongside the existing per-panel builds);
    # the dashboard's pure ``snapshot_to_envelope`` reads this back
    # unchanged and assigns it to ``envelope["projects"]``. ``None``
    # on first tick before sync completes — the TS envelope mirror
    # declares ``ProjectsEnvelope | null`` and the client renders the
    # panel-empty state until the next tick replaces it.
    projects_envelope: dict | None = None
    # Cache-report panel + modal envelope block (spec
    # 2026-05-21-cache-report-panel-design.md §4.2). Populated on the
    # sync thread by ``build_cache_report_snapshot`` alongside the
    # existing projects build. The dashboard's
    # ``snapshot_to_envelope`` reads this back unchanged and assigns it
    # to ``envelope["cache_report"]``. ``None`` on first tick before
    # sync completes — the TS envelope mirror declares
    # ``CacheReportEnvelope | null`` and the client renders the
    # panel-empty state until the next tick replaces it.
    cache_report: Any | None = None
    # ---- #268 M4: doctor / config / update-state precompute (spec §6) ----
    # ``snapshot_to_envelope`` used to fork the `security` keychain subprocess
    # (via ``doctor_gather_state``) + read ``config.json`` + the update-state
    # files once PER SSE CLIENT PER TICK. These fields carry those reads,
    # precomputed ONCE per rebuild on the sync thread (doctor behind a
    # short-TTL memo), so the envelope stays a pure renderer — mirroring how
    # ``alerts`` / ``five_hour_milestones`` are already precomputed.
    #   * ``doctor_payload`` — the small severity/counts/fingerprint envelope
    #     block (``{severity, counts, generated_at, fingerprint}`` or a
    #     ``_error`` FAIL block). ``None`` on the first/empty snapshot and on
    #     fixtures constructed positionally → the envelope falls back to
    #     computing inline (existing behavior).
    #   * ``envelope_precompute`` — ``{config, update_state, update_suppress}``
    #     the envelope derives its ``display`` / ``alerts_settings`` / ``budget``
    #     / ``dashboard`` / ``update`` blocks from purely. ``None`` → the
    #     envelope falls back to reading ``config.json`` / the update-state
    #     files inline.
    # Both default at the END with ``None`` so positional fixture constructors
    # keep working, and both are carried forward on a sync crash (Codex F6).
    doctor_payload: dict | None = None
    envelope_precompute: dict | None = None
    # ---- #278 Theme A: first-paint hydration latch ----
    # ``True`` ONLY on data that is genuinely still being assembled — the
    # cheap first-paint seed (``_dashboard_initial_snapshot`` on a normal
    # launch) and A2's throttled partial republishes (set on a
    # ``dataclasses.replace`` copy for the PUBLISH only, never dirtying the
    # object the dispatch memo retains). Every path that yields
    # complete/stable data leaves/forces it ``False``: a fresh full build is
    # ``False`` for free (this default), and each ``dataclasses.replace``
    # clone site that copies a prior snapshot's value (idle short-circuit,
    # update-check republish, run-sync/settings republish) forces it back to
    # ``False``. Serialized into the dashboard envelope by
    # ``snapshot_to_envelope`` (additive key ``"hydrating"``); consumers
    # tolerate unknown keys, and it appears in NO ``--json``/CLI surface.
    # Placed LAST with a default so positional fixture constructors keep
    # working.
    hydrating: bool = False
    # ---- #583 S2: queue / activity state ----
    # Owned by ``_SnapshotRef`` and merged in at ``set()`` / mutation time.
    # Builders never populate it: A2 and the final publish both replace the
    # snapshot wholesale, so a request accepted mid-build would have its
    # counter overwritten by the older object the builder had assembled.
    # ``None`` means "no activity known yet"; the envelope renders that as an
    # idle object. Trailing default so positional fixture constructors keep
    # working; appears in NO ``--json``/CLI surface.
    sync_activity: dict | None = None
    # ---- #300: change-signal for the dashboard's lazy detail fetchers ----
    # A compact, deterministic string derived from the whole DB dispatch
    # signature (``_snapshot_data_version(dispatch_sig)``): it changes iff ANY
    # DB input the detail endpoints read changed (session entries, weekly
    # usage/cost, reset events, codex entries, cache generation), and stays flat
    # on an idle tick (idle ⇔ signature unchanged). Empty string when no
    # dispatch signature was computed — the TUI / non-precompute path, which
    # never consumes it. Serialized into the dashboard envelope by
    # ``snapshot_to_envelope`` as ``"data_version"`` so the browser's
    # session-modal / projects-drill / conversation-outline fetchers revalidate
    # on an actual DATA-CHANGE signal instead of the 5s ``generated_at``
    # heartbeat (#300). The idle short-circuit carries it forward via
    # ``dataclasses.replace`` (idle ⇒ signature unchanged ⇒ same value).
    # Trailing default so positional fixture constructors keep working; appears
    # in NO ``--json``/CLI surface.
    data_version: str = ""
    # Dashboard-only #294 S4 provider bundle.  The terminal TUI's normal data
    # path deliberately leaves this ``None`` and never touches Codex dashboard
    # ingest/read-model work.  It remains trailing/defaulted for every legacy
    # positional fixture constructor.
    source_bundle: SourceDashboardBundle | None = None
    # #836 spec 5.7 item 2: the earliest instant after this build's as-of at
    # which evidence the build excluded by that as-of becomes eligible — a
    # weekly sample captured after it, a reset taking effect (or detected)
    # after it — or None (`_tui_evidence_eligible_at`). The clock is frozen
    # before the dispatch signature is read, so such a row is counted by the
    # signature yet excluded by the build; the idle gate refuses once a tick's
    # instant reaches this, and the Claude source version carries it, so the
    # tick that admits the evidence rebuilds and refuses source reuse.
    # Never published. Idle copies carry it unchanged. LAST, with a default,
    # for the positional constructors.
    evidence_eligible_at: dt.datetime | None = None
    # #787 / #861 spec 5.11: True when the build that produced this frame's
    # panels recorded a refused or failed store read (a leg after the owner
    # phase whose failure names a database). Such a frame is not the last
    # coherent one a publisher keeps under an owner-resolved refusal
    # (`_tui_frame_is_coherent`): a launch build under a cache repair would
    # otherwise be republished for as long as any later build met a refusal.
    # Every copy of a frame (idle, kept, crash, republish) carries it. Never
    # published; trailing default for the positional constructors.
    store_leg_failed: bool = False
    #: #1108 spec §3.2: the owner tick's resolved current-root read scope
    #: (a ``_CodexPruneScope``, or None for no withholding). Private and never
    #: published; the detail route and the share render read it so a request
    #: path never discovers. Every copy of a frame carries it.
    codex_root_scope: Any | None = None
    #: #1156 spec §5.1: the failed legs this frame's panels still miss and
    #: their retry episode's deadline, or None for a complete frame. Private
    #: and never serialized (the envelope derives only the §5.7 Projects
    #: flag); every `dataclasses.replace` copy carries it.
    panel_retry: "_TuiPanelRetry | None" = None
    #: #888 S2 §5.1: a keyed full build kept the prior source bundle after a
    #: source failure, so the bundle memoized under this frame's dispatch key
    #: was built from older evidence. The idle gate refuses the idle clock
    #: while it is set (the bounded adapter runs instead); only a validated
    #: replacement clears it. Private, never serialized or persisted.
    retained_failure: bool = False
    #: #888 S2 §5.2: the providers this frame's source attempt served from
    #: the prior generation (a whole-bundle fallback retains both). `finish`
    #: never records them as the live publication and #1196 never releases
    #: their hold on them. Private, never serialized or persisted.
    retained_providers: frozenset = frozenset()
    #: #960: one Current Week per Claude account of a decorated store, in the
    #: account roster's order, published as `claude_current_weeks`. Empty
    #: below the R8 threshold and on a terminal build.
    claude_account_weeks: "tuple[TuiClaudeAccountWeek, ...]" = ()
    #: #1179 spec §5.3: the panel reads (`PANEL_READ_IDS`) whose failure left
    #: this frame's top-level rows empty or missing. It describes the rows it
    #: travels with, so every copy of a frame carries it and a freeze replaces
    #: it for exactly the panels it replaces. Published under `legacy`.
    panel_read_failures: "tuple[str, ...]" = ()
    #: #1168: the 5h anchors `blocks_panel` was grouped with
    #: (`_lib_blocks.pack_recorded_anchors`), or None when they are unknown.
    #: Installed and replaced only together with those rows. Server-private,
    #: never serialized.
    blocks_panel_anchors: "tuple | None" = None
    # #1215: retain the exact immutable error assembled with the sidecars.
    # A later ingest can add an untyped error without changing the sidecars.
    upgrade_error: str | None = field(default=None, repr=False)

    @property
    def cache_upgrade(self) -> tuple[int, int] | None:
        """Only the current export's refusals and their own retry qualify."""
        if not self.upgrade_error or self.last_sync_error is not self.upgrade_error:
            return None
        failures = self.sync_failures
        if self.panel_retry is not None:
            if (not failures or failures[-1].leg != _TUI_PANEL_RETRY_CARRIED_LEG
                    or not set(self.panel_retry.legs) <= {f.leg for f in failures[:-1]}):
                return None
            failures = failures[:-1]
        if failures and all(f.cache_upgrade is not None for f in failures):
            return failures[-1].cache_upgrade
        return None

    @classmethod
    def synthesize_for_marketing(cls, *, as_of_iso: str) -> "DataSnapshot":
        """Build a deterministic DataSnapshot for README screenshot pipelines.

        Used by tests/fixtures/readme/tui_snapshot.py when run via
        `cctally tui --render-once --snapshot-module ...`. Numbers are
        narratively coherent with the marketing fixture's stats.db /
        cache.db so the TUI shot, the dashboard shots, and the report/
        forecast SVGs all tell the same story (current-week 53% used,
        $28.62 spent, in-progress Thursday with a WARN ~104% projection).

        Mirrors the 8-week trend table seeded by build-readme-fixtures.py
        (`_populate_weeks`) so the TUI's Trend panel shows the same
        $/1% arc the dashboard's Trend modal does.

        Dev-only — production code paths never invoke this. Kept here so
        the `DataSnapshot` shape stays the single source of truth (mirror
        any future field additions to keep marketing renders in sync).
        """
        as_of = dt.datetime.strptime(
            as_of_iso, "%Y-%m-%dT%H:%M:%SZ"
        ).replace(tzinfo=dt.timezone.utc)
        # Anchor the current subscription week to Monday 00:00 UTC of
        # `as_of`'s containing week so the marketing copy ("week of …")
        # lines up with the stats.db rows seeded by build-readme-fixtures.
        week_start = (as_of - dt.timedelta(days=as_of.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        week_end = week_start + dt.timedelta(days=7)
        used_pct = 53.0
        spent_usd = 28.62
        cw = TuiCurrentWeek(
            week_start_at=week_start,
            week_end_at=week_end,
            used_pct=used_pct,
            five_hour_pct=36.0,
            five_hour_resets_at=as_of.replace(minute=0, second=0, microsecond=0)
                + dt.timedelta(hours=3),
            spent_usd=spent_usd,
            # The same corrected divisor `_tui_build_current_week` now uses.
            dollars_per_percent=spent_usd / corrected_percent_point(used_pct),
            latest_snapshot_at=as_of,
            freshness_label="fresh",
            freshness_age=12,
            five_hour_block=None,
            # #1018 twin: the published freshness ages from the confirming
            # reading; the synthesized card's reading is its snapshot.
            latest_weekly_reading_at=as_of,
        )
        # ---- Forecast: WARN, ~98% projected, fits within modal width.
        # The TUI's verdict mapping (`_tui_verdict_of`) reads
        # `final_percent_high >= 100` as OVER, `>= 90` as WARN. We want
        # WARN here, so synthesize r_avg/r_recent that land both
        # projection bars in the 90s. Note: this is the TUI-only render
        # path; the dashboard re-derives forecast from the seeded
        # fixture DB via `snapshot_to_envelope` and lands at ~103%
        # there (which the dashboard's verdict map calls WARN already
        # via the `cap` enum, with no >=100 threshold split).
        elapsed_hours = (as_of - week_start).total_seconds() / 3600.0
        remaining_hours = max(0.0, (week_end - as_of).total_seconds() / 3600.0)
        remaining_days = remaining_hours / 24.0
        # Headline projection target: ~98% → r_avg = (98 - 53) / 82 ≈ 0.549.
        r_avg = (98.0 - used_pct) / remaining_hours if remaining_hours > 0 else 0.0
        # Recent 24h slightly lower: ~94% → r_recent = (94 - 53) / 82 ≈ 0.500.
        r_recent = (94.0 - used_pct) / remaining_hours if remaining_hours > 0 else 0.0
        p_24h_ago = max(0.0, used_pct - r_recent * 24.0)
        # #661 S2. The CEILING-CORRECTED reading is the operand every render
        # path projects from, so the demo derives its projections and budget
        # headroom from the same one. Deriving them from the displayed
        # `used_pct` while `_tui_panel_forecast` reads the corrected base made
        # the demo screenshot's panel and header disagree by a point.
        base = corrected_percent_point(used_pct)
        dpp = spent_usd / base
        final_low = base + r_recent * remaining_hours
        final_high = base + r_avg * remaining_hours
        # Two BudgetRows mirroring the TUI's hard-coded targets [100, 90].
        budgets = [
            BudgetRow(
                target_percent=100,
                pct_headroom=100.0 - base,
                dollars_per_day=((100.0 - base) * dpp / remaining_days)
                                 if remaining_days > 0 else None,
                percent_per_day=((100.0 - base) / remaining_days)
                                 if remaining_days > 0 else None,
            ),
            BudgetRow(
                target_percent=90,
                pct_headroom=90.0 - base,
                dollars_per_day=((90.0 - base) * dpp / remaining_days)
                                 if remaining_days > 0 else None,
                percent_per_day=((90.0 - base) / remaining_days)
                                 if remaining_days > 0 else None,
            ),
        ]
        forecast_inputs = ForecastInputs(
            now_utc=as_of,
            week_start_at=week_start,
            week_end_at=week_end,
            elapsed_hours=elapsed_hours,
            elapsed_fraction=elapsed_hours / 168.0,
            remaining_hours=remaining_hours,
            remaining_days=remaining_days,
            p_now=used_pct,
            five_hour_percent=36.0,
            spent_usd=spent_usd,
            snapshot_count=12,
            latest_snapshot_at=as_of,
            p_24h_ago=p_24h_ago,
            t_24h_actual_hours=24.0,
            dollars_per_percent=dpp,
            dollars_per_percent_source="this_week",
            confidence="high",
            low_confidence_reasons=[],
        )
        forecast = ForecastOutput(
            inputs=forecast_inputs,
            r_avg=r_avg,
            r_recent=r_recent,
            final_percent_low=final_low,
            final_percent_high=final_high,
            week_avg_projection_pct=base + r_avg * remaining_hours,
            projected_cap=final_high >= 100.0,
            already_capped=False,
            cap_at=None,
            budgets=budgets,
        )
        # ---- Trend: 8 weeks oldest-first, mirroring the
        # `_populate_weeks` series in bin/build-readme-fixtures.py.
        # Spark heights computed the same way `_tui_build_trend` does
        # (normalize $/1% to 1..8 across the window).
        weekly_series = [
            (38.0, 24.70),
            (41.0, 25.83),
            (44.0, 25.96),
            (47.0, 24.91),
            (50.0, 25.00),
            (53.0, 22.79),
            (56.0, 25.20),
            (used_pct, spent_usd),  # current week
        ]
        dpps = [round(c / p, 4) for p, c in weekly_series]
        lo, hi = min(dpps), max(dpps)
        span = (hi - lo) or 1e-9
        trend: list[TuiTrendRow] = []
        prev_dpp: float | None = None
        for i, ((pct, cost), wd) in enumerate(zip(weekly_series, dpps)):
            offset = 7 - i
            wstart_dt = week_start - dt.timedelta(days=7 * offset)
            spark = max(1, min(8, int(round((wd - lo) / span * 7)) + 1))
            delta = (wd - prev_dpp) if prev_dpp is not None else None
            trend.append(TuiTrendRow(
                week_label=wstart_dt.strftime("%b %d"),
                week_start_at=wstart_dt,
                used_pct=pct,
                dollars_per_percent=wd,
                delta_dpp=delta,
                spark_height=spark,
                is_current=(i == 7),
            ))
            prev_dpp = wd
        # ---- Sessions: 6 recent rows spanning 4 projects + 3 models,
        # ordered last-activity desc (matches the aggregator's natural
        # output, which the TUI's default sort preserves).
        sessions = [
            TuiSessionRow(
                started_at=as_of - dt.timedelta(hours=1, minutes=22),
                duration_minutes=46.0,
                model_primary="claude-sonnet-4-6",
                cost_usd=2.84,
                cache_hit_pct=87.5,
                project_label="web-app",
                session_id="sess-web-app-00",
            ),
            TuiSessionRow(
                started_at=as_of - dt.timedelta(hours=3, minutes=10),
                duration_minutes=72.0,
                model_primary="claude-opus-4-7",
                cost_usd=4.97,
                cache_hit_pct=72.0,
                project_label="api-gateway",
                session_id="sess-api-gateway-01",
            ),
            TuiSessionRow(
                started_at=as_of - dt.timedelta(hours=5, minutes=44),
                duration_minutes=33.0,
                model_primary="claude-haiku-4-5-20251001",
                cost_usd=0.62,
                cache_hit_pct=91.3,
                project_label="data-pipeline",
                session_id="sess-data-pipeline-02",
            ),
            TuiSessionRow(
                started_at=as_of - dt.timedelta(hours=8, minutes=5),
                duration_minutes=58.0,
                model_primary="claude-sonnet-4-6",
                cost_usd=3.41,
                cache_hit_pct=79.8,
                project_label="mobile-client",
                session_id="sess-mobile-client-00",
            ),
            TuiSessionRow(
                started_at=as_of - dt.timedelta(days=1, hours=2),
                duration_minutes=104.0,
                model_primary="claude-opus-4-7",
                cost_usd=6.18,
                cache_hit_pct=68.4,
                project_label="web-app",
                session_id="sess-web-app-01",
            ),
            TuiSessionRow(
                started_at=as_of - dt.timedelta(days=1, hours=6, minutes=30),
                duration_minutes=29.0,
                model_primary="claude-sonnet-4-6",
                cost_usd=1.55,
                cache_hit_pct=84.1,
                project_label="api-gateway",
                session_id="sess-api-gateway-02",
            ),
        ]
        return cls(
            current_week=cw,
            forecast=forecast,
            trend=trend,
            sessions=sessions,
            last_sync_at=None,
            last_sync_error=None,
            generated_at=as_of,
        )


@dataclass
class RuntimeState:
    """Main-thread-only UI state. Not shared with sync thread."""
    variant: str                  # 'conventional' | 'expressive'
    focus_index: int              # 0..3 for A; always 3 (sessions) for B
    session_scroll: int           # topmost visible session row index
    show_help: bool
    toast: tuple[str, float] | None   # (message, monotonic_expiry)
    color_enabled: bool
    tz: str                        # 'utc' | 'local' | IANA name (legacy token; F4 moved _tui_format_started to consume display_tz directly. Field retained for back-compat call sites.)
    # Resolved display timezone (per spec §2: --tz flag > config.display.tz > host).
    # ZoneInfo means "render in this zone"; None means "host-local via bare
    # astimezone()". Threaded through renderers that call format_display_dt.
    display_tz: "ZoneInfo | None" = None
    # ---- v2 additions (spec §3.5, §4.4) ----
    sort_key: str = "last-activity"      # 'last-activity'|'cost'|'duration'|'model'|'project'
    filter_term: str | None = None        # None = no active filter
    search_term: str | None = None        # None = no search; "" = active but empty buffer
    search_matches: list[int] = field(default_factory=list)  # indices into post-filter+sort list
    search_index: int = 0                 # current match in search_matches[]
    input_mode: str | None = None         # 'filter' | 'search' | None
    input_buffer: str = ""                # live typing during input mode
    modal_kind: str | None = None         # 'current_week'|'forecast'|'trend'|'session'|None
    modal_scroll: int = 0                 # topmost visible modal content line
    # One-shot "snap to bottom on first render" flag for modals that default to
    # the newest rows (trend, current_week). Set by modal openers; cleared by
    # the first builder call that performs the snap. Avoids reusing
    # modal_scroll==0 as a sentinel — otherwise scrolling to the top would
    # bounce the view back to the bottom on the next redraw.
    modal_snap_pending: bool = False
    # ---- v2.4.4 fixture-injection hook (dev-only) ----
    session_detail_override: Any = None   # TuiSessionDetail | None — injected by fixtures only
    # Memoized session detail to avoid rebuilding (365-day rescan + re-aggregate)
    # on every modal redraw tick. Key: (session_id, snap.generated_at).
    session_detail_cache: Any = None      # tuple[str, dt.datetime, TuiSessionDetail | None] | None

    @classmethod
    def initial(cls, args) -> "RuntimeState":
        no_color_env = "NO_COLOR" in os.environ
        return cls(
            variant=args.variant,
            focus_index=3,        # sessions focused by default (design choice)
            session_scroll=0,
            show_help=False,
            toast=None,
            color_enabled=not (args.no_color or no_color_env),
            tz=args.tz,
            display_tz=getattr(args, "_resolved_tz", None),
        )


def _tui_oauth_usage_cfg(raw_config) -> dict:
    """The resolved oauth_usage block of ``raw_config`` (the freshness-label
    thresholds), or the defaults when it does not validate. The one
    resolution every current-week freshness derivation uses — the card, the
    source copies and the quota clock, on full and idle ticks alike (#1018
    twin review F4) — so custom thresholds never flip a label between a full
    build and the next idle tick."""
    try:
        return _get_oauth_usage_config(raw_config)
    except Exception:
        return _OAUTH_USAGE_DEFAULTS


def _tui_card_freshness(captured, now_utc: dt.datetime,
                        oauth_usage_cfg: "dict | None" = None):
    """``(freshness_label, freshness_age)`` of the card's displayed sample,
    against the configured oauth_usage thresholds (``oauth_usage_cfg`` when
    the caller already resolved them, else read from the config file);
    ``(None, None)`` when the capture is not a datetime. Mirrors the dashboard
    envelope's cw_freshness derivation in `snapshot_to_envelope`. Refs spec
    §3.4."""
    if not isinstance(captured, dt.datetime):
        return None, None
    if captured.tzinfo is None:
        captured = captured.replace(tzinfo=dt.timezone.utc)
    age_s = max(0.0, (now_utc - captured).total_seconds())
    _fresh_cfg = oauth_usage_cfg
    if _fresh_cfg is None:
        try:
            _fresh_cfg = _get_oauth_usage_config(load_config())
        except Exception:
            _fresh_cfg = _OAUTH_USAGE_DEFAULTS
    return _freshness_label(age_s, _fresh_cfg), int(age_s)


@dataclass(frozen=True)
class _TuiWeeklyReadingRequest:
    """The inputs of a card's confirming-reading scope (#1018 twin review
    F1), the keyword arguments of `_tui_weekly_reading_scope` but ``now_utc``.
    Kept on a card whose scope lookup failed, so the idle refresh can retry
    the lookup on a later tick; server-private, never serialized."""

    journal_id: object
    account_key: object
    weekly_percent: float
    segment_start: dt.datetime
    week_start_date: object
    nominal_start: dt.datetime
    week_end_at: dt.datetime

    def scope_fields(self) -> dict:
        return {f.name: getattr(self, f.name)
                for f in dataclasses.fields(self)}


def _tui_weekly_floor_at_or_before(
    conn: sqlite3.Connection,
    *,
    week_start_date: str,
    week_start_at: dt.datetime,
    week_end_at: dt.datetime,
    account_key: str,
    now_utc: dt.datetime,
) -> "dt.datetime | None":
    """The newest weekly floor the fold applies to ``account_key``'s week
    that takes effect at or before ``now_utc`` (#1018 twin spec 5.3, review
    F3), or None.

    The two legs and their predicates are `_cctally_core._reset_aware_floor`'s
    (a reset event effective in ``[week_start_at, week_end_at)``, a credit
    floor of ``week_start_date``, both of this account). That helper returns
    only the newest floor, so an as-of or replay build placed between two
    floors of one week would see a floor later than now and none at all;
    this reads the week's floors (a handful) and compares parsed instants in
    Python, which also keeps the sub-second order exact. It is a separate
    query rather than an option of the shared helper, which the strict
    detector path pins (`_lib_detector_access_registry`)."""
    rows = conn.execute(
        """
        SELECT effective_reset_at_utc FROM week_reset_events
         WHERE unixepoch(effective_reset_at_utc) >= unixepoch(?)
           AND unixepoch(effective_reset_at_utc) <  unixepoch(?)
           AND account_key = ?
        UNION ALL
        SELECT effective_at_utc FROM weekly_credit_floors
         WHERE week_start_date = ? AND account_key = ?
        """,
        (_iso_z(week_start_at), _iso_z(week_end_at), account_key,
         week_start_date, account_key),
    ).fetchall()
    best = None
    for (text,) in rows:
        if not text:
            continue
        try:
            floor_at = parse_iso_datetime(str(text), "weekly floor")
        except ValueError:
            continue
        if floor_at <= now_utc and (best is None or floor_at > best):
            best = floor_at
    return best


def _tui_weekly_reading_scope(
    conn: sqlite3.Connection,
    *,
    journal_id: object,
    account_key: object,
    weekly_percent: float,
    segment_start: dt.datetime,
    week_start_date: object,
    nominal_start: dt.datetime,
    week_end_at: dt.datetime,
    now_utc: dt.datetime,
):
    """The confirming-reading scope of the displayed weekly sample (#1018 twin
    spec 5.3), or None when its originating observation does not resolve.

    The window identity is the originating observation's own normalized
    provider reset (``journal_id`` ``sa:<observation-id>`` -> the index row
    by primary key), never the stored ``week_end_at``, which can be a
    first-established boundary. A synthetic credit snapshot, a direct or
    bootstrap row, or an observation without a window yields None.

    The lower bound is the card's segment start raised to the newest weekly
    floor the fold applies at or before now (`_tui_weekly_floor_at_or_before`:
    reset events and credit floors of this account and week), so a
    pre-credit reading of the same value never confirms a post-credit one.
    The upper bound is the earlier of the provider reset and the card's
    window end."""
    import _cctally_oauth_samples
    import _lib_oauth_samples
    if (not isinstance(journal_id, str) or not journal_id.startswith("sa:")
            or not isinstance(account_key, str) or not account_key):
        return None
    row = conn.execute(
        "SELECT weekly_resets_at_utc FROM claude_weekly_observation_index"
        " WHERE observation_id = ?", (journal_id[3:],)).fetchone()
    if row is None or not isinstance(row[0], str):
        return None
    try:
        reset = parse_iso_datetime(row[0], "weekly_resets_at_utc")
    except ValueError:
        return None
    lower = segment_start
    if isinstance(week_start_date, str) and week_start_date:
        floor_at = _tui_weekly_floor_at_or_before(
            conn, week_start_date=week_start_date,
            week_start_at=nominal_start, week_end_at=week_end_at,
            account_key=account_key, now_utc=now_utc)
        if floor_at is not None and lower < floor_at:
            lower = floor_at
    return _cctally_oauth_samples.WeeklyReadingScope(
        account_key=account_key,
        weekly_resets_at_utc=row[0],
        weekly_percent=float(weekly_percent),
        lower_bound_utc=_lib_oauth_samples.canonical_instant(lower),
        upper_bound_utc=_lib_oauth_samples.canonical_instant(
            min(reset, week_end_at)),
    )


def _tui_card_reading(conn, *, now_utc: dt.datetime,
                      reading_errors: "list | None" = None, **scope_fields):
    """``(weekly_reading_scope, latest_weekly_reading_at,
    weekly_reading_retry)`` for a card being BUILT.

    A ``sqlite3.Error`` never costs the card (#1018 twin review F1): it is
    built without freshness, the error is appended to ``reading_errors`` for
    the caller to record through its own failure handling (which classifies
    stats corruption and requests the heal, exactly as for the card's other
    reads), and the card keeps what the idle refresh needs to retry — the
    resolved scope when only the selector failed, or the scope's inputs
    (`_TuiWeeklyReadingRequest`) when the scope lookup itself failed. A
    caller passing no list (a direct builder call with no failure surface)
    gets the same card and retry state, unrecorded."""
    try:
        scope = _tui_weekly_reading_scope(
            conn, now_utc=now_utc, **scope_fields)
    except sqlite3.Error as exc:
        if reading_errors is not None:
            reading_errors.append(without_tracebacks(exc))
        return None, None, _TuiWeeklyReadingRequest(**scope_fields)
    try:
        return scope, _tui_weekly_reading_at(conn, scope, now_utc), None
    except sqlite3.Error as exc:
        if reading_errors is not None:
            reading_errors.append(without_tracebacks(exc))
        return scope, None, None


def _tui_weekly_reading_at(conn, scope, now_utc: dt.datetime):
    """`latest_weekly_reading_at` for ``scope`` (None skips the query)."""
    if scope is None:
        return None
    import _cctally_oauth_samples
    return _cctally_oauth_samples.latest_weekly_reading_at(
        conn, scope, now_utc)


def refresh_current_week_reading(cw, conn, now_utc: dt.datetime, *,
                                 oauth_usage_cfg: "dict | None" = None):
    """``cw`` with its confirming-reading freshness re-derived at ``now_utc``
    (#1018 twin spec 5.5), for the idle and reuse ticks that do not rebuild
    the card.

    Re-runs the selector on the card's own ``weekly_reading_scope`` (a card
    with no scope skips the query and keeps its instant), then recomputes the
    whole freshness tuple, because the label and age advance with the clock
    even when no reading arrives. The instant may move forward, backwards or
    to None (a later reviewed hold). A card whose build-time scope lookup
    failed carries ``weekly_reading_retry`` instead: the lookup is retried
    here first, and once it resolves (to a scope or to None) the retry state
    is dropped (review F1). ``oauth_usage_cfg`` is the caller's resolved
    threshold block (review F4/F9), else the config file is read. Returns
    ``cw`` itself only when nothing changed, else a replaced copy: a
    published card is never mutated. A ``sqlite3.Error`` propagates; the
    caller keeps its prior card, retry state included."""
    if cw is None:
        return None
    scope = getattr(cw, "weekly_reading_scope", None)
    retry = getattr(cw, "weekly_reading_retry", None)
    if scope is None and retry is not None:
        scope = _tui_weekly_reading_scope(
            conn, now_utc=now_utc, **retry.scope_fields())
        retry = None
    if scope is None:
        reading_at = getattr(cw, "latest_weekly_reading_at", None)
    else:
        reading_at = _tui_weekly_reading_at(conn, scope, now_utc)
    label, age = _tui_card_freshness(reading_at, now_utc, oauth_usage_cfg)
    if (reading_at == getattr(cw, "latest_weekly_reading_at", None)
            and label == cw.freshness_label and age == cw.freshness_age
            and retry is getattr(cw, "weekly_reading_retry", None)):
        return cw
    return dataclasses.replace(
        cw, latest_weekly_reading_at=reading_at, freshness_label=label,
        freshness_age=age, weekly_reading_scope=scope,
        weekly_reading_retry=retry)


def _tui_five_hour_resets_at(five_hour, now_utc: dt.datetime):
    """The five-hour reading's reset instant, or None when absent,
    unparseable or already elapsed (a stale reset would render as
    "resets 0h 00m")."""
    if five_hour is None or five_hour.resets_at is None:
        return None
    try:
        resets_at = parse_iso_datetime(
            five_hour.resets_at, "five_hour_resets_at")
    except ValueError:
        return None
    return None if resets_at <= now_utc else resets_at


def _tui_five_hour_expires_at(five_hour) -> "dt.datetime | None":
    """`TuiCurrentWeek.five_hour_expires_at` of a five-hour reading."""
    if five_hour is None:
        return None
    if five_hour.resets_at is not None:
        try:
            return parse_iso_datetime(
                five_hour.resets_at, "five_hour_resets_at")
        except ValueError:
            pass
    try:
        captured = parse_iso_datetime(
            five_hour.captured_at_utc, "five_hour_captured_at")
    except ValueError:
        return None
    return captured + dt.timedelta(hours=5)


def _tui_week_holds(cw, now_utc: dt.datetime) -> bool:
    """Whether ``cw``'s cycle is running at ``now_utc``: the test a focused
    account's card must pass (#960), which the unfocused card does not."""
    return cw.week_start_at <= now_utc < cw.week_end_at


def _claude_current_cycle_scope(*args, **kwargs):
    return sys.modules["cctally"]._claude_current_cycle_scope(*args, **kwargs)


def _claude_select_current_owner(*args, **kwargs):
    return sys.modules["cctally"]._claude_select_current_owner(*args, **kwargs)


def _claude_cycle_scope_samples(*args, **kwargs):
    return sys.modules["cctally"]._claude_cycle_scope_samples(*args, **kwargs)


def _tui_build_decorated_current_week(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    *,
    skip_sync: bool = False,
    reading_errors: "list | None" = None,
) -> TuiCurrentWeek | None:
    """The Current Week card on a decorated store: ONE account (#836,
    spec 5.2).

    The owner is the account of the newest non-held weekly sample at the
    as-of instant (`_claude_select_current_owner`), so a newer held row of
    another account cannot choose the window (D-C). Its cycle identity
    (`_claude_current_cycle_scope`) supplies the window, the active reset
    and the effective start, so another account's credit cannot re-anchor it
    (D-A). Samples, the five-hour reading, the block and the spend are all the
    owner's (U3, D-B, `_tui_build_account_current_week`).
    """
    import _lib_snapshot_cache
    # The selection shares the card's evidence snapshot (#1018 twin spec 5.3).
    with _lib_snapshot_cache.one_read_snapshot(conn):
        owner = _claude_select_current_owner(conn, now_utc)
        if owner is None:
            return None
        evidence = _tui_account_week_evidence(
            conn, now_utc, owner, reading_errors=reading_errors)
    return _tui_account_week_card(
        conn, now_utc, owner, evidence, skip_sync=skip_sync)


def _tui_build_account_current_week(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    account_key: str,
    *,
    skip_sync: bool = False,
    reading_errors: "list | None" = None,
    current_only: bool = False,
) -> "TuiCurrentWeek | None":
    """``account_key``'s Current Week card on a decorated store (#836, #960).

    ``$/1%`` divides the account's spend by the account's percentage. When its
    cycle has no eligible non-held sample (its own reset postdates the chosen
    one) the card is None; a decorated build never falls back to the merged
    population. `_apply_midweek_reset_override` is not called here.
    ``current_only`` answers None for a cycle that is not running, before
    pricing it.
    """
    evidence = _tui_account_week_evidence(
        conn, now_utc, account_key, reading_errors=reading_errors)
    if current_only and evidence is not None and not (
            evidence["week_start_at"] <= now_utc < evidence["week_end_at"]):
        return None
    return _tui_account_week_card(
        conn, now_utc, account_key, evidence, skip_sync=skip_sync)


def _tui_account_week_evidence(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    owner: str,
    *,
    reading_errors: "list | None",
) -> "dict | None":
    """The stats half of ``owner``'s card, as `TuiCurrentWeek` fields plus the
    five-hour reading, or None without an eligible weekly sample."""
    import _lib_snapshot_cache
    # #1018 twin spec 5.3: the card's evidence reads, the confirming-reading
    # lookup included, share ONE stats snapshot, released before the cost
    # aggregation.
    with _lib_snapshot_cache.one_read_snapshot(conn):
        scope = _claude_current_cycle_scope(conn, now_utc, account_key=owner)
        if scope is None:
            return None
        fetched = _claude_cycle_scope_samples(
            conn, scope, now_utc, include_journal_id=True)
        if fetched is None:
            return None
        week_start_at, week_end_at, observations, week_scope = fetched
        week_start_before_override = week_start_at
        if scope.effective_start_at is not None:
            # The scope's effective start may also PRECEDE the nominal start (a
            # same-date early re-anchor, #836 review F7): the card's cycle
            # starts there either way, as its current index entry does.
            effective = parse_iso_datetime(
                scope.effective_start_at, "cycle_scope.effective_start_at")
            if effective != week_start_at:
                week_start_at = effective
                observations = [s for s in observations if s[0] >= effective]
        weekly_samples = [s for s in observations if not s[3]]
        if not weekly_samples:
            return None
        latest = weekly_samples[-1]
        used_pct = float(latest[1])
        five_hour = _current_week_five_hour_reading(
            conn, now_utc, week_scope, account_key=owner,
            week_start_at=week_start_at,
            week_start_before_override=week_start_before_override)
        reading_scope, reading_at, reading_retry = _tui_card_reading(
            conn, reading_errors=reading_errors, journal_id=latest[5], account_key=owner,
            weekly_percent=latest[1], segment_start=week_start_at,
            week_start_date=scope.week_start_date,
            nominal_start=week_start_before_override,
            week_end_at=week_end_at, now_utc=now_utc)
    return {
        "week_start_at": week_start_at,
        "week_end_at": week_end_at,
        "used_pct": used_pct,
        "five_hour": five_hour,
        "latest_snapshot_at": latest[0],
        "cycle_scope": scope,
        "forecast_sample_summary": _cctally()._cctally_forecast._forecast_sample_summary(
            weekly_samples, now_utc, focused=True),
        "latest_weekly_reading_at": reading_at,
        "weekly_reading_scope": reading_scope,
        "weekly_reading_retry": reading_retry,
    }


def _tui_account_week_card(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    owner: str,
    evidence: "dict | None",
    *,
    skip_sync: bool,
) -> "TuiCurrentWeek | None":
    """``owner``'s card over ``evidence``, priced to ``now_utc``."""
    if evidence is None:
        return None
    five_hour = evidence.pop("five_hour")
    used_pct = evidence["used_pct"]
    spent, total_tokens = _sum_cost_and_tokens_for_range(
        evidence["week_start_at"], now_utc, mode="auto", skip_sync=skip_sync,
        account_key=owner,
    )
    # The same corrected divisor as the merged card (#661 S2 section 3.4).
    used_pct_corrected = corrected_percent_point(used_pct)
    dpp_divisor = used_pct if used_pct_corrected is None else used_pct_corrected
    dpp = (spent / dpp_divisor) if used_pct > 0 else None
    freshness_label, freshness_age = _tui_card_freshness(
        evidence["latest_weekly_reading_at"], now_utc)
    import _cctally_account
    return TuiCurrentWeek(
        **evidence,
        five_hour_pct=None if five_hour is None else five_hour.percent,
        five_hour_resets_at=_tui_five_hour_resets_at(five_hour, now_utc),
        five_hour_expires_at=_tui_five_hour_expires_at(five_hour),
        spent_usd=float(spent),
        dollars_per_percent=dpp,
        freshness_label=freshness_label,
        freshness_age=freshness_age,
        five_hour_block=_select_current_block_for_envelope(
            conn, current_used_pct=used_pct, now_utc=now_utc,
            account_key=owner,
        ),
        total_tokens=total_tokens,
        account_key=owner,
        account_decorated=True,
        account_label=_cctally_account.display_account_label(conn, owner),
    )


def _decorated_claude(conn: sqlite3.Connection) -> bool:
    """The R8 decoration gate for Claude (`provider_is_decorated`)."""
    import _cctally_account
    return _cctally_account.provider_is_decorated(conn, "claude")


def _tui_build_current_week(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    *,
    skip_sync: bool = False,
    reading_errors: "list | None" = None,
) -> TuiCurrentWeek | None:
    """Build the TuiCurrentWeek from the latest snapshot + live cost.

    Returns None when no current-week usage snapshot exists.

    ``reading_errors`` (#1018 twin review F1) collects a ``sqlite3.Error``
    met by the confirming-reading lookup, which never costs the card: the
    caller records each one through its failure handling (`_tui_card_reading`).

    #836: a decorated store (more than one real Claude account, R8) takes
    `_tui_build_decorated_current_week`, the one-account card. Below the
    threshold the merged card below is unchanged.
    """
    import _cctally_account
    if _cctally_account.provider_is_decorated(conn, "claude"):
        return _tui_build_decorated_current_week(
            conn, now_utc, skip_sync=skip_sync, reading_errors=reading_errors)
    import _lib_snapshot_cache
    # #1018 twin spec 5.3: the card's evidence reads, the confirming-reading
    # lookup included, share ONE stats snapshot, released before the cost
    # aggregation below.
    with _lib_snapshot_cache.one_read_snapshot(conn):
        # #769 S11 (#824): ONE read, held-inclusive, split per axis below.
        # Retain the owner of the exact non-held weekly sample this card displays,
        # including when one real account coexists with unattributed history. R8
        # controls decoration, not the physical population used for computation.
        # Cost and forecast retain their existing merged semantics.
        fetched = _fetch_current_week_snapshots(
            conn, now_utc, include_held=True, include_account=True,
            include_scope=True, include_journal_id=True)
        if fetched is None:
            return None
        week_start_at, week_end_at, observations, week_scope = fetched
        if not observations:
            return None
        week_start_before_override = week_start_at
        # Mirror the reset override applied by `_load_forecast_inputs` so the
        # Current Week card's spent_usd and $/1% reflect the post-reset window.
        week_start_at, observations = _apply_midweek_reset_override(
            conn, week_start_at, week_end_at, observations, now_utc=now_utc
        )
        if not observations:
            return None
        # Held-inclusive sample shape: (captured_at_utc, weekly_percent,
        # five_hour_percent, weekly_observation_held, account_key, journal_id).
        # The account key identifies the displayed weekly sample's owner, and
        # its journal id the originating observation (#1018 twin).
        # The helper does not surface five_hour_resets_at; the five-hour reading
        # selected below supplies it, with its percentage.
        #
        # #769 S11 (#824). This card publishes BOTH axes, and the dashboard
        # envelope reads `used_pct` and `latest_snapshot_at` straight off it for
        # `current_week.freshness` and `snapshot_age_seconds`. A held row carries
        # an older row's weekly value under this tick's capture instant, so
        # letting one reach `latest` would present stale weekly evidence as freshly
        # captured — review finding 5. The five-hour percentage takes the newest
        # observation of either kind, because a held row is written exactly when
        # its five-hour reading grew.
        weekly_samples = [s for s in observations if not s[3]]
        if not weekly_samples:
            return None
        latest = weekly_samples[-1]
        used_pct = float(latest[1])
        weekly_account = latest[4]
        # Five-hour readings may be newer held observations, but must remain on
        # the account that supplied the displayed weekly reading. The reading is
        # the newest five-hour READING under this card's own week and as-of scope
        # (#825/#832 spec 4.7 revision 7, the one shared selection): the newest
        # sample can be a retired replica or a weekly-only reading, which carries
        # no five-hour value and used to render as 0 %.
        five_hour = _current_week_five_hour_reading(
            conn, now_utc, week_scope, account_key=weekly_account,
            week_start_at=week_start_at,
            week_start_before_override=week_start_before_override)
        reading_scope, reading_at, reading_retry = _tui_card_reading(
            conn, reading_errors=reading_errors, journal_id=latest[5], account_key=weekly_account,
            weekly_percent=latest[1], segment_start=week_start_at,
            week_start_date=week_scope[0],
            nominal_start=week_start_before_override,
            week_end_at=week_end_at, now_utc=now_utc)
    five_hr_pct = None if five_hour is None else five_hour.percent
    # #556 S1 §3.3: one walk yields both halves. The range is whatever
    # `spent_usd` already used — taken AFTER `_apply_midweek_reset_override`
    # above, so a mid-week reset shortens the accumulation and the published
    # period together.
    spent, total_tokens = _sum_cost_and_tokens_for_range(
        week_start_at, now_utc, mode="auto", skip_sync=skip_sync
    )
    # #661 S2 spec section 3.4. This card computes its own `spent / used_pct`
    # independently of the forecast kernel, so a correction confined to that
    # kernel would leave this surface stating an uncorrected figure. The GATE
    # stays on the displayed reading (a displayed 0 corrects to 0.25, and
    # dividing by that would publish a rate on a week with no observed
    # usage); only the DIVISOR is corrected. A right-censored reading has no
    # corrected point, so the displayed reading is retained as the divisor
    # there — the same operand this card has always used.
    used_pct_corrected = corrected_percent_point(used_pct)
    dpp_divisor = used_pct if used_pct_corrected is None else used_pct_corrected
    dpp = (spent / dpp_divisor) if used_pct > 0 else None
    # The reset instant comes from the SAME reading as the percentage beside
    # it (#825/#832 spec 4.7 revision 7: the shared selection returns the
    # percent and the reset together from one row), so the countdown never
    # describes another row. That reading is held-inclusive (#769 S11, #824),
    # because a held row's five-hour fields are the writing tick's own.
    # Suppress stale resets that have already elapsed so renderers don't
    # show "resets 0h 00m" or a negative duration at the boundary.
    five_hr_resets_at = _tui_five_hour_resets_at(five_hour, now_utc)
    # Freshness — label/age from the newest genuine reading confirming the
    # displayed value (#1018 twin spec 5.3), not the stored row: equal
    # readings are deduplicated out of `weekly_usage_snapshots`, so a healthy
    # flat stream leaves that row arbitrarily old.
    freshness_label, freshness_age = _tui_card_freshness(reading_at, now_utc)
    return TuiCurrentWeek(
        week_start_at=week_start_at,
        week_end_at=week_end_at,
        used_pct=used_pct,
        five_hour_pct=five_hr_pct,
        five_hour_resets_at=five_hr_resets_at,
        spent_usd=float(spent),
        dollars_per_percent=dpp,
        latest_snapshot_at=latest[0],
        freshness_label=freshness_label,
        freshness_age=freshness_age,
        five_hour_block=_select_current_block_for_envelope(
            conn, current_used_pct=used_pct, now_utc=now_utc,
            account_key=weekly_account,
        ),
        total_tokens=total_tokens,
        latest_weekly_reading_at=reading_at,
        weekly_reading_scope=reading_scope,
        weekly_reading_retry=reading_retry,
    )


def _tui_build_forecast(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    *,
    skip_sync: bool = False,
    use_weekref_cost_cache: bool = False,
):
    """Build the TUI/dashboard sync-thread forecast.

    Issue #57: routes through ``build_forecast_view`` (the kernel-pattern
    wrapper) and unwraps to a ``ForecastOutput`` for backward-compat with
    every existing ``snap.forecast`` consumer (TUI panels, envelope
    adapter, share builder). Use ``_tui_build_forecast_view`` when the
    full view is needed (e.g. ``snap.forecast_view`` population).
    """
    view = _tui_build_forecast_view(
        conn, now_utc, skip_sync=skip_sync,
        use_weekref_cost_cache=use_weekref_cost_cache,
    )
    return view.output if view is not None else None


def _tui_build_forecast_view(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    *,
    skip_sync: bool = False,
    use_weekref_cost_cache: bool = False,
):
    """Build the ``ForecastView`` (issue #57). Returns ``None`` only on
    error in callers — the empty-state View is constructed by the
    builder itself with ``output=None`` + ``verdict="LOW CONF"``.

    ``use_weekref_cost_cache`` (#269 §4) threads into the trailing-4-week
    fallback so the dashboard sync thread serves closed prior weeks from the
    shared per-weekref cost cache; default off keeps CLI byte-identical.
    """
    c = _cctally()
    return c.build_forecast_view(
        conn, now_utc=now_utc, targets=(100, 90), skip_sync=skip_sync,
        use_weekref_cost_cache=use_weekref_cost_cache,
    )


def _tui_build_trend(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    *,
    skip_sync: bool = False,
    count: int = 8,
    display_tz: "ZoneInfo | None" = None,
) -> list[TuiTrendRow]:
    """Build the last `count` trend rows, chronological (oldest first).

    Bundle 1 / Task 10: wraps the unified ``build_trend_view`` kernel
    (spec §5.4) — the loop body that used to live here moved into
    ``bin/_lib_view_models.build_trend_view``. The TUI snapshot module
    consumes the first 7 ``TuiTrendRow`` fields and ignores the 10
    extended fields (which exist for cmd_report's JSON contract).

    ``skip_sync`` threads into ``build_trend_view`` so the reset-event
    live-cost path reads the cache without a JSONL ingest. The share
    period-override handler (``_share_apply_period_override``) passes
    ``skip_sync=True`` on an HTTP thread that must not glob (#268).
    """
    c = _cctally()
    view = c.build_trend_view(conn, now_utc=now_utc, n=max(1, count),
                               display_tz=display_tz, skip_sync=skip_sync)
    return list(view.rows)


def _tui_build_weekly_history(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    *,
    skip_sync: bool = False,
    count: int = 12,
    display_tz: "ZoneInfo | None" = None,
    use_weekref_cost_cache: bool = False,
) -> list[TuiTrendRow]:
    """Return the last `count` weeks for the Trend modal (spec §4.6.3).

    Same data shape as `_tui_build_trend` (the panel) — just more rows.
    The panel renders 8; the modal renders up to 12. Wrapping rather
    than parameterising the call site keeps the snapshot fields
    semantically distinct (panel data vs. modal data) and avoids
    accidental cross-contamination.

    Issue #59: list-returning shim kept for back-compat with the
    public re-export at ``bin/cctally:13871``. New callers (the sync
    thread populating ``snap.weekly_history`` + the modal-median
    scalar) should prefer ``_tui_build_weekly_history_view`` so they
    pick up the pre-computed ``median_dpp_non_current_4w`` scalar
    without re-deriving.
    """
    return list(
        _tui_build_weekly_history_view(
            conn, now_utc, skip_sync=skip_sync, count=count,
            display_tz=display_tz,
            use_weekref_cost_cache=use_weekref_cost_cache,
        ).rows
    )


def _tui_build_weekly_history_view(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    *,
    skip_sync: bool = False,
    count: int = 12,
    display_tz: "ZoneInfo | None" = None,
    use_weekref_cost_cache: bool = False,
):
    """Build the full ``TrendView`` for the dashboard Trend modal
    (issue #59).

    Wraps ``build_trend_view`` with the 12-row default the modal
    consumes. The returned ``TrendView`` carries the
    ``median_dpp_non_current_4w`` pre-computed scalar so the sync
    thread can populate ``DataSnapshot.trend_history_median_dpp``
    without re-running the median derivation client-side. The 8-row
    panel call (``_tui_build_trend``) goes through the same
    ``build_trend_view`` kernel; both builds carry their own median
    field but only the 12-row build's value reaches the envelope
    (``trend.history_median_dpp``).
    """
    c = _cctally()
    return c.build_trend_view(
        conn, now_utc=now_utc, n=max(1, count), display_tz=display_tz,
        skip_sync=skip_sync, use_weekref_cost_cache=use_weekref_cost_cache,
    )


# #268 Group B session-cache master switch. Normally True: the sync-thread
# rebuild serves the sessions pane from the module-level ``SessionCache``,
# re-aggregating only the sessions touched since the last tick. Flip to False
# to force the from-scratch 365-day fetch (the pre-#268 behavior) — the parity
# tests toggle it to prove the cached and from-scratch rebuilds are
# byte-identical, and the builder falls back to it automatically if the cache
# DB can't be opened.
_SESSION_CACHE_ENABLED = True


def _tui_build_sessions(
    now_utc: dt.datetime,
    *,
    limit: int = 100,
    skip_sync: bool = False,
    use_session_cache: bool = False,
    with_titles: bool = False,
) -> list[TuiSessionRow]:
    """Load the last `limit` Claude sessions (merged across resumes).

    Started-time descending (matches `_aggregate_claude_sessions` —
    sorted by `last_activity` DESC). Uses the same aggregator as the
    `session` subcommand, so row identity and project labels match
    `cctally session --json` exactly.

    When `skip_sync=True`, honors the parent's `--no-sync` intent: no
    ingest pass, just read whatever is already cached.

    Bundle 2 / Task 15: wraps the unified ``build_sessions_view``
    kernel — the prior 40-line inline-derivation body now lives at
    ``bin/_lib_view_models.build_sessions_view``. The TUI keeps
    ownership of the bounded 365-day scan window (rationale below) and
    consumes ``view.rows`` (the typed ``TuiSessionRow`` tuple). The
    view's parallel ``view.aggregated`` is reserved for the CLI / share
    surfaces; the TUI doesn't need ``ClaudeSessionUsage`` fields.

    ``use_session_cache`` (#268 Group B): when True AND
    ``_SESSION_CACHE_ENABLED``, serve the sessions from the module-level
    ``SessionCache`` — re-aggregate ONLY the sessions changed since the last
    tick, then sort+truncate the FULL cached set (so a session below the top
    100 can still promote once it gets new activity, Codex F5). Set True ONLY
    by the sync-thread rebuild (``_tui_build_snapshot``), which runs on a
    process-consistent ``now``. Every OTHER caller keeps the default
    ``False`` → the from-scratch 365-day fetch, so a non-sync-thread caller
    with a shifted ``now`` can NEVER pollute the shared cache (the Bundle 2
    Group A lesson). The visible rows are byte-identical either way.

    ``with_titles``: attach each row's transcript-derived title from the
    independent conversation store. DASHBOARD-only — ``TuiSessionRow.title`` is
    read by the dashboard envelope alone (the terminal TUI never renders it), so
    the default keeps the core/TUI build free of any transcript-store access
    (#320). The read itself is bounded and fail-soft; see
    ``read_session_titles_bounded``.
    """
    # Bounded scan window — the sessions pane promises "last `limit`". A
    # 365-day scan covers virtually all users (even one-session-every-few-days
    # sparseness still nets the cap). Bounded rather than all-history so
    # sync-tick cost stays predictable on heavy DBs: the aggregator runs
    # on every entry in the window before slicing.
    range_start = now_utc - dt.timedelta(days=365)
    c = _cctally()
    aggregated_override = None
    # #862 T9: a build with a matching cut reads the session projection
    # (`claude_session_proj`), seeking the newest sessions instead of
    # aggregating the 365-day window; the rows feed the same view kernel.
    projected = _cctally_read_model_query.read_through(
        "claude", lambda cut: _cctally_read_model_query.claude_sessions(
            cut, now=now_utc, horizon_days=365, limit=limit))
    dashboard_module = sys.modules.get("_cctally_dashboard")
    if projected is not _cctally_read_model_query.MISS:
        aggregated_override = list(projected)
        # #862 T9: the SessionCache's watermark stops at its last cold tick
        # while the projections serve, and its warm catch-up cannot see a
        # non-maximum delete committed meanwhile; drop it once so a later
        # fallback with no matching cut cold-starts instead.
        if dashboard_module is not None:
            dashboard_module._rm_drop_cold_cache(
                "sessions", _cctally()._load_sibling(
                    "_lib_snapshot_cache").reset_session_cache_state)
    elif use_session_cache and _SESSION_CACHE_ENABLED:
        if dashboard_module is not None:
            dashboard_module._RM_COLD_CACHES_DROPPED.discard("sessions")
        try:
            aggregated_override = _tui_sessions_cached(
                now_utc, range_start, limit, skip_sync,
            )
        except (sqlite3.DatabaseError, OSError):
            # Cache DB unavailable / read failure — fall back to the
            # from-scratch fetch so the pane still renders.
            aggregated_override = None
    if aggregated_override is None:
        # #1157 §3.1: fold the 365-day window inside the read's query session
        # (no materialized entry list); the panel limit applies after
        # aggregation, in the view, exactly as before.
        aggregated_override = get_claude_session_entries(
            range_start, now_utc, skip_sync=skip_sync,
            consume=_aggregate_claude_sessions)
    view = c.build_sessions_view(
        (), now_utc=now_utc, limit=limit, display_tz=None,
        aggregated_override=aggregated_override,
    )
    rows = list(view.rows)
    if not with_titles:
        # #320: transcript-derived titles are optional decoration, and the TUI
        # has no consumer for them (the field is dashboard-only), so the core
        # build never touches the independent transcript store at all.
        return rows
    # Dashboard build (see ``with_titles`` in the docstring): re-attach the
    # Session-column titles the #320 store split dropped. ``read_session_titles_bounded``
    # never uses ``open_conversations_db`` and never waits out a lock — a store
    # that is missing, locked, or mid-rebuild yields no titles and the panel
    # renders its em-dash fallback, which self-heals on a later tick. Titles are
    # stashed unconditionally on this server-internal row; the privacy gate is
    # applied later, at envelope serialization
    # (``snapshot_to_envelope(transcripts_visible=...)``).
    session_ids = [r.session_id for r in rows if r.session_id]
    if not session_ids:
        return rows
    titles = c._load_sibling("_cctally_cache").read_session_titles_bounded(
        session_ids,
    )
    if not titles:
        return rows
    return [
        dataclasses.replace(r, title=titles[r.session_id])
        if r.session_id in titles else r
        for r in rows
    ]


def _tui_sessions_cached(
    now_utc: dt.datetime,
    range_start: dt.datetime,
    limit: int,
    skip_sync: bool,
) -> "list":
    """Assemble the full session set from the module-level ``SessionCache`` (#268).

    Cold tick: aggregate every session in ``[range_start, now]`` and populate
    the cache. Warm tick: re-aggregate ONLY the sessions touched since the
    last tick — each from its OWN full in-window entry set (a straddling /
    resumed session re-aggregates whole, no split-row). Returns the FULL
    cached set, window-filtered to ``[range_start, now]`` and sorted by
    ``last_activity`` desc; ``build_sessions_view`` then truncates to the view
    limit, which is what preserves correct eviction/**promotion** at the
    100-row boundary (Codex F5).

    Raises ``sqlite3.DatabaseError`` / ``OSError`` on a cache-open failure so
    ``_tui_build_sessions`` can fall back to the from-scratch path.
    """
    c = _cctally()
    sc = c._load_sibling("_lib_snapshot_cache")
    cache_conn = _tui_open_cache_read()
    try:
        def _aggregate_all():
            # #1157 §3.1: the cold tick folds the 365-day stream inside the
            # read's query session instead of materializing it.
            return get_claude_session_entries(
                range_start, now_utc, skip_sync=skip_sync,
                consume=_aggregate_claude_sessions,
            )

        def _reaggregate(last_seen, _affected):
            entries = _fetch_affected_session_entries(
                cache_conn, last_seen, range_start, now_utc,
            )
            return _aggregate_claude_sessions(entries)

        # Identity resolution here is the resolved ``session_id`` (via the
        # session_files join, filename-stem fallback when null). A late
        # null→session_id backfill on an existing path (the schema migration
        # that added the column shipped long ago) would re-key an already-cached
        # session; that is DELIBERATELY NOT handled per-tick (a session_files
        # rescan every tick would tax the exact hot path #268 optimizes, and
        # reachability is near-zero because files are named ``<sessionId>.jsonl``
        # so the stem == the sessionId in the overwhelming majority). Escape
        # hatches: a dashboard restart, the M5.2 orphan-prune generation bump, or
        # ``reset_session_cache_state()`` all re-cold-start the cache.
        #
        # #1172 spec 4.4: the Claude accounting generation is the cache's
        # signature, so every write that rotates it (a delete of
        # ``session_entries``, or a rewrite that displaces a row in place)
        # refolds cold. The warm re-aggregate below cannot see a session
        # whose last in-window row moved out of the window, nor a
        # filename-fallback member of an affected session (a path whose
        # ``session_files`` row is missing or has a NULL ``session_id``).
        # Mutations that displace nothing keep the warm path and that
        # documented fallback limitation; the cost is one ``cache_meta``
        # point read per build.
        full = sc.build_cached_sessions(
            cache_conn=cache_conn,
            aggregate_all=_aggregate_all,
            reaggregate=_reaggregate,
            extra_signature=c._load_sibling(
                "_cctally_cache")._read_claude_accounting_generation(
                    cache_conn),
        )
    finally:
        try:
            cache_conn.close()
        except sqlite3.Error:
            pass
    # #268 M5-additional (a): DROP aged-out sessions from the STORE, not just
    # from the returned view. Under a sliding `now`, a session whose
    # last_activity has fallen before range_start is out of [range_start, now]
    # — the from-scratch fetch wouldn't return it either — so evict it from the
    # module cache. Without this the store retains every session ever
    # cold-populated and grows unboundedly over long dashboard uptime. No-op on
    # a pinned `now` (every cold-populated session's last_activity is >=
    # range_start by construction), and cheap (a scalar partition over a few
    # thousand aggregates, not a 365-day entry re-scan).
    aged_out = {s.session_id for s in full if s.last_activity < range_start}
    if aged_out:
        sc.session_cache().drop(aged_out)
    in_window = [s for s in full if s.last_activity >= range_start]
    in_window.sort(key=lambda s: s.last_activity, reverse=True)
    return in_window


def _fetch_affected_session_entries(
    cache_conn: "sqlite3.Connection",
    last_seen_seq: int,
    range_start: dt.datetime,
    range_end: dt.datetime,
) -> "list":
    """Fetch (timestamp-ASC) every entry of every session touched by a row
    CHANGED since ``last_seen_seq`` — expanded across ``session_id`` siblings so
    a resumed session re-aggregates WHOLE — within ``[range_start, range_end]``.

    The column list + ``LEFT JOIN`` mirror ``get_claude_session_entries``
    EXACTLY (including the materialized ``speed`` column → ``usage_extra``), so
    the per-session aggregate is byte-identical to the from-scratch pass. The
    affected-source-paths set is inlined as a SQL subquery (parameterized only
    by ``last_seen_seq``) so the fetch stays a single timestamp-ordered result —
    no Python ``IN`` list to chunk, and stable first-seen model order.

    #270 (§7d, Codex-2c): the two affected-path subqueries key on
    ``mutation_seq > ?``, NOT ``id > ?`` — so an id-stable in-place finalization
    of an EXISTING session's row (which leaves ``MAX(id)`` flat) still selects
    that session's sibling paths and it re-aggregates WHOLE. On a pure-insert
    interval ``{mutation_seq > last}`` == ``{id > last}``, so byte-identical.
    """
    c = _cctally()
    _JoinedClaudeEntry = c._JoinedClaudeEntry
    start_iso = range_start.astimezone(dt.timezone.utc).isoformat()
    end_iso = range_end.astimezone(dt.timezone.utc).isoformat()
    sql = (
        "SELECT se.timestamp_utc, se.model, se.input_tokens, se.output_tokens, "
        "  se.cache_create_tokens, se.cache_read_tokens, se.source_path, "
        "  sf.session_id, sf.project_path, se.cost_usd_raw, se.speed, "
        "  se.cache_create_1h_tokens "
        "FROM session_entries se "
        "LEFT JOIN session_files sf ON sf.path = se.source_path "
        "WHERE se.timestamp_utc >= ? AND se.timestamp_utc <= ? "
        "  AND se.source_path IN ("
        # Sibling paths of every session_id touched by a changed row ...
        "    SELECT sf2.path FROM session_files sf2 WHERE sf2.session_id IN ("
        "      SELECT sf1.session_id FROM session_files sf1 "
        "      JOIN (SELECT DISTINCT source_path FROM session_entries "
        "            WHERE mutation_seq > ?) af "
        "        ON af.source_path = sf1.path "
        "      WHERE sf1.session_id IS NOT NULL"
        "    )"
        # ... UNION the touched files themselves (covers fallback / not-yet-
        # backfilled session_files rows keyed by filename stem).
        "    UNION "
        "    SELECT DISTINCT source_path FROM session_entries WHERE mutation_seq > ?"
        "  ) "
        "ORDER BY se.timestamp_utc ASC"
    )
    rows = cache_conn.execute(
        sql, (start_iso, end_iso, last_seen_seq, last_seen_seq),
    ).fetchall()
    return [
        _JoinedClaudeEntry(
            timestamp=dt.datetime.fromisoformat(row[0]),
            model=row[1],
            input_tokens=row[2],
            output_tokens=row[3],
            cache_creation_tokens=row[4],
            cache_read_tokens=row[5],
            source_path=row[6],
            session_id=row[7],
            project_path=row[8],
            cost_usd=row[9],
            usage_extra=({"speed": row[10]} if row[10] is not None else None),
            cache_1h_tokens=row[11],   # #195
        )
        for row in rows
    ]


@dataclass
class TuiSessionDetail:
    """Detailed view for the Session modal (spec §4.6.4).

    Built on demand when the modal opens — not part of DataSnapshot.
    """
    session_id: str
    started_at: dt.datetime
    last_activity_at: dt.datetime
    duration_minutes: float
    project_label: str
    project_path: str                     # full cwd
    source_paths: list[str]               # JSONL file paths (for resumed sessions, may be >1)
    models: list[tuple[str, str]]         # [(model_name, role)] role in {"primary","secondary"}
    input_tokens: int
    cache_creation_tokens: int
    cache_read_tokens: int
    output_tokens: int
    cache_hit_pct: float | None
    cost_per_model: list[tuple[str, float]]   # [(model_name, cost_usd)]
    cost_total_usd: float


def _tui_build_session_detail_indexed(
    session_id: str,
    range_start: dt.datetime,
    range_end: dt.datetime,
) -> Any | None:
    """Indexed direct lookup for one session by id.

    Walks ``session_files`` (indexed by ``session_id`` — migration
    ``idx_session_files_session_id``) for the 1-3 source_paths the
    session lives in, then fetches ONLY the entries from those paths
    in the supplied range. Aggregates the filtered list and returns
    the single matching ``ClaudeSessionUsage`` row.

    Returns ``None`` on three indistinguishable misses (the caller's
    fallback path handles them all):

    1. session_files row hasn't been backfilled yet for this id
       (CLAUDE.md "session_files is populated lazily" — first run
       after deploy).
    2. cache DB unavailable (open / lock contention).
    3. session_id is genuinely unknown.

    Falling back uniformly preserves correctness without distinguishing
    the cases; if the slow path also misses, the modal renders 404.
    """
    c = _cctally()
    open_cache_db = c.open_cache_db
    _JoinedClaudeEntry = c._JoinedClaudeEntry
    import _cctally_store_access as _store_access
    try:
        # #787 / #861 spec 5.11: a query caller (the dashboard's session
        # detail route) reads one query session; an owner keeps its opener.
        conn = (_store_access.held_session("cache")
                if _store_access.reads_through_query() else open_cache_db())
    except (sqlite3.DatabaseError, OSError):
        return None
    try:
        # 1) Source paths for this session id (indexed lookup).
        rows = conn.execute(
            "SELECT path FROM session_files WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        if not rows:
            return None
        paths = [r[0] for r in rows]
        # 2) Entries restricted to those paths in the range. Typical
        # path-count is 1-3 (resume across files), well below SQLite's
        # 999 parameter cap.
        start_iso = range_start.astimezone(dt.timezone.utc).isoformat()
        end_iso = range_end.astimezone(dt.timezone.utc).isoformat()
        placeholders = ",".join("?" * len(paths))
        cur = conn.execute(
            f"SELECT se.timestamp_utc, se.model, "
            f"  se.input_tokens, se.output_tokens, "
            f"  se.cache_create_tokens, se.cache_read_tokens, "
            f"  se.source_path, sf.session_id, sf.project_path, "
            f"  se.cost_usd_raw, se.speed, se.cache_create_1h_tokens "
            f"FROM session_entries se "
            f"LEFT JOIN session_files sf ON sf.path = se.source_path "
            f"WHERE se.timestamp_utc >= ? AND se.timestamp_utc <= ? "
            f"  AND se.source_path IN ({placeholders}) "
            f"ORDER BY se.timestamp_utc ASC",
            [start_iso, end_iso, *paths],
        )
        entries = [
            _JoinedClaudeEntry(
                timestamp=dt.datetime.fromisoformat(row[0]),
                model=row[1],
                input_tokens=row[2],
                output_tokens=row[3],
                cache_creation_tokens=row[4],
                cache_read_tokens=row[5],
                source_path=row[6],
                session_id=row[7],
                project_path=row[8],
                cost_usd=row[9],
                usage_extra=({"speed": row[10]} if row[10] is not None else None),
                cache_1h_tokens=row[11],   # #195
            )
            for row in cur
        ]
        if not entries:
            return None
        sessions = _aggregate_claude_sessions(entries)
        for s in sessions:
            if s.session_id == session_id:
                return s
        return None
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _tui_build_session_detail(
    session_id: str,
    *,
    now_utc: dt.datetime | None = None,
) -> TuiSessionDetail | None:
    """Look up one session by ID; return None if not found.

    Fast path: ``_tui_build_session_detail_indexed`` reads
    ``session_files`` by id, scopes the entries SELECT to the matching
    source_paths, and aggregates only those rows — turning the lookup
    from "build every session in 365 days" into an indexed direct
    fetch (~3000× fewer rows on real DBs).

    Slow-path fallback: when the indexed lookup misses (session_files
    not yet backfilled, cache unavailable, or genuinely unknown), the
    legacy bulk-fetch + linear scan still runs so the modal renders
    consistently with the panel's session list during the lazy-
    backfill window.
    """
    now_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    range_start = now_utc - dt.timedelta(days=365)
    match: Any | None = _tui_build_session_detail_indexed(
        session_id, range_start, now_utc,
    )
    if match is None:
        # Fall back to the bulk-aggregate path. Same shape as before,
        # used only when the index lookup couldn't conclude.
        # #1157 §3.1: the window is folded inside the read's query session.
        import _cctally_store_access as _store_access
        if _store_access.reads_through_query():
            # #787 / #861 spec 5.11: never the owner facade from a query
            # caller; a store the owner resolves raises (never "not found").
            sessions = _cctally()._load_sibling(
                "_cctally_cache").query_entries(
                    "claude_session_entries", range_start, now_utc,
                    consume=_aggregate_claude_sessions)
        else:
            sessions = get_claude_session_entries(
                range_start, now_utc, skip_sync=True,
                consume=_aggregate_claude_sessions,
            )
        for s in sessions:
            if s.session_id == session_id:
                match = s
                break
    if match is None:
        return None
    duration_min = (match.last_activity - match.first_activity).total_seconds() / 60.0
    total_read = match.cache_read_tokens
    total_io = match.input_tokens + match.cache_creation_tokens + match.cache_read_tokens
    cache_pct = (total_read / total_io * 100) if total_io > 0 else None
    # Build per-model rows. Role is "primary" for the first model seen in
    # this session (matches `_aggregate_claude_sessions` `models_order`),
    # "secondary" for the rest.
    models_with_role: list[tuple[str, str]] = []
    for i, m in enumerate(match.models):
        models_with_role.append((m, "primary" if i == 0 else "secondary"))
    # Per-model cost: prefer the aggregator's `model_breakdowns` (list of
    # dicts with `"model"` / `"cost"` keys, sorted by cost desc). Fall back
    # defensively to a single-row total if the attribute is missing or empty
    # so the modal stays renderable on any aggregator shape change.
    cost_per_model: list[tuple[str, float]] = []
    breakdowns = getattr(match, "model_breakdowns", None)
    if isinstance(breakdowns, list) and breakdowns:
        for mb in breakdowns:
            try:
                cost_per_model.append((str(mb["model"]), float(mb["cost"])))
            except (KeyError, TypeError, ValueError):
                continue
    if not cost_per_model and match.models:
        # Single-model fallback: attribute total to primary.
        cost_per_model.append((match.models[0], float(match.cost_usd)))
    return TuiSessionDetail(
        session_id=match.session_id,
        started_at=match.first_activity,
        last_activity_at=match.last_activity,
        duration_minutes=duration_min,
        project_label=os.path.basename(match.project_path) or match.project_path,
        project_path=match.project_path,
        source_paths=list(match.source_paths or []),
        models=models_with_role,
        input_tokens=int(match.input_tokens),
        cache_creation_tokens=int(match.cache_creation_tokens),
        cache_read_tokens=int(match.cache_read_tokens),
        output_tokens=int(match.output_tokens),
        cache_hit_pct=cache_pct,
        cost_per_model=cost_per_model,
        cost_total_usd=float(match.cost_usd),
    )


def _tui_captured_retractions(sig) -> "tuple[int, int]":
    """The build's ``(claude, codex)`` source-deletion counts (#862 §5.10).

    A provider the build's matching cut covers takes the count captured with
    that cut (its published state); any other provider takes the count the
    signature read (the cold builder's state is no older). ``(0, 0)`` when
    neither has one."""
    legs = tuple(getattr(sig, "retraction_seq", None) or (0, 0))
    cut = _cctally_read_model_query.build_cut()
    out = []
    for index, provider in enumerate(("claude", "codex")):
        item = cut.of(provider) if cut is not None else None
        out.append(int(item.retraction_seq) if item is not None
                   else int(legs[index]))
    return (out[0], out[1])


#: The ``SnapshotSignature`` legs Codex's own cache rows move (#862 §1
#: Amendment F1, F1.2): its entries, its physical and accounting mutation
#: sequences and its ingest backlog, plus its deletion count
#: (``retraction_seq[1]``). The stats-side Codex digest is not among them.
_TUI_CODEX_SIGNATURE_LEGS = (
    "max_codex_id", "codex_physical_mutation_seq",
    "codex_accounting_mutation_seq", "codex_ingest_backlog_sig",
)


def _tui_with_codex_legs(sig, fresh):
    """``sig`` with Codex's data legs replaced by ``fresh``'s (#862 §1
    Amendment F1, F1.2): the signature a Codex read after the cut handle's
    release is stamped with, every other leg as ``sig`` read it."""
    legs = tuple(getattr(sig, "retraction_seq", None) or (0, 0))
    fresh_legs = tuple(getattr(fresh, "retraction_seq", None) or (0, 0))
    return sig._replace(
        **{name: getattr(fresh, name) for name in _TUI_CODEX_SIGNATURE_LEGS},
        retraction_seq=(legs[0], fresh_legs[1]))


#: The ``SnapshotSignature`` legs Claude's own cache rows move (#862 §1
#: Amendment F1, F1.2): its entries and their mutation sequence, plus its
#: deletion count (``retraction_seq[0]``).
_TUI_CLAUDE_SIGNATURE_LEGS = ("max_entry_id", "entry_mutation_seq")


def _tui_with_claude_legs(sig, fresh):
    """``sig`` with Claude's data legs replaced by ``fresh``'s (#862 §1
    Amendment F1, F1.2): the legs an uncovered Claude capture after the cut
    handle's release is stamped with, every other leg as ``sig`` read it."""
    legs = tuple(getattr(sig, "retraction_seq", None) or (0, 0))
    fresh_legs = tuple(getattr(fresh, "retraction_seq", None) or (0, 0))
    return sig._replace(
        **{name: getattr(fresh, name) for name in _TUI_CLAUDE_SIGNATURE_LEGS},
        retraction_seq=(fresh_legs[0], legs[1]))


class _TuiStatsLegs(NamedTuple):
    """The stats-side signature legs a source build's post-build bracket
    compares (``max_wus_id``, ``max_wcs_id``, ``reset_sig``)."""

    max_wus_id: int
    max_wcs_id: int
    reset_sig: tuple


def _tui_stats_signature_legs(stats_conn) -> _TuiStatsLegs:
    """The post-build bracket's stats legs, read on ``stats_conn`` alone
    (#862 §1 Amendment F1, F1.2): a held build re-reads none of the cache
    legs its cut handle pinned."""
    sc = _cctally()._load_sibling("_lib_snapshot_cache")
    return _TuiStatsLegs(
        max_wus_id=sc._max_id(stats_conn, "weekly_usage_snapshots"),
        max_wcs_id=sc._max_id(stats_conn, "weekly_cost_snapshots"),
        reset_sig=sc._reset_sig(stats_conn),
    )


def _tui_clock_after_release(clock, state, *, now_utc):
    """``clock(state, now_utc=now_utc)`` for a state built (or degraded)
    after the build's cut handle ended (#862 §1 Amendment F1, F1.2). A state
    this build constructed is clocked at its own instant and reads nothing.
    A prior one degraded after a failed fold reads its rolling budget day in
    its own short session, as a clock outside a build does, instead of
    through the released handle."""
    if _cctally_read_model_query.held_build() \
            and _cctally_read_model_query.build_handle() is None:
        with _cctally_read_model_query.using_cut(None):
            return clock(state, now_utc=now_utc)
    return clock(state, now_utc=now_utc)


def _tui_restamp_uncovered(dispatch_sig, codex_dependency, dispatch_key):
    """``(dispatch_sig, codex_dependency, dispatch_key)`` restamped with
    what the current attempt read for Codex after its cut handle's release
    (#862 §1 Amendment F1, F1.2; ``_TUI_UNCOVERED_READ``): the published
    Codex state was built from that snapshot, so the snapshot's
    ``data_version``, its live legs and its dispatch key name it, never the
    cut's older Codex legs. Unchanged when the attempt read no uncovered
    Codex or has no dispatch signature."""
    reads = _TUI_UNCOVERED_READ.get()
    found = reads.get("codex") if reads else None
    if found is None or dispatch_sig is None:
        return dispatch_sig, codex_dependency, dispatch_key
    sig = _tui_with_codex_legs(dispatch_sig, found[0])
    dependency = found[1]
    if dispatch_key is not None:
        dispatch_key = (sig, dispatch_key[1], dependency, *dispatch_key[3:])
    return sig, dependency, dispatch_key


def _snapshot_data_version(sig, retractions=None) -> str:
    """#300 — compact, deterministic change-signal string from the DB dispatch
    signature (``_lib_snapshot_cache.SnapshotSignature``).

    Changes iff any DB leg the dashboard's detail endpoints read changed
    (session entries + their id-stable mutation counter, weekly usage/cost,
    reset events, codex entries, cache generation); stays flat on an idle tick
    (idle ⇔ signature unchanged). Returns ``""`` when no signature was computed
    (the non-precompute / TUI path, which never consumes it) — the browser's
    ``revalToken`` then falls back to ``generated_at``. Every leg is an int
    (``reset_sig`` is a 2-int tuple), so a ``"."``-join is process-stable (no
    hash-seed dependence, unlike ``hash()``)."""
    if sig is None:
        return ""
    rs = getattr(sig, "reset_sig", None) or (0, 0)
    numeric_legs = ".".join(str(int(x)) for x in (
        sig.max_entry_id, sig.entry_mutation_seq, sig.max_wus_id,
        sig.max_wcs_id, rs[0], rs[1], sig.max_codex_id, sig.generation,
        getattr(sig, "codex_physical_mutation_seq", 0),
    ))
    digest = getattr(sig, "codex_stats_digest", "")
    out = numeric_legs if not digest else f"{numeric_legs}.{digest}"
    # #862 §5.10: the source-deletion count at the build's published cut
    # (``retractions``, ``_tui_captured_retractions``; else the signature's
    # own legs), summed over providers and appended only once a deletion was
    # recorded, so every other store keeps its bytes. A non-maximum delete
    # by any process moves no leg above, and the browser compares this
    # string opaquely to refetch its open detail views. After the optional
    # Codex digest and before `.a`; `k` is no hex digit, so it never reads
    # as the unprefixed digest.
    retracted = sum(int(x) for x in (
        retractions if retractions is not None
        else (getattr(sig, "retraction_seq", None) or (0, 0))))
    out = out if retracted <= 0 else f"{out}.k{retracted}"
    # #341 finding 9: fold the account registry/active-identity digest so an
    # account switch with zero new rows still flips the SSE change-signal. Empty
    # for every <=1-account install (byte-neutral — never appended).
    acct = getattr(sig, "accounts_digest", "")
    out = out if not acct else f"{out}.a{acct}"
    # public #5: a budgeted tick can change the Codex ingest backlog while every
    # other leg stays flat, and the envelope publishes that backlog. Folding it
    # in is what leaves the idle short-circuit so the source bundle is rebuilt
    # at all. Empty once the backlog has drained, so it is byte-neutral there.
    backlog = getattr(sig, "codex_ingest_backlog_sig", "")
    out = out if not backlog else f"{out}.b{backlog}"
    # #556 S3 §2.9: the Claude alert relations. A fired or armed Claude alert
    # moves no numeric leg above, so without this the detail endpoints' change
    # signal stays flat across a tick that added an alert row.
    claude_digest = getattr(sig, "claude_stats_digest", "")
    out = out if not claude_digest else f"{out}.x{claude_digest}"
    # #836 spec 5.7 item 1: the Claude weekly rejection state. Empty on a store
    # with no retired snapshot and no unavailable five-hour join, so it is
    # byte-neutral there.
    retired = getattr(sig, "claude_weekly_retired_digest", "")
    out = out if not retired else f"{out}.r{retired}"
    # #1050 spec 4.5 item 2: the Claude content revision leg, so an in-place
    # rewrite of a published Claude row revalidates the browser. `""` on a
    # never-mutated store, so its bytes are unchanged.
    revision = getattr(sig, "claude_content_revision", "")
    return out if not revision else f"{out}.c{revision}"


def _tui_evidence_eligible_at(conn, as_of_utc: dt.datetime) -> "dt.datetime | None":
    """The earliest instant after ``as_of_utc`` at which evidence a build at
    that as-of excluded becomes eligible, or None (#836, spec 5.7 item 2).

    The candidates are the rows a later instant's build could admit:

    * weekly snapshots captured after ``as_of_utc`` whose `week_start_date` is
      at or after the as-of date minus eight days — every boundaryful window
      that can contain the as-of instant (including another account's older
      overlapping window), the date-only leg, a later window and the
      no-current-card case. That leading range is an `idx_usage_week_time`
      range, never a whole-table scan; held rows are included, since the
      five-hour reading reads them;
    * `week_reset_events` rows taking effect after it (the decorated cycle
      admits a reset by its effective instant) or detected after it (the
      merged override admits one by its detection instant).

    Instants are compared with `unixepoch`, never lexically: the columns carry
    mixed offset spellings. A far-future row (a clock error) only postpones
    the one rebuild; it never disables the idle path.
    """
    as_of = as_of_utc.astimezone(dt.timezone.utc)
    as_of_iso = _iso_z(as_of)
    floor_date = (as_of.date() - dt.timedelta(days=8)).isoformat()
    candidates: list[str] = [
        row[0] for row in conn.execute(
            "SELECT captured_at_utc FROM weekly_usage_snapshots "
            "WHERE week_start_date >= ? "
            "AND unixepoch(captured_at_utc) > unixepoch(?)",
            (floor_date, as_of_iso)).fetchall()
    ]
    try:
        for effective, detected in conn.execute(
                "SELECT effective_reset_at_utc, detected_at_utc "
                "FROM week_reset_events "
                "WHERE unixepoch(effective_reset_at_utc) > unixepoch(?) "
                "   OR unixepoch(detected_at_utc) > unixepoch(?)",
                (as_of_iso, as_of_iso)).fetchall():
            candidates.extend(v for v in (effective, detected) if v)
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
    eligible: "dt.datetime | None" = None
    for text in candidates:
        try:
            instant = parse_iso_datetime(text, "evidence_eligible_at")
        except (TypeError, ValueError):
            continue
        if instant > as_of and (eligible is None or instant < eligible):
            eligible = instant
    return eligible


def _tui_evidence_matured(prior, now_utc: dt.datetime) -> bool:
    """Has evidence ``prior`` excluded by its as-of become eligible at
    ``now_utc``? (#836, spec 5.7 item 2: the idle gate refuses then.)"""
    eligible = getattr(prior, "evidence_eligible_at", None)
    return eligible is not None and now_utc >= eligible


def _tui_source_copy(value: object) -> object:
    """Copy only JSON-shaped legacy envelope values into a source state."""
    if isinstance(value, dict):
        return {str(key): _tui_source_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_tui_source_copy(item) for item in value]
    return value


def _tui_claude_resource_row(
    row: object,
    *,
    resource: str,
    identity: object,
    remove: tuple[str, ...] = (),
) -> dict[str, object]:
    """Attach S4's opaque owner key while dropping legacy raw identities."""
    raw = row if isinstance(row, dict) else {}
    wire = {
        str(name): _tui_source_copy(value)
        for name, value in raw.items()
        if name not in {"key", *remove}
    }
    wire["key"] = dashboard_resource_key(resource, "claude", identity)
    wire["source"] = "claude"
    return wire


def alert_row_owner(
    axis: object, vendor: object, metric: object,
) -> str:
    """Total ownership classifier for a legacy alert row (#556 S3 §3.4).

    Raises on an unregistered axis, so adding a seventh axis without deciding
    its owner fails a test instead of shipping a row invisible everywhere. The
    predicate this replaced answered `False` for an unknown axis, which reads
    as "Codex owns it" and is indistinguishable from a real Codex row.
    """
    # #1145 S2 §6.12: an Antigravity row is neither Claude's nor Codex's,
    # whatever axis carries it; no TUI tab renders it.
    if vendor == "antigravity" or axis == "antigravity_budget":
        return "antigravity"
    if axis in {"weekly", "five_hour", "budget", "project_budget"}:
        # An absent vendor is the established Claude meaning: the legacy rows
        # predate the additive vendor field. An explicit non-Claude vendor is
        # never relabelled — `project_budget` gained that check here, having
        # previously claimed every row whatever its vendor said.
        return "codex" if vendor == "codex" else "claude"
    if axis == "projected":
        # The metric is the owner here, and it is enumerated rather than
        # defaulted. Defaulting an unrecognized metric to Claude would let a
        # future Codex-side projected metric render in the Claude tab, and
        # defaulting it to Codex would drop it from every surface without a
        # word — the two failure modes this classifier exists to prevent.
        if metric in {"weekly_pct", "budget_usd"}:
            return "claude"
        if metric == "codex_budget_usd":
            return "codex"
        raise ValueError(f"no ownership rule for projected metric {metric!r}")
    if axis == "codex_budget":
        return "codex"
    raise ValueError(f"no ownership rule for alert axis {axis!r}")


def _tui_claude_owner_version_fragment(claude_data: object) -> str:
    """The decorated Claude source-version fragment (#836 spec 5.7), or "".

    A digest of the displayed account, its label and the published scoped
    history index's identity (each entry's key, detail stamp and current
    flag), read from the already-projected source data. Only a decorated
    build publishes ``current_week.account_key``, so every undecorated build
    returns "" and its version bytes stay as they were.
    """
    hero = claude_data.get("hero") if isinstance(claude_data, dict) else None
    cw = hero.get("current_week") if isinstance(hero, dict) else None
    if not isinstance(cw, dict):
        return ""
    owner = cw.get("account_key")
    if not isinstance(owner, str) or not owner:
        return ""
    index = cw.get("week_index")
    entries = [
        (e.get("key"), e.get("detail_stamp"), bool(e.get("is_current")))
        for e in (index if isinstance(index, list) else ())
        if isinstance(e, dict)
    ]
    material = json.dumps(
        [owner, cw.get("account_label"), entries],
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _tui_project_claude_source_data(legacy_envelope: object) -> dict[str, object]:
    """Project one completed Claude legacy envelope without further DB reads.

    The legacy dashboard snapshot is still the authoritative Claude model.
    This adapter only places its already-rendered values under the S4 source
    contract, replacing native route identities with opaque provider-qualified
    resource keys.  It deliberately never opens a connection or invokes a
    loader, so the source bundle remains part of the one coordinated read.
    """
    legacy = legacy_envelope if isinstance(legacy_envelope, dict) else {}
    daily = legacy.get("daily") if isinstance(legacy.get("daily"), dict) else {}
    monthly = legacy.get("monthly") if isinstance(legacy.get("monthly"), dict) else {}
    weekly = legacy.get("weekly") if isinstance(legacy.get("weekly"), dict) else {}
    sessions = legacy.get("sessions") if isinstance(legacy.get("sessions"), dict) else {}
    projects = legacy.get("projects") if isinstance(legacy.get("projects"), dict) else {}
    blocks = legacy.get("blocks") if isinstance(legacy.get("blocks"), dict) else {}
    current_week = legacy.get("current_week") if isinstance(legacy.get("current_week"), dict) else {}

    session_rows: list[dict[str, object]] = []
    for ordinal, row in enumerate(sessions.get("rows", ()) or ()):
        raw = row if isinstance(row, dict) else {}
        native_id = raw.get("session_id")
        identity = native_id if isinstance(native_id, str) and native_id else (
            ordinal, raw.get("started_utc"),
        )
        session_rows.append(_tui_claude_resource_row(
            raw,
            resource="session",
            identity=identity,
            remove=("session_id", "project_key"),
        ))

    current_project = projects.get("current_week")
    current_project = current_project if isinstance(current_project, dict) else {}
    trend_project = projects.get("trend")
    trend_project = trend_project if isinstance(trend_project, dict) else {}

    def project_rows(rows: object) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        for ordinal, row in enumerate(rows if isinstance(rows, (list, tuple)) else ()):
            raw = row if isinstance(row, dict) else {}
            legacy_key = raw.get("key")
            identity = legacy_key if isinstance(legacy_key, str) and legacy_key else ordinal
            result.append(_tui_claude_resource_row(
                raw,
                resource="project",
                identity=identity,
                remove=("bucket_path",),
            ))
        return result

    current_project_rows = project_rows(current_project.get("rows", ()))
    trend_project_rows = project_rows(trend_project.get("projects", ()))
    project_source = {
        "current_week": {
            str(name): _tui_source_copy(value)
            for name, value in current_project.items() if name != "rows"
        } | {"rows": current_project_rows},
        "trend": {
            str(name): _tui_source_copy(value)
            for name, value in trend_project.items() if name != "projects"
        } | {"projects": trend_project_rows},
        # Route lookup is a flat source resource collection; the existing
        # dashboard panel shapes remain above unchanged except for identity.
        "rows": current_project_rows or trend_project_rows,
    }

    block_rows: list[dict[str, object]] = []
    for ordinal, row in enumerate(blocks.get("rows", ()) or ()):
        raw = row if isinstance(row, dict) else {}
        start_at = raw.get("start_at")
        identity = start_at if isinstance(start_at, str) and start_at else ordinal
        block_rows.append(_tui_claude_resource_row(
            raw, resource="block", identity=identity,
        ))

    def milestone_rows(rows: object, kind: str) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        for ordinal, row in enumerate(rows if isinstance(rows, (list, tuple)) else ()):
            raw = row if isinstance(row, dict) else {}
            result.append(_tui_claude_resource_row(
                raw,
                resource=kind,
                identity=(ordinal, raw.get("percent"), raw.get("crossed_at_utc")),
            ))
        return result

    weekly_milestones = milestone_rows(current_week.get("milestones", ()), "quota_milestone")
    five_hour_milestones = milestone_rows(
        current_week.get("five_hour_milestones", ()), "quota_milestone",
    )
    quota_current = {
        str(name): _tui_source_copy(value)
        for name, value in current_week.items()
        if name not in {"milestones", "five_hour_milestones"}
    }

    alert_rows: list[dict[str, object]] = []
    for ordinal, row in enumerate(legacy.get("alerts", ()) or ()):
        raw = row if isinstance(row, dict) else {}
        axis = raw.get("axis")
        vendor = raw.get("vendor")
        metric = raw.get("metric")
        if alert_row_owner(axis, vendor, metric) != "claude":
            continue
        alert_rows.append(_tui_claude_resource_row(
            raw,
            resource="alert",
            identity=(ordinal, raw.get("axis"), raw.get("threshold"), raw.get("alerted_at")),
        ))

    budget_settings = _tui_source_copy(legacy.get("alerts_settings"))
    if isinstance(budget_settings, dict):
        # The legacy top-level settings mirror contains Codex and Antigravity
        # capability flags for its combined/dashboard compatibility surface.
        # They are not Claude-provider facts and would make a reused Claude
        # state stale after another provider's budget/config change.
        for key in (
            "codex_budget_configured",
            "codex_budget_alerts_enabled",
            "codex_projected_enabled",
            "antigravity_budget_configured",
            "antigravity_budget_alerts_enabled",
        ):
            budget_settings.pop(key, None)
    return {
        "hero": {
            # #556 S1 §3.4: current-cycle accounting, NOT the thirty-day
            # rollup. Both providers' `hero.cost_usd` / `hero.total_tokens`
            # now mean the same thing; the thirty-day figures keep their own
            # home in `periods.daily`. `None` when no current week resolves —
            # composition distinguishes an empty provider from an unresolved
            # cycle by the provider's availability, and a zero here would make
            # both read as observed spend.
            "cost_usd": current_week.get("spent_usd"),
            "total_tokens": current_week.get("total_tokens"),
            "header": _tui_source_copy(legacy.get("header")),
            "current_week": _tui_source_copy(current_week),
            "forecast": _tui_source_copy(legacy.get("forecast")),
            "trend": _tui_source_copy(legacy.get("trend")),
        },
        "periods": {
            "daily": _tui_source_copy(daily),
            "monthly": _tui_source_copy(monthly),
            "weekly": _tui_source_copy(weekly),
        },
        "sessions": {
            **{
                str(name): _tui_source_copy(value)
                for name, value in sessions.items() if name != "rows"
            },
            "rows": session_rows,
        },
        "projects": project_source,
        "quota": {
            "current_week": quota_current,
            "blocks": block_rows,
            "milestones": weekly_milestones,
            "five_hour_milestones": five_hour_milestones,
        },
        "budget": {
            "forecast": _tui_source_copy(legacy.get("forecast")),
            "settings": budget_settings,
        },
        "alerts": {"rows": alert_rows},
    }


def _tui_claude_cycle_is_resolved(
    current_week: object, now_utc: dt.datetime,
) -> bool:
    """Whether Claude's current week resolves AND has not expired (#556 §4.1).

    A stale percent observation does not enter this: the boundary can be
    perfectly resolved while the number that reports progress against it is an
    hour old.
    """
    if not isinstance(current_week, dict):
        return False
    end = _tui_normalized_period_instant(current_week.get("reset_at_utc"))
    if end is None:
        return False
    return now_utc.astimezone(dt.timezone.utc) < dt.datetime.fromisoformat(end)


def _tui_claude_domain_freshness(
    source_data: dict[str, object] | None,
    *,
    now_utc: dt.datetime,
) -> dict[str, str]:
    """Derive Claude's axes from its selected weekly snapshot evidence.

    #556 S1 §4.1 repoints the two axes it publishes. ``quota`` carries the
    percent-OBSERVATION age, which is what it always described. ``hero`` now
    carries current-cycle ACCOUNTING resolvability: fresh while the boundary
    resolves and has not expired, so the backward-looking counters inside it
    are publishable. Pointing ``hero`` at the percent age is what kept All's
    combined caveat permanently on, because that clock's 90-second bound is
    forty times tighter than the Codex weekly one it was joined with.

    The legacy current-week label has a third presentation-only ``aging``
    state. The source contract deliberately keeps the frozen fresh/stale
    vocabulary: only the exact stale label moves the quota axis.
    """
    data = source_data if isinstance(source_data, dict) else {}
    hero = data.get("hero")
    current_week = hero.get("current_week") if isinstance(hero, dict) else None
    freshness = (
        current_week.get("freshness")
        if isinstance(current_week, dict) else None
    )
    quota = (
        "stale"
        if isinstance(freshness, dict) and freshness.get("label") == "stale"
        else "fresh"
    )
    accounting = (
        "fresh" if _tui_claude_cycle_is_resolved(current_week, now_utc) else "stale"
    )
    return {"hero": accounting, "quota": quota, "sessions": "fresh"}


def _tui_claude_with_current_week_freshness(
    state: SourceDashboardState,
    freshness: "Mapping[str, object] | None",
) -> SourceDashboardState:
    """``state`` publishing ``freshness`` as its current-week freshness: both
    source copies (``hero.current_week.freshness``,
    ``quota.current_week.freshness``) and the quota domain clock, which is
    `stale` exactly when that label is (`_tui_claude_domain_freshness`'s
    rule, None -> `fresh`). For the ticks that keep a Claude state without
    rebuilding it (#1018 twin spec 5.5): the idle clock and exact-version
    reuse. Returns ``state`` itself when nothing changes; never mutates it."""
    if state.source != "claude" or not isinstance(state.data, Mapping):
        return state
    value = None if freshness is None else _tui_source_copy(dict(freshness))
    data = dict(state.data)
    changed = False
    for domain in ("hero", "quota"):
        section = data.get(domain)
        current_week = (
            section.get("current_week") if isinstance(section, Mapping)
            else None)
        if not isinstance(current_week, Mapping):
            continue
        if current_week.get("freshness") == value:
            continue
        data[domain] = {
            **dict(section),
            "current_week": {**dict(current_week), "freshness": value},
        }
        changed = True
    domain_freshness = dict(state.domain_freshness or {})
    quota = (
        "stale" if isinstance(value, dict) and value.get("label") == "stale"
        else "fresh")
    if domain_freshness.get("quota") != quota:
        domain_freshness["quota"] = quota
        changed = True
    if not changed:
        return state
    refreshed = dataclasses.replace(
        state, data=data, domain_freshness=domain_freshness)
    return state if refreshed == state else refreshed


class _ProjectedBudgetEvents(tuple):
    """#862 T9: the (empty) cost events of a budget built from the read-model
    projections; the source build turns it into the server-private
    ``_CLAUDE_BUDGET_PROJECTED_KEY`` flag (the state's ``clock_data`` is
    frozen, which does not keep a tuple subclass)."""

    __slots__ = ()


#: #862 T9: server-private ``clock_data`` flag. Set when the published budget
#: came from the projections: its rolling-24 h spend is then reclocked from
#: them too (complete slots plus the two edge slots, §5.4,
#: `_tui_claude_recent_24h_usd`), so neither the build nor the idle clock
#: holds or re-reads the trailing day's rows.
_CLAUDE_BUDGET_PROJECTED_KEY = "claude_budget_projected"

#: #1168: server-private ``clock_data`` key of a Claude generation: the 5h
#: anchors its published Blocks rows were grouped with
#: (`_lib_blocks.pack_recorded_anchors`). It travels with the generation
#: through every reuse, degrade, retention and freeze, so a block detail can
#: regroup a listed row after the current panel has moved on.
_CLAUDE_BLOCK_ANCHORS_KEY = "claude_block_anchors"


def _tui_claude_parse_status_instant(value) -> dt.datetime:
    return dt.datetime.fromisoformat(
        str(value).replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def _tui_claude_recent_24h_usd(
    status: Mapping[str, object], now_utc: dt.datetime,
) -> float:
    """The budget's rolling-24 h spend at ``now_utc``: entries in
    ``[max(start, now - 24h), min(now, end))`` priced ``auto``, rounded with
    the producer's ``fsum`` semantics.

    Read over the build's matching cut when one is installed, else over a
    cut captured in one short query session; with no matching cut (a
    provider rebuilding, the feed behind) the same session reads the window's
    base rows, the cold sum."""
    query = _cctally_read_model_query
    start_at = _tui_claude_parse_status_instant(status["window_start_at"])
    end_at = _tui_claude_parse_status_instant(status["window_end_at"])
    projected = query.read_through(
        "claude", lambda cut: query.budget_recent_spend(
            cut, start_at, now_utc, end=end_at))
    if projected is not query.MISS:
        return projected.value("fsum")
    import _cctally_store_access
    recent_start = max(start_at, now_utc - dt.timedelta(hours=24))
    stop = max(recent_start, min(now_utc, end_at))
    with _cctally_store_access.QueryService.session("cache") as session:
        cut = query.capture_cut(session, ("claude",))
        if cut is not None:
            return query.budget_recent_spend(
                cut, start_at, now_utc, end=end_at,
                conn=session.conn).value("fsum")
        rows = tuple(_cctally().iter_shared_range_entries(
            session.conn, start=recent_start, end_exclusive=stop))
    # The idle reclock may run outside a build: the node is the dashboard's,
    # so it is the exact `fsum` node either way (spec §4.2 item 6).
    import _lib_exact_sum
    return _lib_exact_sum.money_fsum(
        cost for _timestamp, cost in _tui_claude_budget_events_from_rows(rows))


def _refresh_claude_budget_clock(
    state: SourceDashboardState,
    *,
    now_utc: dt.datetime,
) -> SourceDashboardState:
    """Re-run the pure pace kernel over Claude's frozen budget facts.

    #556 S5 §3.7. Separate from ``_refresh_claude_source_clock`` because the two
    are called from different places: that one runs ONLY on the pure-idle short
    circuit and needs the legacy ``current_week`` object and the raw config,
    neither of which the source-bundle builder holds. This one needs only the
    published status and the server-private cost events, so it can be called
    unconditionally after every build, reuse and degrade branch — which is what
    §3.7 requires, because exact-version Claude reuse returns the prior object
    unchanged and would otherwise republish a budget frozen at the instant it
    was built.

    Same-instant identity is preserved: the underlying kernel is deterministic
    in ``now``, so a freshly built state reclocks to itself and the equality
    guards below hand the caller the exact object it passed in.
    """
    if state.source != "claude" or not isinstance(state.data, Mapping):
        return state
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError("now_utc must be timezone-aware")
    now_utc = now_utc.astimezone(dt.timezone.utc)
    budget_domain = state.data.get("budget")
    if not isinstance(budget_domain, Mapping):
        return state
    status = budget_domain.get("status")
    if not isinstance(status, Mapping):
        return state
    clock_data = (
        state.clock_data if isinstance(state.clock_data, Mapping) else {})
    cost_events = clock_data.get("claude_budget_cost_events", ())
    recent_24h_usd = None
    if clock_data.get(_CLAUDE_BUDGET_PROJECTED_KEY):
        # #862 §1 Amendment F1 (F1.2): at the state's own build instant the
        # published status already is the answer (the rolling day was read
        # from the build's cut), so a state built after the cut handle's end
        # reads nothing, as the Codex twin's projected re-clock does.
        if state.last_success_at == now_utc:
            return state
        try:
            recent_24h_usd = _tui_claude_recent_24h_usd(status, now_utc)
        except Exception:
            _lib_log.get_logger("dashboard").error(
                "claude budget rolling spend could not be reclocked",
                exc_info=True,
            )
            return state
    refreshed = _refresh_budget_status_clock(
        status,
        now_utc,
        cost_events=cost_events,
        recent_24h_usd=recent_24h_usd,
    )
    if refreshed is None or refreshed == status:
        return state
    data = dict(state.data)
    data["budget"] = {**dict(budget_domain), "status": refreshed}
    refreshed_state = dataclasses.replace(state, data=data)
    return state if refreshed_state == state else refreshed_state


def _refresh_claude_source_clock(
    state: SourceDashboardState,
    *,
    current_week: object,
    now_utc: dt.datetime,
    raw_config: dict[str, object],
    refresh_current_week: bool = True,
) -> SourceDashboardState:
    """Advance Claude's weekly axes from frozen snapshot evidence only.

    ``refresh_current_week`` False (the idle tick's confirming-reading lookup
    failed, #1018 twin spec 5.5) keeps the prior current-week freshness
    copies and quota clock; the accounting and budget legs still run."""
    if state.source != "claude":
        return state
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError("now_utc must be timezone-aware")
    domain_freshness = dict(state.domain_freshness or {})
    # #556 S1 §4.1: the two axes advance from DIFFERENT evidence. Both legs run
    # on every tick — this used to write one percent-derived label to both, and
    # it also returned early on a missing capture, which left the accounting
    # axis frozen at its build-time value for the whole idle stretch.
    week_end = getattr(current_week, "week_end_at", None)
    domain_freshness["hero"] = (
        "fresh"
        if isinstance(week_end, dt.datetime)
        and now_utc.astimezone(dt.timezone.utc) < (
            week_end if week_end.tzinfo is not None
            else week_end.replace(tzinfo=dt.timezone.utc)
        ).astimezone(dt.timezone.utc)
        else "stale"
    )
    # #1018 twin spec 5.4: the quota axis and the source copies of the
    # current-week freshness follow the card's newest CONFIRMING reading,
    # recomputed on every tick — including to None, where the quota axis is
    # `fresh` (a null age is unknown, not old) rather than the value a prior
    # tick left. The stored row's `latest_snapshot_at` no longer feeds it.
    freshness_config = _tui_oauth_usage_cfg(raw_config)
    refreshed = dataclasses.replace(state, domain_freshness=domain_freshness)
    if refresh_current_week:
        import _cctally_dashboard_envelope
        freshness = _cctally_dashboard_envelope.current_week_freshness(
            getattr(current_week, "latest_weekly_reading_at", None),
            now_utc=now_utc, oauth_usage_cfg=freshness_config)
        refreshed = _tui_claude_with_current_week_freshness(
            refreshed, freshness)
    # #556 S5 §3.7: the budget leg runs on the pure-idle path too. It is the
    # SAME helper the bundle builder calls after every other branch, so the two
    # paths cannot drift.
    refreshed = _refresh_claude_budget_clock(refreshed, now_utc=now_utc)
    return state if refreshed == state else refreshed


def _tui_normalized_period_instant(value: object) -> str | None:
    """One canonical UTC spelling for a published cycle bound (#556 S1 §3.6).

    Legacy rows carry local-offset spellings and current rows carry `Z`, so the
    raw text is not an identity: hashing it would rebuild the Claude source on
    a spelling change that moved no boundary. Returns ``None`` for anything
    that does not parse as an instant.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        return parse_iso_datetime(value, "period bound").astimezone(
            dt.timezone.utc).isoformat()
    except ValueError:
        return None


def _tui_claude_period_identity(claude_data: object) -> str:
    """The effective current-cycle bounds, as a version fragment (§3.6).

    `claude_version` carried the database signatures, the semantics identity
    and the accounts digest but no period, and `reuse_coherent_source_state`
    returns the exact prior object on an unchanged version — so a week that
    rolled over with no database movement could be republished as current.
    The snapshot-level `_snapshot_period_rolled_over` gate already covers the
    undecorated case; this is the second layer, so provider reuse cannot
    outlive the cycle even if that gate is later changed.

    The bounds are read from the SAME resolved object the aggregation used
    (`current_week`, stored after `_apply_midweek_reset_override`), so a stale
    identity can never accompany a shortened range.

    The literal `"none"` degradation is deliberate and is NOT an oversight. A
    caller that holds no `claude_data` — the capture and QA paths — contributes
    a constant fragment, so layer two adds no rollover protection there. Those
    paths are still covered by the snapshot-level `_snapshot_period_rolled_over`
    gate, which is layer one and is what production reuse actually runs behind.
    """
    data = claude_data if isinstance(claude_data, dict) else {}
    hero = data.get("hero")
    current_week = hero.get("current_week") if isinstance(hero, dict) else None
    if not isinstance(current_week, dict):
        return "none"
    start = _tui_normalized_period_instant(current_week.get("week_start_at"))
    end = _tui_normalized_period_instant(current_week.get("reset_at_utc"))
    if start is None and end is None:
        return "none"
    return f"{start or ''}~{end or ''}"


def _tui_resolve_account_scope(stats_conn, provider: str) -> dict[str, object] | None:
    """Read one provider's authoritative REAL account count (#556 S1 §3.8).

    Returns ``None`` when the count cannot be read. That is the FAIL-CLOSED
    path: composition withholds the combined figure rather than assuming a
    single account. It is deliberately the opposite of the builders' existing
    swallow-and-degrade behaviour for the accounts WIRE, where the fallback
    loses decoration styling; here it would publish a wrong number.

    #819: the read and the narrow catch that used to be written out here now
    live in ``read_account_registry``, which the Codex source build also uses
    for its R8 decoration gate. That is the point — two written forms of one
    read could classify a failure differently and publish a decorated envelope
    beside a withheld combined figure. The reasoning for the catch is recorded
    at that function.

    This surface remains the resolver for CLAUDE, and for the Codex reuse and
    degrade branches where no build established a reading this tick. A Codex
    state this tick BUILT already carries the authoritative scope, and the
    caller reuses that rather than reading a second time.
    """
    return read_account_registry(stats_conn, provider).account_scope


def _tui_with_account_scope(
    state: SourceDashboardState, scope: dict[str, object] | None,
) -> SourceDashboardState:
    """Attach ``scope`` without breaking reuse-by-identity.

    ``reuse_coherent_source_state`` returns the EXACT prior object, and callers
    assert on that identity, so an unconditional ``dataclasses.replace`` would
    defeat reuse on every tick. Frozen mappings compare equal to plain dicts,
    so an unchanged count returns the prior object untouched.
    """
    if state.account_scope == scope:
        return state
    return dataclasses.replace(state, account_scope=scope)


_AGGREGATE_FOLD_FAILED = {"state": "failed", "code": "claude_fold_failed"}


@dataclass(frozen=True)
class _ClaudeAggregateCapture:
    optimized: object | None = None
    rows: tuple | None = None
    read_failed: bool = False
    #: #862 T9: the finished ``(payload, outcomes)`` the build's matching cut
    #: served from the read-model projections.
    projected: tuple | None = None


def _tui_capture_claude_aggregates(
    cache_conn,
    *,
    shared_start: dt.datetime,
    shared_end_exclusive: dt.datetime,
    now_utc: dt.datetime,
    display_tz_name: str | None,
    # NOT `legacy_project_labels`: that is the name of the public kernel
    # function this receives the RESULT of (`c.legacy_project_labels`), and a
    # parameter shadowing it inside a function that also calls it reads as a
    # recursive reference.
    legacy_labels: "dict[str, str] | None" = None,
    max_entry_id: "int | None" = None,
    entry_mutation_seq: "int | None" = None,
    generation: int = 0,
):
    """Capture the one-snapshot Claude inputs without folding them."""
    from zoneinfo import ZoneInfo

    c = _cctally()
    display_tz = ZoneInfo(display_tz_name) if display_tz_name else None
    dashboard_module = sys.modules["_cctally_dashboard"]
    cache_seams_unpatched = (
        c.build_project_aggregate_rows
        is dashboard_module.build_project_aggregate_rows
        and c.build_daily_aggregate_rows
        is dashboard_module.build_daily_aggregate_rows
    )
    if cache_seams_unpatched:
        try:
            projected = dashboard_module._rm_claude_range_aggregates(
                shared_start=shared_start,
                shared_end_exclusive=shared_end_exclusive,
                now_utc=now_utc, display_tz=display_tz,
                legacy_labels=legacy_labels, generation=generation)
        except Exception:
            _lib_log.get_logger("dashboard").error(
                "claude range aggregate projection failed", exc_info=True,
            )
        else:
            if projected is not _cctally_read_model_query.MISS:
                return _ClaudeAggregateCapture(projected=projected)
    if legacy_labels is not None and cache_seams_unpatched:
        _tui_note_cold_claude_fold()  # #1135 (§5.9)
        try:
            return _ClaudeAggregateCapture(
                optimized=c.capture_cached_claude_range_aggregates(
                    cache_conn,
                    shared_start=shared_start,
                    shared_end_exclusive=shared_end_exclusive,
                    display_tz=display_tz,
                    max_entry_id=max_entry_id,
                    entry_mutation_seq=entry_mutation_seq,
                    generation=generation,
                ),
            )
        except Exception:
            _lib_log.get_logger("dashboard").error(
                "claude range aggregate capture failed", exc_info=True,
            )
    try:
        rows = tuple(c.iter_shared_range_entries(
            cache_conn, start=shared_start,
            end_exclusive=shared_end_exclusive,
        ))
    except Exception:
        _lib_log.get_logger("dashboard").error(
            "claude shared-range candidate read failed", exc_info=True,
        )
        return _ClaudeAggregateCapture(read_failed=True)
    return _ClaudeAggregateCapture(rows=rows)


def _tui_build_claude_aggregates_from_capture(
    capture: _ClaudeAggregateCapture,
    *,
    now_utc: dt.datetime,
    display_tz_name: str | None,
    legacy_labels: "dict[str, str] | None" = None,
):
    """Build both All-only Claude legs after the cache pin closes.

    Returns ``(payload, outcomes)`` where ``payload`` holds the published rows
    for whichever legs succeeded and ``outcomes`` names each leg's state.

    The capture came from the caller's pinned connection beside the Codex read;
    this half consumes only that immutable carrier after rollback. Both legacy
    paths stay untouched: the attached-cache block continues to serve
    ``env.projects`` and the Group-A read continues to serve ``env.daily`` for
    the Claude tab.

    Each fold has its OWN error boundary, so one failure cannot take the bundle
    or the other leg down. A failure of the shared read itself fails both, since
    neither leg has rows. A failure is a typed withheld outcome rather than an
    escaped exception: today an exception inside this helper is caught by the
    outer handler, which publishes the prior bundle or none at all, so a
    cold-start fold failure could never become the outcome §3.7 promises.
    """
    c = _cctally()
    from zoneinfo import ZoneInfo
    display_tz = ZoneInfo(display_tz_name) if display_tz_name else None
    payload: dict[str, object] = {}
    outcomes: dict[str, object] = {
        "projects": {"state": "ok"}, "daily": {"state": "ok"},
    }
    if capture.read_failed:
        return {}, {
            "projects": dict(_AGGREGATE_FOLD_FAILED),
            "daily": dict(_AGGREGATE_FOLD_FAILED),
        }
    if capture.projected is not None:
        return capture.projected
    if capture.optimized is not None:
        try:
            return c.build_cached_claude_range_aggregates_from_capture(
                capture.optimized,
                now_utc=now_utc,
                display_tz=display_tz,
                legacy_labels=legacy_labels,
                tolerate_leg_failures=True,
            )
        except Exception:
            # No second cache generation is opened for a fallback after the
            # pin closes. A failed optimized fold is therefore withheld and
            # retried on the next authoritative build rather than rebuilt from
            # newer cache bytes under the old version.
            _lib_log.get_logger("dashboard").error(
                "claude range aggregate cache failed", exc_info=True,
            )
            return {}, {
                "projects": dict(_AGGREGATE_FOLD_FAILED),
                "daily": dict(_AGGREGATE_FOLD_FAILED),
            }
    rows = capture.rows or ()
    if capture.rows is None:
        return {}, {
            "projects": dict(_AGGREGATE_FOLD_FAILED),
            "daily": dict(_AGGREGATE_FOLD_FAILED),
        }
    prepared_daily_entries = None
    if legacy_labels is None:
        # No projects envelope was built this tick, so the routable population
        # is unknown. Publishing anyway would relabel every row from the
        # bounded population, mint different opaque keys, and hand them to a
        # drill-down that resolves against an envelope it rebuilds for itself
        # — the rows on screen and the rows the route can serve would be two
        # different populations, and nothing would say so. Withholding states
        # the failure instead, and `claude_fold_failed` also disqualifies the
        # bundle from idle reuse, so the next tick's envelope gets a chance.
        _lib_log.get_logger("dashboard").error(
            "claude range projects fold has no projects envelope",
        )
        outcomes["projects"] = dict(_AGGREGATE_FOLD_FAILED)
    else:
        candidate_daily_entries = []
        try:
            payload["projects"] = c.build_project_aggregate_rows(
                rows,
                legacy_labels=legacy_labels,
                prepared_daily_entries=candidate_daily_entries,
            )
            prepared_daily_entries = candidate_daily_entries
        except Exception:
            _lib_log.get_logger("dashboard").error(
                "claude range projects fold failed", exc_info=True,
            )
            outcomes["projects"] = dict(_AGGREGATE_FOLD_FAILED)
    try:
        payload["daily"] = [
            c.daily_panel_row_to_wire(row)
            for row in c.build_daily_aggregate_rows(
                rows,
                now_utc=now_utc,
                display_tz=display_tz,
                prepared_entries=prepared_daily_entries,
            )
        ]
    except Exception:
        _lib_log.get_logger("dashboard").error(
            "claude range daily fold failed", exc_info=True,
        )
        outcomes["daily"] = dict(_AGGREGATE_FOLD_FAILED)
    return payload, outcomes


def _tui_build_claude_aggregates(
    cache_conn,
    *,
    shared_start: dt.datetime,
    shared_end_exclusive: dt.datetime,
    now_utc: dt.datetime,
    display_tz_name: str | None,
    legacy_labels: "dict[str, str] | None" = None,
    max_entry_id: "int | None" = None,
    entry_mutation_seq: "int | None" = None,
    generation: int = 0,
):
    """Compatibility wrapper for callers that do not split the cache pin."""
    capture = _tui_capture_claude_aggregates(
        cache_conn,
        shared_start=shared_start,
        shared_end_exclusive=shared_end_exclusive,
        now_utc=now_utc,
        display_tz_name=display_tz_name,
        legacy_labels=legacy_labels,
        max_entry_id=max_entry_id,
        entry_mutation_seq=entry_mutation_seq,
        generation=generation,
    )
    return _tui_build_claude_aggregates_from_capture(
        capture,
        now_utc=now_utc,
        display_tz_name=display_tz_name,
        legacy_labels=legacy_labels,
    )


def _tui_claude_data_with_aggregates(
    claude_data: dict[str, object] | None,
    payload: dict[str, object],
    *,
    fallback: dict[str, object],
) -> dict[str, object]:
    """Attach the rows-only siblings without mutating the caller's dict.

    ``providers.claude.projects.aggregate`` and
    ``providers.claude.periods.daily_aggregate`` are rows and nothing else — no
    range, no outcome. Those live once, on the All source.
    """
    base = dict(claude_data) if claude_data is not None else dict(fallback)
    if "projects" in payload:
        projects = dict(base.get("projects") or {})
        projects["aggregate"] = {"rows": payload["projects"]}
        base["projects"] = projects
    if "daily" in payload:
        periods = dict(base.get("periods") or {})
        periods["daily_aggregate"] = {"rows": payload["daily"]}
        base["periods"] = periods
    return base


# #556 S5 §3.5 — the five dispositions, encoded on the wire. `status` published
# means CONFIGURED AND COMPUTED. Everything else is an optional sibling that is
# omitted when inapplicable, so the ordinary no-budget payload is byte-identical
# to what shipped before this session:
#
#   provider_budget_unset  no key at all (the default the client assumes)
#   account_budgets_only   `not_configured.disposition`
#   period_unresolved      `status_unavailable.code`
#   budget_compute_failed  `status_unavailable.code`
#
# The unavailable shape follows S1's `combined_unavailable` — {code, message,
# provider} — so one client reader handles both.
_CLAUDE_BUDGET_UNAVAILABLE_MESSAGES = {
    "period_unresolved": (
        "Claude's budget period could not be resolved, so no budget status "
        "is published."
    ),
    "budget_compute_failed": (
        "Claude's budget status could not be computed."
    ),
}


def _tui_claude_budget_period(claude_budget: "Mapping[str, object] | None") -> str:
    """The configured Claude budget period, defaulting to ``subscription-week``.

    One reader for the capability record and the published status, so the two
    can never name different periods.
    """
    config = claude_budget if isinstance(claude_budget, Mapping) else {}
    return str(config.get("period") or "subscription-week")


def _tui_claude_budget_window_identity(
    claude_budget: "Mapping[str, object] | None",
    *,
    now_utc: dt.datetime,
    display_tz_name: str | None,
    week_start_name: str,
) -> str:
    """The configured CALENDAR budget window's end, as a version fragment.

    #556 S5 Unit 1 review R5, kept as DEFENCE IN DEPTH — not a fix for a
    shipped user-visible defect. `claude_version` carries
    `_tui_claude_period_identity`, which reads the SUBSCRIPTION-WEEK bounds and
    therefore tracks that period's boundary and no other. On a `calendar-week`
    or `calendar-month` budget the fragment that already moved was S2's
    aggregate-range fragment, and that one moves at DISPLAY-TIMEZONE midnight:
    `resolve_shared_range` (`bin/_cctally_dashboard.py`) floors the earliest
    day to midnight in the resolved display zone, and production passes ONE
    resolved zone object to both legs — `_tui_build_snapshot` sets
    `source_display_tz_name` from `_build_display_tz` and hands the same object
    to `_tui_common_source_range_start`, while `_resolve_display_tz_obj` always
    returns a `ZoneInfo`. A `calendar-week` or `calendar-month` boundary falls
    at local midnight, so the aggregate fragment already moved with it.

    The Unit 2 review corrected the Unit 1 claim that this reproduced a
    production defect: the reproduction went red only because the test helper
    paired `display_tz_name="America/New_York"` with a UTC range start, which
    is a configuration production cannot construct. The fragment stays because
    it makes the budget window's own boundary the thing that invalidates the
    budget's own generation, rather than leaving that to a neighbouring
    fragment that happens to move at the same instant.

    Returns `""` for `subscription-week`, which `_tui_claude_period_identity`
    already covers from the same bounds, and for an unconfigured budget — so an
    install with no budget produces a byte-identical version string. Calendar
    resolution is PURE (no database), which is what lets it run before the reuse
    decision on every tick.

    A resolution failure contributes `""` rather than raising: the same failure
    reaches `_tui_claude_budget_domain`, which names `budget_compute_failed`.
    """
    config = claude_budget if isinstance(claude_budget, Mapping) else {}
    if config.get("weekly_usd") is None:
        return ""
    period = _tui_claude_budget_period(config)
    if period == "subscription-week":
        return ""
    try:
        window = _tui_claude_budget_window(
            None,
            period=period,
            now_utc=now_utc,
            display_tz_name=display_tz_name,
            week_start_name=week_start_name,
        )
    except Exception:
        return ""
    if window is None:
        return ""
    return window[1].isoformat()


def _tui_claude_budget_unavailable(
    code: str,
    *,
    budget_usd: float | None = None,
    period: str | None = None,
) -> dict[str, object]:
    """The `{code, message, provider}` sibling, plus what the user configured.

    #556 S5 Unit 2 review F5. §4.6 requires `period_unresolved` to render "the
    configured amount with the window named as unresolved", and the client had
    no amount to render: this payload carried the code, the message and the
    provider, so the block printed the bare code and nothing else. Both codes
    are reached ONLY from a configured budget, so both carry the configured
    amount and period; they are additive and omitted when the caller has
    nothing to state, which keeps every other consumer's shape unchanged.
    """
    payload: dict[str, object] = {
        "code": code,
        "message": _CLAUDE_BUDGET_UNAVAILABLE_MESSAGES[code],
        "provider": "claude",
    }
    if budget_usd is not None:
        try:
            payload["budget_usd"] = float(budget_usd)
        except (TypeError, ValueError):
            # The `budget_compute_failed` caller runs INSIDE the only exception
            # boundary the Claude build has, so a second raise here would take
            # the whole bundle down. Omitting the amount degrades this one line.
            pass
    if period is not None:
        payload["period"] = period
    return payload


def _tui_claude_budget_window(
    stats_conn,
    *,
    period: str,
    now_utc: dt.datetime,
    display_tz_name: str | None,
    week_start_name: str,
):
    """Resolve the Claude budget window, or ``None`` when it cannot be resolved.

    #556 S5 §3.1: the IMPURE resolvers stay here and are injected into the pure
    kernel. Subscription-week resolution reads ``weekly_usage_snapshots`` (and
    returns ``None`` before the first snapshot lands, which the CLI reports as
    ``status: "no_data"``); calendar resolution goes through the same DST-correct
    `_resolve_calendar_window` the Codex side already uses, including its
    per-instant `display.tz = local` path.
    """
    from zoneinfo import ZoneInfo

    c = _cctally()
    forecast = c._load_sibling("_cctally_forecast")
    if period == "subscription-week":
        window = forecast._resolve_current_budget_window(stats_conn, now_utc)
        if window is None:
            return None
        start_at, end_at = window
    else:
        tz = ZoneInfo(display_tz_name) if display_tz_name else None
        start_at, end_at = forecast._resolve_calendar_window(
            period, now_utc, {"collector": {"week_start": week_start_name}}, tz,
        )
    return (
        start_at.astimezone(dt.timezone.utc),
        end_at.astimezone(dt.timezone.utc),
    )


def _tui_claude_budget_cost_events(
    cache_conn, *, start_at: dt.datetime, end_at: dt.datetime,
) -> tuple[tuple[dt.datetime, float], ...]:
    """Freeze every configured-window Claude cost event for idle pace updates.

    #556 S5 §3.7: trailing-24h spend CANNOT be derived from the status
    aggregate — `_refresh_budget_status_clock` iterates individual events — so
    the same per-event carrier Codex keeps in server-private `clock_data` is
    built here for Claude. It runs on the caller's PINNED cache connection and
    reuses `iter_shared_range_entries` plus `_shared_range_row_to_usage_entry`,
    which route through the `claude_usage_dict` chokepoint and therefore price
    the 1-hour cache-write portion correctly (#195).
    """
    c = _cctally()
    rows = tuple(c.iter_shared_range_entries(
        cache_conn, start=start_at, end_exclusive=end_at,
    ))
    return _tui_claude_budget_events_from_rows(rows)


def _tui_claude_budget_events_from_rows(
    rows: "Iterable[tuple]",
) -> tuple[tuple[dt.datetime, float], ...]:
    """Price already-captured Claude rows without touching cache.db."""
    c = _cctally()
    events: list[tuple[dt.datetime, float]] = []
    for row in rows:
        entry = c._shared_range_row_to_usage_entry(row)
        timestamp = entry.timestamp
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            timestamp = timestamp.replace(tzinfo=dt.timezone.utc)
        events.append((
            timestamp.astimezone(dt.timezone.utc),
            c._calculate_entry_cost(
                entry.model, entry.usage, mode="auto", cost_usd=entry.cost_usd,
                request_at=entry.timestamp,
            ),
        ))
    return tuple(events)


@dataclass(frozen=True)
class _ClaudeBudgetCapture:
    config: object
    target: object
    period: str | None
    window: tuple[dt.datetime, dt.datetime] | None = None
    rows: tuple = ()
    immediate_overlay: object | None = None
    #: #862 T9: the projected spend (``budget_spend``) when the build had a
    #: matching cut; ``rows`` is then empty (the reclock reads projections).
    projected: object | None = None


def _tui_capture_claude_budget_domain(
    cache_conn,
    stats_conn,
    *,
    claude_budget: "Mapping[str, object] | None",
    now_utc: dt.datetime,
    display_tz_name: str | None,
    week_start_name: str,
) -> _ClaudeBudgetCapture:
    """Capture the configured budget window's raw rows under the cache pin."""
    config = claude_budget if isinstance(claude_budget, Mapping) else {}
    target = config.get("weekly_usd")
    if target is None:
        overlay = (
            {"not_configured": {"disposition": "account_budgets_only"}}
            if config.get("accounts") else {}
        )
        return _ClaudeBudgetCapture(
            config=config, target=target, period=None,
            immediate_overlay=overlay,
        )
    period = _tui_claude_budget_period(config)
    try:
        window = _tui_claude_budget_window(
            stats_conn,
            period=period,
            now_utc=now_utc,
            display_tz_name=display_tz_name,
            week_start_name=week_start_name,
        )
        if window is None:
            return _ClaudeBudgetCapture(
                config=config, target=target, period=period,
                immediate_overlay={
                    "status_unavailable": _tui_claude_budget_unavailable(
                        "period_unresolved", budget_usd=target, period=period),
                },
            )
        start_at, end_at = window
        # #862 T9: with the build's matching cut the spend comes from the
        # projections (`budget_spend`, exact, the same `fsum` node); only the
        # trailing 24 hours the idle reclock re-prices are read as rows.
        projected = _cctally_read_model_query.read_through(
            "claude", lambda cut: _cctally_read_model_query.budget_spend(
                cut, start_at, now_utc, rolling_24h=True, end=end_at))
        if projected is not _cctally_read_model_query.MISS:
            # No rows: the idle reclock re-reads the rolling spend from the
            # projections (`_ProjectedBudgetEvents`), not from events.
            return _ClaudeBudgetCapture(
                config=config, target=target, period=period,
                window=(start_at, end_at), projected=projected,
            )
        rows = tuple(_cctally().iter_shared_range_entries(
            cache_conn, start=start_at, end_exclusive=end_at,
        ))
        return _ClaudeBudgetCapture(
            config=config, target=target, period=period,
            window=(start_at, end_at), rows=rows,
        )
    except Exception:
        _lib_log.get_logger("dashboard").error(
            "claude budget inputs could not be captured", exc_info=True,
        )
        return _ClaudeBudgetCapture(
            config=config, target=target, period=period,
            immediate_overlay={
                "status_unavailable": _tui_claude_budget_unavailable(
                    "budget_compute_failed", budget_usd=target, period=period),
            },
        )


def _tui_build_claude_budget_domain_from_capture(
    capture: _ClaudeBudgetCapture,
    *,
    now_utc: dt.datetime,
) -> tuple[dict[str, object], tuple[tuple[dt.datetime, float], ...]]:
    """Price and interpret a captured Claude budget after rollback."""
    if capture.immediate_overlay is not None:
        return dict(capture.immediate_overlay), ()
    assert capture.window is not None and capture.period is not None
    config = capture.config
    target = capture.target
    period = capture.period
    start_at, end_at = capture.window
    try:
        c = _cctally()
        events = _tui_claude_budget_events_from_rows(capture.rows)
        recent_start = max(start_at, now_utc - dt.timedelta(hours=24))
        if capture.projected is not None:
            # Both nodes are `stable_sum`s today; the exact sum rounds once
            # with `fsum` semantics (its ValueError/OverflowError included).
            spent_usd = capture.projected.spent.value("fsum")
            recent_24h_usd = capture.projected.recent_24h.value("fsum")
        else:
            spent_usd = stable_sum(
                cost for timestamp, cost in events
                if start_at <= timestamp < now_utc
            )
            recent_24h_usd = stable_sum(
                cost for timestamp, cost in events
                if recent_start <= timestamp < now_utc
            )
        status = c.budget_status_payload(
            period=period,
            window_start_at=start_at,
            window_end_at=end_at,
            target_usd=target,
            spent_usd=spent_usd,
            recent_24h_usd=recent_24h_usd,
            now=now_utc,
            alert_thresholds=config["alert_thresholds"],
        )
    except Exception:
        _lib_log.get_logger("dashboard").error(
            "claude budget status could not be computed", exc_info=True,
        )
        return {
            "status_unavailable": _tui_claude_budget_unavailable(
                "budget_compute_failed", budget_usd=target, period=period),
        }, ()
    if capture.projected is not None:
        return {"status": status}, _ProjectedBudgetEvents()
    reclock_floor = now_utc - dt.timedelta(hours=24)
    retained = tuple(
        (timestamp, cost) for timestamp, cost in events
        if timestamp >= reclock_floor
    )
    return {"status": status}, retained


def _tui_claude_budget_domain(
    cache_conn,
    stats_conn,
    *,
    claude_budget: "Mapping[str, object] | None",
    now_utc: dt.datetime,
    display_tz_name: str | None,
    week_start_name: str,
) -> tuple[dict[str, object], tuple[tuple[dt.datetime, float], ...]]:
    """Return ``(budget_domain_overlay, cost_events)`` for the Claude provider.

    The status is VENDOR-WIDE (spec §3.4). A populated `budget.accounts` is NOT
    consumed to simulate per-account scoping: Claude publishes no
    `account_scopes` for such a map to describe, so an account-only
    configuration is its own disposition rather than a fabricated status.

    Every failure is caught HERE. The Claude build has no error boundary of its
    own — unlike the Codex build at `_tui_build_source_bundle`'s
    `source_build_failed` handler — so an escaping budget error would take the
    whole bundle down, not merely the provider.
    """
    capture = _tui_capture_claude_budget_domain(
        cache_conn,
        stats_conn,
        claude_budget=claude_budget,
        now_utc=now_utc,
        display_tz_name=display_tz_name,
        week_start_name=week_start_name,
    )
    return _tui_build_claude_budget_domain_from_capture(
        capture, now_utc=now_utc,
    )


def _tui_claude_data_with_budget(
    base: dict[str, object], overlay: dict[str, object],
) -> dict[str, object]:
    """Merge the budget overlay without mutating the caller's dict.

    An empty overlay returns the base unchanged, which is what keeps the
    `provider_budget_unset` payload byte-identical.
    """
    if not overlay:
        return base
    merged = dict(base)
    merged["budget"] = {**(merged.get("budget") or {}), **overlay}
    return merged


#: Process-local retry state for degraded (``partial``) source generations.
#:
#: #834 S2 (#830). ``reuse_coherent_source_state`` now refuses every
#: ``partial`` prior, which is the correct statement of reuse eligibility and
#: replaces the hand-maintained warning-code allowlist that used to refuse two
#: of them. That refusal makes a persistent structural cause pay for a full
#: rebuild on every tick, and ``_lib_source_retry`` is what bounds that cost:
#: it retains a REPEATED retainable cause under one non-extendable deadline
#: and refuses everything else outright, so an unclassified cause fails closed.
#:
#: The state is process-local publication state, in the same class as the
#: retained hero cohort: a fresh process starts with no continuity and must
#: rebuild. It is cleared whenever a tick runs with no prior bundle, which is
#: exactly that cold start.
_PARTIAL_RETRY_STATE = EMPTY_RETRY_STATE


def _tui_reset_partial_retry_state() -> None:
    """Drop every armed retry key. Called on a cold tick; used by tests."""
    global _PARTIAL_RETRY_STATE
    _PARTIAL_RETRY_STATE = EMPTY_RETRY_STATE


#: #888 S2 item 2 (spec §5.3): the one composite warning shape whose retry
#: cause is the metadata cause alone — a settled cycle-unavailable generation
#: that also carries rows without project metadata.
_CODEX_METADATA_SETTLED_WARNING_CODES = frozenset(
    ("codex_metadata_incomplete", "codex_cycle_unavailable"))


def _tui_codex_metadata_settled_holds(
    prior, *, codex_dependency, now_utc,
) -> bool:
    """Whether ``prior`` is the settled cycle-unavailable Codex generation
    whose only other cause is incomplete project metadata (#888 S2 item 2).

    Exactly the settled-cycle exception's conditions
    (`settled_codex_cycle_unavailable`, `_tui_codex_settled_cycle_holds`) —
    data present, fresh, a non-retryable carrier, no failed aggregate fold, a
    current dependency identity and provenance token, an unexpired decision
    deadline — except that the warnings are exactly
    ``{codex_metadata_incomplete, codex_cycle_unavailable}``. The cycle half
    has nothing left to retry, so the metadata half is the generation's whole
    retry cause. The published warnings and the singleton predicate are not
    touched: the predicate is asked about the same generation with its
    metadata warning set aside.
    """
    if not isinstance(prior, SourceDashboardState) or prior.source != "codex":
        return False
    if frozenset(
        warning.code for warning in prior.warnings
    ) != _CODEX_METADATA_SETTLED_WARNING_CODES:
        return False
    cycle_only = dataclasses.replace(prior, warnings=tuple(
        warning for warning in prior.warnings
        if warning.code != "codex_metadata_incomplete"))
    return _tui_codex_settled_cycle_holds(
        cycle_only, codex_dependency=codex_dependency, now_utc=now_utc)


def _tui_retain_refused_partial(
    prior, *, provider: str, now_utc, data_version: str,
    codex_dependency=None,
) -> bool:
    """Whether a refused ``partial`` prior may nonetheless be retained now.

    Consulted only where exact-version reuse already refused. The prior must
    still be the generation that reuse WOULD have returned but for its
    availability — same version, fresh, carrying data — because retaining a
    generation whose evidence has moved on would republish stale rows rather
    than throttle a repeat.

    The provider's armed key is dropped first when the prior is not partial,
    which is the tick after a healthy publish. A key left armed across a
    recovery would still be inside its deadline when the same cause returned,
    so the first partial after the recovery would be retained rather than
    rebuilt.
    """
    global _PARTIAL_RETRY_STATE
    if prior is None or prior.availability != "partial":
        _PARTIAL_RETRY_STATE = clear_partial_retry(
            _PARTIAL_RETRY_STATE, provider=provider,
        )
        return False
    # #846 §4.6. THE CARRIER DECIDES RETENTION, and it decides before the
    # warnings are consulted. This leg derived the retry cause from
    # `prior.warnings` alone, and a transient qualified-read failure publishes
    # the warning code `codex_metadata_incomplete`, which the retry kernel
    # normalizes to the retainable cause `metadata_incomplete` — so the second
    # tick retained the transient generation for up to `PARTIAL_RETRY_INTERVAL`
    # while the chip promised a retry that never came. No reuse or retention
    # gate may retain a retryable carrier.
    health = getattr(prior, "metadata_health", None)
    if isinstance(health, Mapping) and bool(health.get("retryable")):
        _PARTIAL_RETRY_STATE = clear_partial_retry(
            _PARTIAL_RETRY_STATE, provider=provider,
        )
        return False
    if (
        prior.freshness != "fresh"
        or prior.data is None
        or prior.data_version != data_version
    ):
        return False
    cause = tuple(prior.warnings)
    # #888 S2 item 2: the settled cycle-unavailable generation with
    # incomplete metadata retries on the metadata cause alone, so it is
    # retained under the ordinary `PARTIAL_RETRY_INTERVAL` key instead of
    # normalizing to a composite the allowlist refuses.
    if provider == "codex" and _tui_codex_metadata_settled_holds(
        prior, codex_dependency=codex_dependency, now_utc=now_utc,
    ):
        cause = ("codex_metadata_incomplete",)
    decision, _PARTIAL_RETRY_STATE = plan_partial_retry(
        _PARTIAL_RETRY_STATE,
        provider=provider,
        cause=cause,
        data_version=prior.data_version,
        now=now_utc,
    )
    return decision.action == "retain"


#: The server-only ``clock_data`` key carrying the Codex quota-dependency
#: identity a Codex generation was BUILT from (#857). Stamped only on a fresh
#: build, from the same pinned cache read as that build's capture; never
#: re-stamped on a reuse, degrade or retained-bundle path, because those publish
#: a generation an earlier tick read. The three handlers that retain the prior
#: bundle after an attempted rebuild and return normally withdraw it (``None``,
#: `_tui_withdraw_codex_quota_dependency`). Those withdrawals are per-site and
#: do NOT cover every way an attempt can end unpublished — a failure escalated
#: as stats corruption leaves before any handler runs, and a tick with no
#: dispatch key memoizes nothing to withdraw on. What closes that class
#: generically is the SECOND stamp, the accounting provenance token
#: (`_lib_snapshot_cache.CODEX_ACCOUNTING_PROVENANCE_KEY`,
#: `_tui_codex_accounting_provenance_current`): any capture that consumed
#: accounting moves the process's consumed token past every generation it did
#: not publish.
_CODEX_QUOTA_DEPENDENCY_KEY = "codex_quota_dependency"
#: #1108 V3: the server-only ``clock_data`` key a Codex generation carries the
#: read scope it was BUILT under in. It travels with the generation through
#: every reuse, degrade, retention and clock refresh, so a published bundle
#: always names its own scope, never the scope a later attempt certified.
_CODEX_ROOT_SCOPE_KEY = "codex_root_scope"
#: #862 FIX3b (§5.9, §1 F1.5): the server-only ``clock_data`` key a provider
#: generation carries when a legacy cold leg built it, that is, when its build
#: had no cut covering that provider (a process that does not project, a
#: provider still bootstrapping, F1.3's keep-plan retry, the cache-only
#: fallback). It travels with the generation through every reuse, degrade and
#: clock refresh. Once an owner build's cut covers the provider, such a
#: generation is rebuilt once instead of reused (`_tui_cold_leg_retires`): the
#: projected build retires the cold caches the reused generation kept pinned.
#:
#: #862 FIX5 (§1 F2.3, recheck P2): the mark follows the installed result's
#: provenance, not only the cut. A covering cut can decline the projected
#: Codex capture (a session identity missing from the population window, an
#: identity without a class row) and the build then folds the cold capture;
#: that generation carries a mark too, as ``{"declines": n, "retryAt": t}``
#: (`_tui_cold_leg_mark`). It is rebuilt at the first covered build at or
#: after ``retryAt``: the build right after the first decline, then backing
#: off from ``_TUI_COLD_LEG_RETRY_BASE_SECONDS`` to
#: ``_TUI_COLD_LEG_RETRY_MAX_SECONDS``, so a decline that persists over
#: unchanged inputs costs one cold rebuild per backoff step, never one per
#: build. A projected generation carries no mark.
_TUI_COLD_LEG_KEY = "cold_leg"
_TUI_COLD_LEG_RETRY_BASE_SECONDS = 30.0
_TUI_COLD_LEG_RETRY_MAX_SECONDS = 600.0


def _tui_cold_leg_mark(provider: str, clock_data=None, *,
                       prior=None) -> dict:
    """The ``clock_data`` fragment a generation this build constructs for
    ``provider`` carries (`_TUI_COLD_LEG_KEY`): ``True`` when the build's
    cut does not cover it; for Codex, the decline backoff when the cut
    covers it but the installed result (``clock_data``) is not the
    projected capture's (no ``_CODEX_BUDGET_PROJECTED_KEY``); else nothing.
    A covered Claude build reads the projections with no cold fallback, so
    its cut is its provenance. ``prior`` is the generation this one
    replaces, whose decline count a repeated decline continues."""
    query = _cctally_read_model_query
    if query.build_cut(provider) is None:
        return {_TUI_COLD_LEG_KEY: True}
    if (provider != "codex" or not isinstance(clock_data, Mapping)
            or clock_data.get(_CODEX_BUDGET_PROJECTED_KEY)):
        return {}
    previous = 0
    prior_data = getattr(prior, "clock_data", None)
    if isinstance(prior_data, Mapping):
        mark = prior_data.get(_TUI_COLD_LEG_KEY)
        if isinstance(mark, Mapping):
            previous = int(mark.get("declines") or 0)
    declines = previous + 1
    delay = (0.0 if declines == 1 else min(
        _TUI_COLD_LEG_RETRY_MAX_SECONDS,
        _TUI_COLD_LEG_RETRY_BASE_SECONDS * (2 ** (declines - 2))))
    return {_TUI_COLD_LEG_KEY: {"declines": declines,
                                "retryAt": time.time() + delay}}


def _tui_note_cold_claude_fold() -> None:
    """Record, before the cold range capture that fills the shared
    range-aggregate memo, an owner fold with no covering Claude cut in
    `_TUI_COLD_CLAUDE_OWED` (#1135, §5.9). A full build or an idle tick's
    bounded source adapter may run it, and the idle path never reaches
    `_tui_note_cold_claude_build`; recording it before the capture keeps the
    debt even when the fold raises after the memo is written. A capture
    under a covering cut (a projection that missed) refills by design and
    owes nothing, nor does a request route's."""
    global _TUI_COLD_CLAUDE_OWED
    query = _cctally_read_model_query
    if not query.in_route() and query.build_cut("claude") is None:
        _TUI_COLD_CLAUDE_OWED = True


#: #1135 (§5.9): whether an owner build whose cut did not cover Claude has
#: built the top-level Claude panels (a full build) or folded the Claude
#: source (a full build or an idle tick's bounded adapter) cold, filling the
#: session cache, the projects-envelope memos, the cache-report days or the
#: shared range-aggregate memo, since the last owner build whose cut covered
#: Claude retired them. Process state, like
#: the owners themselves and `_RM_COLD_CACHES_DROPPED`, so it holds even
#: for a build whose frame never reaches the dispatch memo (no dispatch
#: key). Only the owner thread builds, so no lock guards it.
_TUI_COLD_CLAUDE_OWED = False


def _tui_note_cold_claude_build(claude_frozen: bool) -> None:
    """Record, before a full build reads its top-level Claude panels and its
    Claude source leg, that it reads them cold (#1135, §5.9): its cut does
    not cover Claude and the panels are not frozen (§5.6), which read
    nothing. A request route's
    build serves only its request (§5.8) and owes nothing."""
    global _TUI_COLD_CLAUDE_OWED
    query = _cctally_read_model_query
    if (not claude_frozen and not query.in_route()
            and query.build_cut("claude") is None):
        _TUI_COLD_CLAUDE_OWED = True


def _tui_retire_cold_claude_owners() -> None:
    """Run the drop points of the Claude owners a cold full build filled,
    once they are owed (#1135, §5.9): the session cache, the
    projects-envelope memos, the cache-report days and the shared
    range-aggregate memo. A cold frame the dispatch memo holds is also
    retired through its cold-leg mark (`_tui_cold_leg_retires`); this covers
    one that never reached the memo, and each drop runs once
    (`_rm_drop_cold_cache`). Called after the
    build's cut handle ends, from `_tui_drop_retired_claude_owners`, so an
    owner build whose cut covers Claude retires them whether it idled over
    the panels or built them in full, and whatever each panel's own read
    met. Each owner is in-memory; dropping one only makes a later fallback
    with no matching cut start cold. Nothing published changes."""
    global _TUI_COLD_CLAUDE_OWED
    if not _TUI_COLD_CLAUDE_OWED:
        return
    sc = _cctally()._load_sibling("_lib_snapshot_cache")
    dashboard_module = sys.modules.get("_cctally_dashboard")
    if dashboard_module is not None:
        dashboard_module._rm_drop_cold_cache(
            "sessions", sc.reset_session_cache_state)
        dashboard_module._rm_drop_cold_cache(
            "projects", sc.reset_projects_env_state)
        memo = dashboard_module._CLAUDE_RANGE_AGGREGATE_MEMO
        dashboard_module._rm_drop_cold_cache(
            "range_aggregates", lambda: memo.__setitem__("state", None))
    # The cache-report days have no drop-once record; their projected branch
    # resets only over an overlapping window, so a cold window older than
    # the current one would otherwise stay.
    sc.reset_cache_report_state()
    _TUI_COLD_CLAUDE_OWED = False


def _tui_cold_leg_retires(provider: str, state) -> bool:
    """Whether this build rebuilds ``state``, a prior ``provider``
    generation a legacy cold leg built, instead of reusing or retaining it
    (#862 FIX3b, §5.9): the build's cut now covers ``provider``. Owner
    builds only; a request route's cut serves only that request (§5.8)."""
    if not isinstance(state, SourceDashboardState):
        return False
    clock_data = state.clock_data
    if not isinstance(clock_data, Mapping) or not clock_data.get(
            _TUI_COLD_LEG_KEY):
        return False
    query = _cctally_read_model_query
    if query.in_route() or query.build_cut(provider) is None:
        return False
    mark = clock_data.get(_TUI_COLD_LEG_KEY)
    if isinstance(mark, Mapping):
        # A covered decline (#862 FIX5): rebuilt once its backoff ends; a
        # retry time further out than the longest backoff (another clock)
        # is not trusted.
        try:
            wait = float(mark.get("retryAt") or 0.0) - time.time()
        except (TypeError, ValueError):
            return True
        return wait <= 0 or wait > _TUI_COLD_LEG_RETRY_MAX_SECONDS
    return True


def _tui_cache_file_before_open() -> "tuple[int, int] | None":
    """The cache file a tick is about to open, observed BEFORE it opens (#857).

    ``(st_dev, st_ino)`` of the configured cache path, or ``None`` when it
    cannot be stat'ed — an absent file included. Taken immediately before the
    tick's cache handle is opened; it is the ``opened_file`` that
    `_tui_read_codex_quota_dependency` binds the identity read on that handle
    to, and ``None`` binds nothing. Inside a build's open cut handle it is
    the file that handle bound to (#862 §5.5 amendment 5a), which every
    cache read of the build reads.
    """
    handle = _cctally_read_model_query.build_handle()
    if handle is not None:
        return handle.file
    try:
        return _cctally()._load_sibling(
            "_lib_snapshot_cache"
        ).codex_cache_file_identity(_cctally_core.CACHE_DB_PATH)
    except Exception:  # noqa: BLE001 — an unobserved file binds nothing
        return None


#: #888 S2 §5.5: the sites an outer refresh tick reads the #857 identity at,
#: in the order a warning names the first qualifying one.
_TUI_QUOTA_IDENTITY_SITES = ("dispatch", "build", "release")
_TUI_QUOTA_IDENTITY_TICK: "contextvars.ContextVar[dict | None]" = (
    contextvars.ContextVar("_TUI_QUOTA_IDENTITY_TICK", default=None))


class _TuiQuotaIdentityDiagnostics:
    """One warning per unreadable-identity episode (#888 S2 §5.5).

    A persistently unreadable #857 identity makes every tick rebuild Codex,
    and nothing said why. The latch aggregates the identity reads of one
    OUTER refresh tick (`begin_tick` / `end_tick`, nested brackets counting
    once) per site: a site is failed when any read exercised there returned
    unreadable, ok when it read and never failed, and skipped when no read
    was exercised. A tick counts only when ``eligible`` (its dispatch
    signature was readable; otherwise `capture_failure` already recorded it).
    Each site's streak goes up by one per counted failed tick, resets on ok
    and holds on skipped. At most one episode is open per process: it opens,
    logging exactly one warning naming the first site whose streak reached 2
    (dispatch, build, release) and that site's reason category, and closes
    only when every streak is zero. A read with no tick open is ignored.

    The tick record is per thread context, so a request thread's read never
    lands in the sync thread's tick; the streaks and the episode are
    process-wide under a lock. Nothing here delays or skips a rebuild.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reset()

    def _reset(self) -> None:
        with self._lock:
            self._streaks = dict.fromkeys(_TUI_QUOTA_IDENTITY_SITES, 0)
            self._reasons: dict = {}
            self._open = False

    def begin_tick(self) -> None:
        record = _TUI_QUOTA_IDENTITY_TICK.get()
        if record is not None:
            record["depth"] += 1
            return
        _TUI_QUOTA_IDENTITY_TICK.set(
            {"depth": 1, "sites": {}, "signature_readable": False})

    def note(self, site: str, reason: "str | None") -> None:
        """Record one read at ``site``: ``reason`` is the unreadable
        category, ``None`` a successful read. Ignored outside a tick."""
        record = _TUI_QUOTA_IDENTITY_TICK.get()
        if record is None or site not in _TUI_QUOTA_IDENTITY_SITES:
            return
        sites = record["sites"]
        if reason is None:
            sites.setdefault(site, None)
        elif sites.get(site) is None:
            sites[site] = str(reason)

    def note_signature_readable(self) -> None:
        """The tick's dispatch signature was read (its eligibility)."""
        record = _TUI_QUOTA_IDENTITY_TICK.get()
        if record is not None:
            record["signature_readable"] = True

    def signature_readable(self) -> bool:
        record = _TUI_QUOTA_IDENTITY_TICK.get()
        return bool(record is not None and record["signature_readable"])

    def end_tick(self, *, eligible: bool) -> None:
        record = _TUI_QUOTA_IDENTITY_TICK.get()
        if record is None:
            return
        record["depth"] -= 1
        if record["depth"] > 0:
            return
        _TUI_QUOTA_IDENTITY_TICK.set(None)
        if not eligible:
            return
        warning = None
        with self._lock:
            for site, reason in record["sites"].items():
                if reason is None:
                    self._streaks[site] = 0
                    self._reasons.pop(site, None)
                else:
                    self._streaks[site] += 1
                    self._reasons[site] = reason
            if not self._open:
                for site in _TUI_QUOTA_IDENTITY_SITES:
                    if self._streaks[site] >= 2:
                        self._open = True
                        warning = (site, self._reasons.get(site, "exception"))
                        break
            elif not any(self._streaks.values()):
                self._open = False
        if warning is not None:
            _lib_log.get_logger("dashboard").warning(
                "dashboard: Codex quota-dependency identity unreadable at "
                "the %s check on 2 consecutive checks there (%s); Codex data "
                "cannot be confirmed current until it reads again. Not logged "
                "again until it recovers.", *warning)


_TUI_QUOTA_IDENTITY_DIAGNOSTICS = _TuiQuotaIdentityDiagnostics()


def _tui_reset_quota_identity_diagnostics_for_tests() -> None:
    """Close any episode and clear every streak and this context's tick."""
    _TUI_QUOTA_IDENTITY_DIAGNOSTICS._reset()
    _TUI_QUOTA_IDENTITY_TICK.set(None)


def _tui_read_codex_quota_dependency(
    conn, *, opened_file, site: "str | None" = None,
) -> "tuple | None":
    """Read the #857 identity on ``conn``; any failure is "no identity".

    ``opened_file`` is `_tui_cache_file_before_open`'s observation, taken
    before ``conn`` was opened, and the identity is bound to it STRICTLY
    (`codex_quota_dependency_identity`): it exists only when the file ``conn``
    reports after the identity's last read is the file observed before the
    open. A failed or missing pre-open observation, a replacement inside that
    bracket, and a handle opened on any other file all read as ``None`` —
    "rebuild" — never as a late bracket that begins after the open.

    ``site`` (#888 S2 §5.5) names the check for the unreadable-identity
    latch: the kernel's typed reason, or ``exception`` when this wrapper
    turned a raise (or a reasonless ``None``) into ``None``.
    """
    reasons: list = []
    try:
        identity = _cctally()._load_sibling(
            "_lib_snapshot_cache"
        ).codex_quota_dependency_identity(
            conn, opened_file=opened_file, diagnostic=reasons.append)
    except Exception:  # noqa: BLE001 — no identity means rebuild, never a crash
        identity = None
        reasons = ["exception"]
    if site is not None:
        _TUI_QUOTA_IDENTITY_DIAGNOSTICS.note(
            site,
            None if identity is not None
            else (reasons[0] if reasons else "exception"))
    return identity


def _tui_withdraw_codex_quota_dependency(bundle):
    """``bundle`` with its Codex generation's identity stamp withdrawn (#857).

    For a PRIOR bundle a tick republishes after its own rebuild attempt was
    abandoned. Three sites withdraw: the full path's source build raised
    (`_tui_retain_failed_source_bundle`, always); a build completed but lost
    the stats generation race and returned the prior bundle instead of its own;
    or the idle path's bounded source adapter raised and
    `_tui_build_idle_snapshot` kept ``prior.source_bundle``. The last two
    withdraw only when that build SCHEDULED the Codex pass — a superset of
    running it, since a pass that fails before consuming anything counts too,
    which over-withdraws safely. In every case the retained generation was not
    re-validated against what this tick read, and the attempt may already have
    consumed evidence the NEXT tick needs to see as moved: the Codex pass
    publishes the process accounting cache before the post-build
    reconciliation, which can raise as well as lose the race, so accounting
    that moved in place (window-spend adoption stamps ``account_key`` without
    moving ``MAX(id)``, the physical sequence or the quota identity) no longer
    reads as pending, and the Codex version cannot see it. The idle adapter is
    no exception for running under an unchanged key: it reads the cache on its
    OWN snapshot, opened after the dispatch read, so accounting that commits
    between the two is pending to the adapter and absent from the key. The
    stamp is what admits a Codex generation to the idle gate — ordinary and
    settled alike — and to exact-version reuse
    (`_tui_codex_dependency_current`), so leaving it would let the next tick
    republish the old generation for as long as nothing else moves. Withdrawn,
    the next tick rebuilds Codex once, whichever path it takes. Nothing
    published changes; ``clock_data`` never reaches the wire.

    These withdrawals are belt-and-braces now, not the closure. They run only
    in a handler that returns normally, so they cannot reach a failure that
    escalates as stats corruption before the handler's withdrawal, or a tick
    with no dispatch key, whose retained bundle nothing memoizes. The
    accounting provenance token covers every such site at once
    (`_tui_codex_accounting_provenance_current`): the capture that consumed
    moved the consumed token past the retained generation's stamp.

    A raced build or failed idle adapter that reused or degraded Codex
    scheduled no pass, consumed nothing, and keeps the stamp. That is safe:
    accounting that moved is still pending, and an accounting commit moves the
    dispatch key, so the next tick takes the full path and rebuilds Codex. A
    race moves the next key in any case, because every stats leg its check
    compares is also a dispatch signature leg; after a failed idle adapter with
    nothing committed, the retained generation is exactly as current as it was.
    """
    if not isinstance(bundle, SourceDashboardBundle):
        return bundle
    codex = bundle.sources.get("codex")
    if (
        not isinstance(codex, SourceDashboardState)
        or not isinstance(codex.clock_data, Mapping)
        or codex.clock_data.get(_CODEX_QUOTA_DEPENDENCY_KEY) is None
    ):
        return bundle
    withdrawn = dataclasses.replace(codex, clock_data={
        **codex.clock_data, _CODEX_QUOTA_DEPENDENCY_KEY: None,
    })
    return dataclasses.replace(
        bundle, sources={**bundle.sources, "codex": withdrawn},
    )


def _tui_retain_failed_source_bundle(prior_bundle, *, dispatch_key):
    """The bundle a full tick publishes when its source build FAILED (#857).

    The prior bundle, retained whole as before. When this tick also memoizes
    the snapshot under its new ``dispatch_key``, the retained Codex generation
    loses its identity stamp (`_tui_withdraw_codex_quota_dependency`): dispatch
    movement guaranteed this tick an ATTEMPTED rebuild, not a successful one,
    and the next tick must not read an unchanged key as proof that the retained
    generation is current. With no key, nothing is memoized — the dispatch memo
    keeps the snapshot the prior bundle was validated under — so the retained
    object is returned untouched; if the failed build consumed accounting, that
    memoized generation is refused anyway, by its accounting provenance token
    (`_tui_codex_accounting_provenance_current`).
    """
    if dispatch_key is None:
        return prior_bundle
    return _tui_withdraw_codex_quota_dependency(prior_bundle)


_TUI_BOTH_PROVIDERS_RETAINED = frozenset(("claude", "codex"))


def _tui_idle_failure_retention(attempt, prior_retained_failure):
    """The retention outcome of a failed idle adapter (#888 S2 §5.1): both
    providers retained; the marker survives, and is set when the attempt
    scheduled the Codex pass (it may have consumed accounting the kept
    bundle never saw). One that reused Codex consumed nothing, and the kept
    bundle is exactly as current as before, so it sets nothing."""
    return (bool(prior_retained_failure or attempt.get("codex_pass")),
            _TUI_BOTH_PROVIDERS_RETAINED)


def _tui_source_attempt_retention(
    attempt, *, tail_failed, tail_keyed=False, bundle_kept=True,
    prior_retained_failure=False,
):
    """``(retained_failure, retained_providers)`` for the frame one source
    attempt publishes (#888 S2 §5.1, §5.2).

    * A validated attempt (`_tui_build_source_bundle` returned its own
      bundle) clears the marker and retains exactly the providers it served
      from the prior generation (degraded, or a partial kept by throttling).
    * A failed attempt (``tail_failed``) is a whole-bundle fallback: both
      providers are retained, with or without a key, and with no bundle at
      all (a dashboard attempt that built nothing never installs Claude
      through the panel-only exception). It sets the marker only when it is
      keyed and kept a prior bundle: that bundle is then memoized under a
      key it was not built for. A keyless failure memoizes nothing.
    * Any other return (the post-validation fallback that handed back the
      prior bundle) retains both and carries ``prior_retained_failure``: the
      bundle it kept is the one the marker describes.
    """
    if tail_failed:
        return (bool(tail_keyed and bundle_kept),
                _TUI_BOTH_PROVIDERS_RETAINED)
    if attempt.get("validated"):
        return False, frozenset(attempt.get("retained_providers", ()))
    return bool(prior_retained_failure), _TUI_BOTH_PROVIDERS_RETAINED


def _tui_codex_accounting_provenance_current(state) -> bool:
    """Whether ``state`` names the accounting population last consumed (#857).

    ``state``'s stamped accounting provenance token — the one its build's
    capture returned — must equal the token of the population the process
    accounting cache most recently consumed
    (`_lib_snapshot_cache.codex_accounting_consumed_provenance`). That closes
    unpublished consumption as a CLASS: a capture that consumed pending
    accounting (a ledger advance, a revealed row, a reconstruction) mints a new
    token, so a build that then failed to publish what it built — a raise, a
    lost race, a corruption escalation and its heal retry, a tick with no
    dispatch key — leaves every retained generation behind the consumed token,
    whatever the failure site. The consumed token lives outside the evictable
    accounting state, so snapshot memory enforcement alone never refuses a
    published generation. A missing stamp (a bypassing build, a hand-built
    prior) and a process that has consumed nothing yet are not current. The
    comparison is an in-memory read, O(1) per tick.
    """
    if not isinstance(state, SourceDashboardState):
        return False
    # A `sys.modules` hit in every load context: `_cctally_dashboard_sources`,
    # imported at this module's top, imports it at ITS top, and its captures
    # are what write the token. Deliberately not `_cctally()._load_sibling`,
    # so the idle gate needs no `cctally` module to answer.
    import _lib_snapshot_cache as sc
    consumed = sc.codex_accounting_consumed_provenance()
    if consumed is None:
        return False
    clock_data = state.clock_data
    return isinstance(clock_data, Mapping) and clock_data.get(
        sc.CODEX_ACCOUNTING_PROVENANCE_KEY) == consumed


def _tui_codex_dependency_current(state, *, codex_dependency) -> bool:
    """Whether ``state`` was built from exactly the inputs current this tick.

    #857. The one comparison behind every Codex admission that skips a
    rebuild: the idle gate, for EVERY availability (the settled exception and
    an ordinary ``ok``/``empty`` generation alike), the settled active-path
    exception and ordinary exact-version reuse. Two provenance legs, both
    required: the quota-dependency identity read this tick, and the accounting
    provenance token of the population the process last consumed
    (`_tui_codex_accounting_provenance_current`). An unavailable identity on
    either side — none read now, none stamped, or a stamp withdrawn after an
    abandoned rebuild — or a token behind the consumed one is not current, so
    a generation carrying one is rebuilt once and, once its fresh stamps
    match, idles again.
    """
    if codex_dependency is None or not isinstance(state, SourceDashboardState):
        return False
    clock_data = state.clock_data
    return (
        isinstance(clock_data, Mapping)
        and clock_data.get(_CODEX_QUOTA_DEPENDENCY_KEY) == codex_dependency
        and _tui_codex_accounting_provenance_current(state)
    )


def _tui_codex_settled_cycle_holds(
    state, *, codex_dependency, now_utc: dt.datetime,
) -> bool:
    """Whether a settled cycle-unavailable Codex generation is still current.

    #857. ``settled_codex_cycle_unavailable`` states the shape; this adds the
    facts only the tick holds. Its provenance must be current
    (`_tui_codex_dependency_current`): the identity the generation was built
    from equals the one read now — an unavailable identity on either side
    fails — and its accounting provenance token is the one the process last
    consumed; and its decision deadline must not have passed, since cycle
    resolution is time-dependent on frozen evidence and the deadline is the
    first instant it could resolve differently. Each caller adds its own path's
    conditions.
    """
    if not settled_codex_cycle_unavailable(state):
        return False
    if not _tui_codex_dependency_current(
        state, codex_dependency=codex_dependency,
    ):
        return False
    return not codex_decision_deadline_passed(state, now_utc)


def _tui_note_codex_regime(value: str) -> None:
    """Stamp the REALISED Codex source-leg decision on the open tick (§1.5).

    Read from what the leg actually did, not from ``CodexIngestStats.
    rows_changed``. ``_write_codex_file_batch`` can leave ``rows_changed == 0``
    while unconditionally advancing ``codex_physical_mutation_seq`` after a
    quota, thread, root, cursor or metadata write; that sequence reaches
    ``codex_version`` through ``compute_signature``, ``reuse_coherent_source_
    state`` requires exact version equality, and the mismatch therefore drives
    a genuinely expensive Codex rebuild that ``rows_changed`` would stamp as
    idle. The repository already reached this conclusion for the #313 F4
    reconcile gate, in two comments in ``bin/_cctally_cache.py``.

    Aggregated over the refresh by ``TickContext.set_codex_regime``: several
    builds can run inside one refresh and disagree, and last-write
    classification would move an expensive tick into the idle population.
    """
    tick = _tick_stats.current()
    if tick is not None:
        tick.set_codex_regime(value)


def _tui_build_source_bundle(
    *,
    stats_conn,
    now_utc: dt.datetime,
    display_tz_name: str | None,
    codex_ingest_contended: bool,
    codex_ingest_failed: bool = False,
    claude_ingest_contended: bool = False,
    claude_ingest_failed: bool = False,
    claude_cost_usd: float,
    claude_total_tokens: int,
    claude_data: dict[str, object] | None = None,
    common_range_start: dt.datetime | None = None,
    projects_envelope: dict | None = None,
    prior_bundle: SourceDashboardBundle | None = None,
    raw_config: dict[str, object] | None = None,
    attempt: dict[str, bool] | None = None,
    evidence_eligible_at: dt.datetime | None = None,
    claude_input_identity,
    codex_speed: str | None = None,
    codex_root_scope=None,
    codex_scope_evidence=None,
    frozen_sources=None,
    claude_failed_legs: "tuple[str, ...]" = (),
    claude_read_failures: "tuple[str, ...]" = (),
    claude_block_anchors: "tuple | None" = None,
) -> SourceDashboardBundle:
    """Build one frozen source bundle after the dashboard's coordinated ingest.

    ``claude_failed_legs`` (#1156 spec §5.5): the Claude-projection legs
    whose panels ``claude_data`` misses because their read failed. A
    non-empty value enters ``claude_version`` as the `:f` suffix, so the
    state constructed from those inputs is never reused by exact version
    once they recover. ``attempt["claude_constructed"]`` is set True only
    when the Claude state of the bundle returned normally was constructed
    in this call (never on reuse, retention, degradation or postvalidation's
    retained return).

    ``claude_read_failures`` (#1179 spec §5.4): the panel reads missing from
    ``claude_data``. The constructed Claude state carries them, and a prior
    state is reused or retained only when it carries the same ones: the
    legs above cannot tell a recovered card from an account child that
    still fails the same leg.

    ``claude_block_anchors`` (#1168): the 5h anchors the Blocks rows of
    ``claude_data`` were grouped with. The Claude state constructed here
    carries them (``_CLAUDE_BLOCK_ANCHORS_KEY``).

    ``frozen_sources`` (#862 T11, §5.6): the providers this build serves
    frozen because their base rows are being refilled, each with its last
    coherent state (or an unavailable one). Their states are not built from
    the store; the build's end (`_cctally_read_model_serving.finish`)
    installs them with their original stamps.

    ``codex_root_scope`` (#1108 spec §3.2) is the tick's resolved current-root
    read scope: it reaches ``DashboardReadContext`` and its identity enters
    ``codex_version`` (only when set, so other stores keep their bytes).
    With ``codex_scope_evidence`` (the resolution's evidence), a non-``None``
    scope is first re-checked against the no-lag gate on this build's own
    pinned cache read; when a current copy now lags, Codex is built under no
    scope. The scope actually APPLIED is reported as
    ``attempt["codex_root_scope_applied"]`` and stamped on the Codex
    generation this build constructs (``_CODEX_ROOT_SCOPE_KEY``). The caller
    records the RETURNED bundle's scope (``_tui_published_codex_root_scope``)
    in the snapshot and its dispatch key: a bundle retained across a lost
    race keeps the scope it was built under.

    ``claude_input_identity`` (#1050 spec 4.5 items 3-5), REQUIRED with no
    default, is ``(SnapshotSignature, ContentRevision)``: the dispatch read
    under which the supplied Claude inputs (``claude_data``,
    ``projects_envelope``, the cost and token totals) were assembled — this
    tick's dispatch read on the full path, the idle tick's on the bounded
    adapter. An identity certifies only data read after it, so every
    signature-derived `claude_version` leg comes from it, never from this
    builder's own later start read. Movement against it alone never rejects
    the build (spec 4.5 item 5, revision 6): only the start-read-to-post-build
    bracket does. ``None`` (no dispatch identity could be
    read this tick) certifies under the start read with a fresh nonce leg,
    so that source is never reused by exact version.

    ``codex_speed`` (#1050 spec 4.7) is the Codex pricing selector this
    tick captured beside its dispatch read (`_tui_resolve_codex_speed`), the
    fifth element of the dispatch key: Codex construction, ``codex_version``
    and every Codex cycle stamp use that one value rather than resolving the
    selector again. ``None`` (a direct caller) resolves it here.

    ``evidence_eligible_at`` (#836, spec 5.7 item 2) is the build's
    `DataSnapshot.evidence_eligible_at`; it enters the Claude version only
    when set.

    This helper is reachable only from ``precompute_envelope=True``.  It opens
    a fresh cache handle after the ingest handle has closed, then performs
    read-only provider adaptation with no implicit sync or rollout fallback.

    ``attempt`` (#857), when given, gets ``attempt["codex_pass"] = True`` as
    soon as this build schedules the Codex pass, so a caller that retains the
    prior bundle after this build RAISED knows whether the attempt may have
    consumed pending accounting (`_tui_withdraw_codex_quota_dependency`).
    """
    global _PARTIAL_RETRY_STATE
    c = _cctally()
    # #857: observed BEFORE the handle opens, so the Codex quota-dependency
    # identity below is bound to the file this handle actually reads. Strict:
    # an unobserved file stamps no identity (the next tick rebuilds Codex once).
    cache_file_before_open = _tui_cache_file_before_open()
    with _perf.phase("source.store_open"):
        cache_conn = _tui_open_source_read()
    cache_read_tx = False
    pin_started_ns: "int | None" = None
    codex_scope_cm = None
    codex_path_scope_value = None
    codex_capture = None

    def _record_cache_pin() -> None:
        """Stamp the elapsed hold exactly once, on whichever path ends it.

        Called immediately before BOTH rollbacks — the normal one after the
        bundle is composed, and the `finally` one that runs when the build
        raises. A build that crashed still held the pin for however long it
        ran, and omitting that would bias the published figure toward the
        cheap ticks. `pin_started_ns` is cleared here so the second call on
        the exception path, where both rollbacks are reachable, is a no-op.
        """
        nonlocal pin_started_ns
        if pin_started_ns is None:
            return
        elapsed = time.monotonic_ns() - pin_started_ns
        pin_started_ns = None
        tick = _tick_stats.current()
        if tick is not None:
            tick.mark_cache_pin(elapsed)

    try:
        # Keep cache.db on one stable snapshot, but leave stats.db in
        # statement-scoped autocommit.  A dashboard source build can spend
        # seconds folding provider rows; holding one stats read transaction
        # across that CPU work pins every intervening WAL frame and defeats
        # SQLite's default 1,000-page autocheckpoint (#393).  The before/after
        # composite signature below is already the cross-database consistency
        # gate: any stats generation movement rejects this build, so a long
        # stats snapshot buys no correctness and creates unbounded WAL growth.
        # #787 / #861 AD21: a query session's own transaction is this pin
        # (the cache-backed capture is one existing read unit); it ends at
        # the same rollback, so the reads after it observe new commits.
        session_pin = getattr(cache_conn, "query_session_snapshot", False)
        session = getattr(cache_conn, "session", None)
        deferred_export = (session is not None
                           and not session.readiness["primary"].readable)
        if deferred_export:
            # A deferred 050 permits a fresh capture only.
            prior_bundle = None
        if session_pin or not cache_conn.in_transaction:
            if not session_pin:
                cache_conn.execute("BEGIN")
            cache_read_tx = True
            # #583 S5 §2.4 / acceptance criterion 16: the hold is stamped at
            # the BEGIN and ROLLBACK boundaries themselves. This function's
            # cumulative duration also counts the work before BEGIN and after
            # ROLLBACK, so it is an upper bound on the hold rather than the
            # hold, and no document may quote it as one.
            pin_started_ns = time.monotonic_ns()
        # #1108 spec §3.2 step 2a: bind the gate to the snapshot this build
        # publishes. A cursor that moved between the owner's resolution and
        # this pin can make a current copy lag a retired one; withholding the
        # retired root would then hide its progress, so the build reads under
        # no scope. An unreadable check withholds nothing either.
        if codex_root_scope is not None and codex_scope_evidence is not None:
            try:
                # #862 §5.4: inside a build whose cut covers Codex the
                # verdict reads the retired cursors and the pending
                # rollouts' own cursors on this pinned snapshot, never every
                # configured cursor; otherwise the cold gate.
                _rmq = c._load_sibling("_cctally_read_model_query")
                lags = _rmq.read_through(
                    "codex", lambda cut: _rmq.read_scope_verdicts(
                        cut, codex_scope_evidence, conn=cache_conn).lags)
                if lags is _rmq.MISS:
                    lags = c._load_sibling(
                        "_cctally_cache").codex_read_scope_lags(
                            cache_conn, codex_scope_evidence)
                if lags:
                    codex_root_scope = None
            except sqlite3.Error:
                codex_root_scope = None
        if attempt is not None:
            attempt["codex_root_scope_applied"] = codex_root_scope
        if common_range_start is None:
            # Resolved through the SAME helper the callers use, with no daily
            # panel. A bare `now_utc - 30 days` here is a microsecond-precise
            # instant that advances on every tick, and the resolved start is
            # folded into both providers' version material at exactly the
            # granularity `compose_all_aggregates` compares it — so a start
            # that moves within a display day makes an unchanged provider's
            # retained carrier disagree with a rebuilt one's, and both
            # aggregates are then withheld as `retained_range_mismatch`
            # permanently. Both production callers pass a resolved start, so
            # this is the last producer that could reintroduce that shape.
            #
            # The zone lookup is guarded because this branch exists to be a
            # SAFE fallback. An unresolvable `display_tz_name` raising out of
            # it would take down the whole source build over the one path whose
            # purpose is to keep going, so an unusable name degrades to UTC —
            # which is what `resolve_shared_range` already does for `None`.
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            _fallback_tz = None
            if display_tz_name:
                try:
                    _fallback_tz = ZoneInfo(display_tz_name)
                except (ZoneInfoNotFoundError, ValueError, OSError):
                    _fallback_tz = None
            common_range_start, _fallback_end = c.resolve_shared_range(
                None,
                now_utc=now_utc,
                display_tz=_fallback_tz,
            )
        if common_range_start.tzinfo is None or common_range_start.utcoffset() is None:
            raise ValueError("common_range_start must be timezone-aware")
        common_range_start = common_range_start.astimezone(dt.timezone.utc)
        # #556 S2 §3.2: ONE interval, resolved once and passed immutably to
        # both Claude folds and to the Codex read. The exclusive upper bound is
        # what the Codex projects read already applies, so the Codex tab stays
        # byte-stable. The PUBLISHED `end_at` is `now_utc` itself.
        shared_end_exclusive = now_utc.astimezone(
            dt.timezone.utc,
        ) + dt.timedelta(microseconds=1)
        published_range = aggregate_range(
            common_range_start.isoformat(),
            now_utc.astimezone(dt.timezone.utc).isoformat(),
        )
        semantics = resolve_dashboard_source_semantics(
            raw_config if raw_config is not None else c.load_config(),
            display_tz_name=display_tz_name,
            speed=codex_speed,
        )
        # `codex_stats_digest`'s relation table reads `quota_projection_state`
        # and `quota_window_blocks` from a pure kernel that may not import
        # `_cctally_quota`, so its callers gate it (#496 S5b section 4.7).
        #
        # This ONE call covers the second `codex_stats_digest` below as well,
        # and the reason is not that the gate is a property of the connection:
        # this connection's statement-scoped autocommit reads may see mixed
        # generations, which is exactly what `stats_generation_moved` exists to
        # catch, so the post-build read CAN see a generation this gate never
        # checked. It is safe because that digest is never rendered — it is only
        # compared against this one. A generation carrying an incomplete
        # projection produces a different digest, `stats_generation_moved` is
        # then true, and the build returns the prior bundle or raises. An EQUAL
        # digest means the relations did not move, so the post-build read saw
        # the generation this gate did check.
        from _cctally_quota import assert_projection_readable
        assert_projection_readable(stats_conn)
        stats_digest = codex_stats_digest(stats_conn)
        # #556 S3 §2.9: the Claude alert relations. Nothing else in the
        # signature moves when a Claude alert fires or is armed, so without
        # this the idle path can keep serving a prior bundle that predates the
        # alert.
        claude_digest = claude_stats_digest(stats_conn)
        # #341 finding 9: the account registry/active-identity digest. Empty for
        # every <=1-account install (byte-neutral — appended only when non-empty),
        # so single-account source versions stay byte-identical to today; a
        # multi-account switch flips it -> the source rebuilds (re-resolving the
        # `active` marker). Folded into BOTH providers' versions: a switch is a
        # rare event and a rebuild is safe, so per-provider narrowing is not worth
        # the split.
        accounts_digest = accounts_identity_digest(stats_conn)
        # #836 spec 5.7 item 1: the Claude weekly rejection state; "" (and so
        # byte-neutral) on a store with nothing retired or unavailable.
        retired_digest = claude_weekly_retired_digest(stats_conn)
        with _perf.phase("source.signature"):
            signature = c.compute_signature(
                cache_conn,
                stats_conn,
                generation=c.current_generation(),
                codex_stats_digest=stats_digest,
                accounts_digest=accounts_digest,
                claude_stats_digest=claude_digest,
                claude_weekly_retired_digest=retired_digest,
            )
        # #1050 spec 4.5 items 3-4: the identity the supplied Claude inputs
        # were assembled under. `signature` above stays the builder's own
        # start read: Codex is built from this builder's reads, and the
        # Claude carriers below are captured inside this pin.
        if claude_input_identity is None:
            input_signature = signature._replace(
                claude_content_revision=_content_revision.revision_leg(
                    _TUI_UNREADABLE_CONTENT_REVISION))
        else:
            input_signature, _ = claude_input_identity
        # #857: the Codex quota-dependency identity, read on the SAME pinned
        # cache snapshot the Codex capture below reads, so a generation built
        # this tick is stamped with exactly the inputs it saw — never with a
        # later identity it did not read. Bound STRICTLY to the file observed
        # before the handle opened: an unobserved file, or a replacement since
        # the open, is `None`, never the new inode beside the old rows. The
        # capture needs no second check — it reads through the descriptor this
        # bracket bound, and a replacement after it is a later file the next
        # dispatch read names.
        codex_dependency = _tui_read_codex_quota_dependency(
            cache_conn, opened_file=cache_file_before_open, site="build",
        )
        _acct_suffix = f":a{accounts_digest}" if accounts_digest else ""
        # #556 S2 §3.6: the resolved range and the per-aggregate outcome enter
        # BOTH providers' version material. Both, so a shared-start change (a
        # display-day rollover) rebuilds them in lockstep and a coherent pair
        # can never disagree about the interval their rows cover. The fragment
        # below assumes SUCCESS, which is what makes it also the reuse gate: a
        # prior generation whose fold failed carries a different fragment and
        # therefore cannot be reused.
        _aggregate_suffix = ":g" + aggregate_scope_identity(
            build_aggregate_scope(published_range),
        )
        # #1108: a read scope names the Codex population, so it refuses exact
        # reuse of a generation built under another scope. Absent (and so
        # byte-neutral) whenever no scope is resolved.
        _scope_identity = _tui_codex_root_scope_identity(codex_root_scope)

        def _codex_version_of(sig) -> str:
            # #862 §1 Amendment F1 (F1.2): a function of the signature, so a
            # Codex read after the cut handle's release is stamped with the
            # data legs its own snapshot read.
            # public #5: the hook's budgeted ingest can change what the Codex
            # envelope owes without moving `codex_physical_mutation_seq` — a
            # tick whose walk consumed only deduped or non-`token_count`
            # bytes commits no row. Without this leg
            # `reuse_coherent_source_state` hands back the prior Codex object
            # and the `ingest_backlog` field never reaches the wire. Empty
            # (and so byte-neutral) once the backlog has drained.
            _backlog = getattr(sig, "codex_ingest_backlog_sig", "")
            _backlog_suffix = f":b{_backlog}" if _backlog else ""
            version = (
                f"codex:{sig.max_codex_id}:"
                f"{sig.codex_physical_mutation_seq}:{stats_digest}:"
                f"{semantics.codex_identity}{_acct_suffix}{_backlog_suffix}"
                f"{_aggregate_suffix}"
            )
            if _scope_identity is not None:
                version = (
                    f"{version}:s"
                    + hashlib.sha256(repr(_scope_identity).encode("utf-8"))
                    .hexdigest()[:16])
            return version

        codex_version = _codex_version_of(signature)
        # #582: the dedicated accounting ledger is deliberately absent from
        # the published version string (byte-stable API contract), but an
        # id-stable token/account/project mutation still has to bypass exact
        # provider reuse so the incremental path can consume it.
        # #862 T10: a projected population's ledger cursor lives beside its
        # provenance (`codex_accounting_pending`), not in the dropped carrier.
        _codex_accounting_pending = codex_accounting_pending(cache_conn)
        # #556 S1 §3.6: normalized period identity, so a nominal week rollover
        # invalidates the generation even when no database signature moved.
        _period_identity = _tui_claude_period_identity(claude_data)
        # #556 S5 (Unit 1 review R5) — the CONFIGURED budget period has its own
        # boundary, and `_period_identity` above tracks only the subscription
        # week. Empty for an unconfigured or subscription-week budget, so the
        # version string is byte-identical on every install that had one before.
        _budget_identity = _tui_claude_budget_window_identity(
            semantics.claude_budget,
            now_utc=now_utc,
            display_tz_name=display_tz_name,
            week_start_name=semantics.week_start_name,
        )
        _budget_suffix = f":b{_budget_identity}" if _budget_identity else ""
        # #1050 spec 4.5 item 4: every signature-derived leg is the INPUT
        # identity's. On `main` they came from `signature`, read after the
        # supplied values were assembled, so an append or a correction landing
        # in between certified the older values under the newer legs and every
        # later tick reused that source by exact version.
        claude_version = (
            f"claude:{input_signature.max_entry_id}:"
            f"{input_signature.entry_mutation_seq}:"
            f"{input_signature.max_wus_id}:{input_signature.max_wcs_id}:"
            f"{input_signature.reset_sig[0]}:{input_signature.reset_sig[1]}:"
            f"{input_signature.generation}:{semantics.claude_identity}"
            f":p{_period_identity}{_budget_suffix}{_acct_suffix}"
            f"{_aggregate_suffix}:x{input_signature.claude_stats_digest}"
        )
        # #836 spec 5.7: exact-version reuse compares this string, so a
        # retirement or restoration (`:r`) and a tick that admits evidence an
        # earlier one excluded (`:e`) both refuse the prior Claude object. Each
        # is appended only when set, so other stores keep their version bytes.
        if input_signature.claude_weekly_retired_digest:
            claude_version = (
                f"{claude_version}:r"
                f"{input_signature.claude_weekly_retired_digest}")
        # #1050 spec 4.5 item 4: the content revision leg (`""` on a
        # never-mutated store, so its version bytes are unchanged; a nonce on
        # an untrusted one, so that source is never reused).
        if input_signature.claude_content_revision:
            claude_version = (
                f"{claude_version}:c{input_signature.claude_content_revision}")
        if evidence_eligible_at is not None:
            claude_version = f"{claude_version}:e{_iso_z(evidence_eligible_at)}"
        # #836 spec 5.7: the decorated-only fragment. A decorated Claude source
        # publishes ONE account's card and that account's history index, and
        # exact-version reuse compares this string, so the owner, its label
        # and the published index identity (keys, stamps, current flag) enter
        # it. Undecorated envelopes carry no `account_key`, so their version
        # bytes are unchanged.
        _owner_fragment = _tui_claude_owner_version_fragment(claude_data)
        if _owner_fragment:
            claude_version = f"{claude_version}:o{_owner_fragment}"
        # #1156 spec §5.5: the failed-input provenance, appended only when
        # set so a complete input keeps its version bytes.
        claude_version = (
            f"{claude_version}"
            f"{_tui_claude_failed_version_suffix(tuple(claude_failed_legs))}")
        prior_claude = (
            prior_bundle.sources.get("claude")
            if prior_bundle is not None else None
        )
        prior_codex = (
            prior_bundle.sources.get("codex")
            if prior_bundle is not None else None
        )
        # #862 §1 Amendment F1 (F1.2, F1.5): a cold Codex leg this coherent
        # call already completed (an attempt that then could not install)
        # stands in for the prior generation, so the ordinary provenance
        # gates below reuse it while its version, deletion count, accounting
        # provenance and quota dependency still hold, and fold it again only
        # when one moved.
        cold_legs = _TUI_COLD_LEGS.get()
        cold_codex = cold_legs.get("codex") if cold_legs is not None else None
        if cold_codex is not None:
            prior_codex = cold_codex[0]
        claude_reuse_version = combined_accounting_version(
            claude_version,
            prior_claude.combined_accounting if prior_claude is not None else None,
        )
        # #862 §5.10: the provider reuse leg. A non-maximum delete by any
        # process moves no part of either provider version (whose bytes stay
        # as they are), so a prior state is reused or retained only when the
        # deletion count it was built at equals this build's captured one.
        captured_retractions = _tui_captured_retractions(signature)
        prior_retractions = tuple(
            getattr(prior_bundle, "retractions", None) or (0, 0))
        claude_retracted = (prior_bundle is not None
                            and prior_retractions[0] != captured_retractions[0])
        codex_retracted = (
            cold_codex[1] != captured_retractions[1]
            if cold_codex is not None
            else prior_bundle is not None
            and prior_retractions[1] != captured_retractions[1])
        codex_reuse_version = combined_accounting_version(
            codex_version,
            prior_codex.combined_accounting if prior_codex is not None else None,
        )
        # #1059 ack (b): set only where this build constructs the Claude
        # state or reuses it at its own version; a degraded, retained or
        # unavailable state never qualifies.
        claude_published_current = False
        # #888 S2 §5.2: the providers this attempt serves from the prior
        # generation (degraded, or a partial kept by retry throttling). A
        # retained provider is never the live publication (`finish`) and
        # never releases a #1196 hold.
        retained_providers: set[str] = set()
        if claude_ingest_failed:
            warning = SourceDashboardWarning(
                "source_ingest_failed", "Source ingest failed.", "ingest",
            )
            claude = (
                degrade_source_state(prior_claude, warning)
                if prior_claude is not None
                else unavailable_source_state("claude", warning)
            )
            if prior_claude is not None:
                retained_providers.add("claude")
        elif claude_ingest_contended:
            warning = SourceDashboardWarning(
                "source_ingest_contended", "Source ingest is in progress.", "ingest",
            )
            claude = (
                degrade_source_state(prior_claude, warning)
                if prior_claude is not None
                else unavailable_source_state("claude", warning)
            )
            if prior_claude is not None:
                retained_providers.add("claude")
        else:
            # #862 FIX3b (§5.9): a cold-leg generation is rebuilt once the
            # cut covers Claude, like a retraction, never reused or retained.
            claude_cold_retires = _tui_cold_leg_retires("claude", prior_claude)
            claude_reads_moved = prior_claude is not None and (
                prior_claude.panel_read_failures
                != (tuple(claude_read_failures), ()))
            claude = None if claude_retracted or claude_cold_retires \
                or claude_reads_moved else reuse_coherent_source_state(
                    prior_claude, data_version=claude_reuse_version,
                )
            # #1059 ack (b): an exact-version reuse at this build's own
            # version is current; a retained refused partial is not.
            claude_published_current = claude is not None
            # #834 S2 (#830): exact-version reuse now refuses every `partial`
            # prior. The kernel decides whether a REPEATED retainable cause
            # may nonetheless be retained for this tick, so refusing reuse
            # does not turn one persistent structural cause into a full
            # rebuild on every tick for the life of the process.
            if claude is None and not claude_retracted \
                    and not claude_cold_retires \
                    and not claude_reads_moved \
                    and _tui_retain_refused_partial(
                prior_claude,
                provider="claude",
                now_utc=now_utc,
                data_version=claude_reuse_version,
            ):
                claude = prior_claude
                claude_published_current = False
                retained_providers.add("claude")
            # #556 S2 §3.6, gate 2 of 2. The version fragment above already
            # rejects a failed generation, but this gate is stated explicitly
            # rather than left implicit in string arithmetic: exact-version
            # provider reuse returns the PRIOR OBJECT unchanged, so a caught
            # fold failure that survived reuse would withhold the aggregate for
            # the life of the process. Gate 1 is the bundle-level idle guard.
            if claude is not None and aggregate_scope_failed(claude):
                claude = None
                retained_providers.discard("claude")
            # #1018 twin spec 5.5: a reused (or retained) Claude state is the
            # PRIOR object, whose current-week freshness copies and quota
            # clock were derived at its build instant. The version deliberately
            # excludes that freshness (it moves with the clock), so republish
            # it from this build's freshly derived card instead.
            if claude is not None and claude is prior_claude and (
                    isinstance(claude_data, Mapping)):
                _hero = claude_data.get("hero")
                _cw = (_hero.get("current_week")
                       if isinstance(_hero, Mapping) else None)
                if isinstance(_cw, Mapping):
                    claude = _tui_claude_with_current_week_freshness(
                        claude, _cw.get("freshness"))
        if codex_ingest_failed:
            warning = SourceDashboardWarning(
                "source_ingest_failed", "Source ingest failed.", "ingest",
            )
            codex = (
                degrade_source_state(prior_codex, warning)
                if prior_codex is not None
                else unavailable_source_state("codex", warning)
            )
            if prior_codex is not None:
                retained_providers.add("codex")
        elif codex_ingest_contended:
            warning = SourceDashboardWarning(
                "source_ingest_contended", "Source ingest is in progress.", "ingest",
            )
            codex = (
                degrade_source_state(prior_codex, warning)
                if prior_codex is not None
                else unavailable_source_state("codex", warning)
            )
            if prior_codex is not None:
                retained_providers.add("codex")
        else:
            # #834 S2 (#830): `_CODEX_NON_REUSABLE_WARNING_CODES` used to sit
            # in this condition, naming the two warning codes whose degraded
            # generation must not be reused. It is gone: a hand-maintained
            # list of warning strings was a second and incomplete definition
            # of non-reusability, and `reuse_coherent_source_state` now
            # refuses every `partial` prior unconditionally.
            # #857: the quota-dependency identity is the third forcing leg.
            # The version string carries none of its inputs — the quota change
            # ledger, the attribution revision, the projection certificate,
            # the cache file — so exact-version reuse cannot see them move:
            # a certificate lost behind an `ok` generation would be reused
            # here, and every later idle tick would retain the obsolete
            # verdict. A moved, unreadable or withdrawn identity (a bundle
            # retained across a failed rebuild) refuses every reuse and
            # retention path below, exactly like pending accounting. The same
            # comparison requires the generation's accounting provenance token
            # to be the process's consumed one: pending accounting that an
            # earlier, unpublished attempt already consumed no longer reads as
            # pending here, and only the token still sees it.
            # #862 FIX3b (§5.9): so is a generation a legacy cold leg built,
            # once the build's cut covers Codex (`_tui_cold_leg_retires`).
            # #1179: so is one missing a failed read's rows.
            _codex_forced_rebuild = prior_codex is not None and (
                codex_retracted
                or any(prior_codex.panel_read_failures)
                or _tui_cold_leg_retires("codex", prior_codex)
                or _codex_accounting_pending
                or codex_decision_deadline_passed(prior_codex, now_utc)
                or not _tui_codex_dependency_current(
                    prior_codex, codex_dependency=codex_dependency,
                )
            )
            codex = (
                None if _codex_forced_rebuild
                else reuse_coherent_source_state(
                    prior_codex, data_version=codex_reuse_version,
                )
            )
            if (
                codex is None
                and not _codex_forced_rebuild
                and prior_codex is not None
                and prior_codex.data_version == codex_reuse_version
                and _tui_codex_settled_cycle_holds(
                    prior_codex,
                    codex_dependency=codex_dependency,
                    now_utc=now_utc,
                )
            ):
                # #857: the settled cycle-unavailable generation over UNCHANGED
                # Codex inputs — exact version, exact quota-dependency identity
                # and accounting provenance, no pending accounting and no
                # elapsed decision deadline (all but the version are
                # `_codex_forced_rebuild`). Rebuilding it re-derives
                # the same partial generation, so a tick that another source
                # forced onto this path must not pay a Codex build for it. Its
                # own exception bypasses `_tui_retain_refused_partial`, so it
                # clears the Codex retry key itself: a metadata key armed before
                # this generation is obsolete, and left armed it would retain a
                # later metadata recurrence instead of rebuilding it.
                codex = prior_codex
                _PARTIAL_RETRY_STATE = clear_partial_retry(
                    _PARTIAL_RETRY_STATE, provider="codex",
                )
            elif codex is None and not _codex_forced_rebuild and (
                _tui_retain_refused_partial(
                    prior_codex,
                    provider="codex",
                    now_utc=now_utc,
                    data_version=codex_reuse_version,
                    codex_dependency=codex_dependency,
                )
            ):
                codex = prior_codex
                retained_providers.add("codex")
            if codex is not None and aggregate_scope_failed(codex):
                codex = None
                retained_providers.discard("codex")
            _tui_note_codex_regime("active" if codex is None else "idle")
        # #862 T11 (§5.6): a provider whose base rows are being refilled is
        # never built from them: it takes its frozen (or unavailable) state.
        if frozen_sources:
            if "claude" in frozen_sources:
                claude = frozen_sources["claude"]
                claude_published_current = False
            if "codex" in frozen_sources:
                codex = frozen_sources["codex"]
        frozen_sources = frozen_sources or {}
        # A frozen provider is served by its decision, never by this attempt.
        retained_providers.difference_update(frozen_sources)

        # #862 §1 Amendment F1 (F1.2): inside a held build every covered read
        # is made first, in the cut handle, and the handle ends at the last of
        # them. A provider the cut does not cover is captured after that, in
        # its own snapshot, bound to what the handle read for it. Folds,
        # assembly and the post-build validation all run after the release,
        # so work after it cannot expire a completed capture.
        held_open = _cctally_read_model_query.build_handle() is not None
        claude_uncovered = (claude is None and held_open
                            and _cctally_read_model_query.build_cut(
                                "claude") is None)
        codex_uncovered = (codex is None and held_open
                           and _cctally_read_model_query.build_cut(
                               "codex") is None)
        # #350 spec §3.3 / #556 S5 §3.7: a reused, retained, degraded or kept
        # state is the PRIOR object, so it is clocked here: its re-clock reads
        # the rolling budget day through the cut, a covered read. A frozen
        # state keeps its original stamps and freshness (#862 T11). A state
        # built below is clocked after the release (same-instant identity:
        # it reads nothing).
        claude_clocked = codex_clocked = False
        if claude is not None and "claude" not in frozen_sources:
            claude = _refresh_claude_budget_clock(claude, now_utc=now_utc)
            claude_clocked = True
        if codex is not None and "codex" not in frozen_sources:
            codex = refresh_codex_source_clock(codex, now_utc=now_utc)
            codex_clocked = True

        # Capture every cache-backed carrier while one read transaction names
        # the generation. Public view construction happens only after rollback.
        legacy_labels = (
            c.legacy_project_labels(projects_envelope)
            if projects_envelope is not None else None
        )
        claude_aggregate_capture = None
        claude_budget_capture = None

        def _capture_claude(conn, sig) -> None:
            nonlocal claude_aggregate_capture, claude_budget_capture
            claude_aggregate_capture = _tui_capture_claude_aggregates(
                conn,
                shared_start=common_range_start,
                shared_end_exclusive=shared_end_exclusive,
                now_utc=now_utc,
                display_tz_name=semantics.display_tz_name,
                legacy_labels=legacy_labels,
                max_entry_id=sig.max_entry_id,
                entry_mutation_seq=sig.entry_mutation_seq,
                generation=sig.generation,
            )
            claude_budget_capture = _tui_capture_claude_budget_domain(
                conn,
                stats_conn,
                claude_budget=semantics.claude_budget,
                now_utc=now_utc,
                display_tz_name=semantics.display_tz_name,
                week_start_name=semantics.week_start_name,
            )

        if claude is None and not claude_uncovered:
            _capture_claude(cache_conn, signature)

        codex_capture_failed = False
        codex_context = None
        # #857: whether this build schedules the Codex pass — the one step
        # that can consume pending accounting (it publishes the process
        # accounting cache). Only such a build withdraws the prior stamp if it
        # loses the generation race below, or (through `attempt`) if it raises
        # under the idle path's adapter; a reused or degraded Codex consumed
        # nothing. Scheduled, not completed: a pass that fails before it
        # consumes anything (a `DashboardReadContext` failure, say) still
        # counts, which over-withdraws safely at the cost of one Codex rebuild.
        codex_pass_attempted = codex is None
        if attempt is not None and codex_pass_attempted:
            attempt["codex_pass"] = True
        codex_split_seams_unpatched = (
            build_codex_source_state
            is sys.modules["_cctally_dashboard_sources"].build_codex_source_state
        )
        uncovered_codex_read = None

        def _capture_codex(conn) -> None:
            nonlocal codex_context, codex_capture, codex_capture_failed
            nonlocal codex_scope_cm, codex_path_scope_value
            try:
                codex_context = DashboardReadContext(
                    cache_conn=conn,
                    stats_conn=stats_conn,
                    range_start=common_range_start,
                    now_utc=now_utc,
                    display_tz_name=semantics.display_tz_name,
                    week_start_idx=semantics.week_start_idx,
                    week_start_name=semantics.week_start_name,
                    speed=semantics.speed,
                    codex_budget=semantics.codex_budget,
                    codex_quota_actual_thresholds=semantics.codex_quota_actual_thresholds,
                    codex_quota_projected_thresholds=semantics.codex_quota_projected_thresholds,
                    cache_report_anomaly_threshold_pp=semantics.cache_report_anomaly_threshold_pp,
                    stats_identity=(stats_digest, accounts_digest, claude_digest),
                    codex_root_scope=codex_root_scope,
                )
                if codex_split_seams_unpatched:
                    codex_scope_cm = codex_path_scope()
                    codex_path_scope_value = codex_scope_cm.__enter__()
                    codex_capture = capture_codex_source_state(
                        codex_context, path_scope=codex_path_scope_value,
                    )
            except Exception:
                codex_capture_failed = True
                _lib_log.get_logger("dashboard").error(
                    "codex_read_model source capture failed",
                    exc_info=True,
                )

        if codex is None and not codex_uncovered:
            _capture_codex(cache_conn)
        if claude_uncovered:
            # #862 §1 Amendment F1 (F1.2): Claude has no serving generation in
            # the cut (it bootstraps, during an upgrade, while Codex is
            # covered), so its legacy capture is not covered work: the handle
            # ends here, after the covered Codex capture above, and the
            # capture reads its own session, bound to what the handle read for
            # Claude (a moved one raises ``UncoveredReadMoved``). The capture
            # is stamped with the Claude data legs and deletion count that
            # snapshot reads. The Claude version keeps naming the dispatch
            # read, which precedes every value it covers (#1050 spec 4.5).
            cache_conn, _ = _tui_release_for_uncovered_claude(
                cache_conn, opened_file=cache_file_before_open)
            session_pin = getattr(cache_conn, "query_session_snapshot", False)
            cache_read_tx = True
            signature = _tui_with_claude_legs(signature, c.compute_signature(
                cache_conn, stats_conn, generation=signature.generation))
            captured_retractions = _tui_captured_retractions(signature)
            _capture_claude(cache_conn, signature)
        elif codex_uncovered:
            # #862 §1 Amendment F1 (F1.2): Codex has no serving generation in
            # the cut, so its legacy capture and cold fold are not covered
            # work: the handle ends here, after the covered Claude capture
            # above, before any uncovered SQL, and the capture reads its own
            # session, bound to what the handle read for Codex (a moved one
            # raises ``UncoveredReadMoved``).
            cache_conn, codex_dependency = _tui_release_for_uncovered_codex(
                cache_conn, opened_file=cache_file_before_open,
                dependency=codex_dependency)
            session_pin = getattr(cache_conn, "query_session_snapshot", False)
            cache_read_tx = True
            # Codex's data legs may have advanced since the cut: the Codex
            # state is stamped with the ones this snapshot reads (its
            # ``data_version``, its deletion count, its quota-dependency
            # stamp above), and the caller restamps the snapshot's
            # ``data_version`` and dispatch key with them
            # (``_TUI_UNCOVERED_READ``).
            signature = _tui_with_codex_legs(signature, c.compute_signature(
                cache_conn, stats_conn, generation=signature.generation))
            codex_version = _codex_version_of(signature)
            captured_retractions = _tui_captured_retractions(signature)
            uncovered_codex_read = (signature, codex_dependency)
            _capture_codex(cache_conn)
        elif held_open and not (codex_context is not None
                                and not codex_split_seams_unpatched):
            # #862 §1 Amendment F1 (F1.2): both providers are covered and the
            # captures above were the build's last covered reads: the handle
            # ends here, before the folds. (The patched-seam path, a test
            # seam, folds from the handle's connection, so it keeps the
            # handle to the build's own release point.)
            with _perf.phase("read_model.release_covered") as _p_covered:
                _tui_release_cut_handle(_p_covered)

        if cache_read_tx:
            _record_cache_pin()
            cache_conn.rollback()
            cache_read_tx = False
        if session_pin and (codex_context is None
                            or codex_split_seams_unpatched):
            # #787 / #861 AD21: the capture is the cache session's whole read
            # unit, so the session ends here, at its rollback, before the
            # folds: no cache snapshot outlives the read it pins. (Under AD29
            # the folds' computation would not spend a held session's
            # admission budget, which only admission draws on; AD21 alone is
            # the reason to close.) Only the patched-seam path
            # (`build_codex_source_state`) folds from the context's cache
            # connection, so it keeps the session.
            cache_conn.close()
            if codex_capture is not None:
                # The captured fold's one later cache read, the cycle index's
                # cost inputs, ran after this rollback in autocommit, as base
                # read it; it now reads per statement, each statement its own
                # read unit, like the build's stats reads.
                access = _tui_store_access()
                cycle_reader = (access.DashboardCycleReader() if deferred_export
                                else access.statement_reader("cache", startup=False))
                codex_capture = dataclasses.replace(
                    codex_capture, context=dataclasses.replace(
                        codex_capture.context, cache_conn=cycle_reader))
        claude_constructed = False
        if claude is None:
            claude_constructed = True
            claude_published_current = True
            claude_available = "ok" if (claude_cost_usd or claude_total_tokens) else "empty"
            # #341 Task 4 (Ruling C): the conditional per-account Claude wire,
            # symmetric with Codex. Built ONLY when the Claude provider has >1
            # REAL account (R8) — a <=1-real-account install (every envelope
            # golden) adds nothing, so its wire is byte-identical. The generic
            # chip row / hero cards light up automatically for a decorated Claude
            # source. A read failure degrades to the byte-stable undecorated shape.
            claude_accounts: list[dict[str, object]] = []
            claude_combined_accounting: dict[str, object] | None = None
            try:
                import _cctally_account
                if _cctally_account.provider_is_decorated(stats_conn, "claude"):
                    (
                        claude_accounts,
                        claude_combined_accounting,
                    ) = _claude_accounts_wire(stats_conn, now_utc=now_utc)
            except Exception:
                # #341 Task 4 P3 — degrade to no-accounts-wire on ANY read
                # failure, symmetric with the Codex path. Beyond sqlite, the wire
                # reaches the identity read (file I/O on ~/.claude.json via
                # resolve_active_account_keys) and the account registry/label
                # lookups; a transient failure in this best-effort DECORATIVE
                # wire must never fail the whole dashboard tick — it just falls
                # back to the byte-stable undecorated shape.
                claude_accounts = []
                claude_combined_accounting = {
                    "scope": "account_cycles",
                    "status": "unresolved",
                    "cause": "account_cost_unresolved",
                    "contributions": (),
                }
            if claude_aggregate_capture is None:
                raise RuntimeError("Claude aggregate capture is missing")
            aggregate_payload, aggregate_outcomes = (
                _tui_build_claude_aggregates_from_capture(
                    claude_aggregate_capture,
                    now_utc=now_utc,
                    display_tz_name=semantics.display_tz_name,
                    # The legacy display keys the drill-down route resolves
                    # against. Published rows adopt them wherever they exist,
                    # so the aggregate identity and the legacy one agree and
                    # the bounded rows stay routable. The raw envelope is
                    # required — `claude_data` has already replaced every
                    # legacy display key with an opaque key and dropped
                    # `bucket_path`, so the map cannot be recovered from it.
                    # `None` — not an empty map — when no envelope was built,
                    # so the fold can tell "the legacy population is empty"
                    # from "the legacy population is unknown" and withhold on
                    # the second.
                    legacy_labels=legacy_labels,
                )
            )
            # #617: price and interpret the budget rows captured from this
            # function's one cache generation. The legacy Claude envelope was
            # constructed before this call, and stats.db deliberately stays in
            # statement-scoped autocommit, so the claim remains cache-local.
            if claude_budget_capture is None:
                raise RuntimeError("Claude budget capture is missing")
            claude_budget_overlay, claude_budget_events = (
                _tui_build_claude_budget_domain_from_capture(
                    claude_budget_capture, now_utc=now_utc,
                )
            )
            claude_aggregate_scope = build_aggregate_scope(
                published_range, aggregate_outcomes,
            )
            if aggregate_scope_failed(claude_aggregate_scope):
                # The published version must distinguish a failed fold from a
                # successful one over the same signature and the same bounds;
                # otherwise both would publish different rows under one
                # `data_version`. It also makes the next tick's success-shaped
                # candidate version mismatch, forcing the rebuild §3.6 requires.
                claude_version = (
                    f"{claude_version}:x"
                    f"{aggregate_scope_identity(claude_aggregate_scope)}"
                )
            claude = SourceDashboardState(
                source="claude",
                availability=claude_available,
                freshness="fresh",
                warnings=(),
                data_version=combined_accounting_version(
                    claude_version, claude_combined_accounting,
                ),
                last_success_at=now_utc,
                capabilities={
                    "hero": CapabilityRecord("supported", "subscription-week"),
                    "daily": CapabilityRecord("supported", "calendar-day"),
                    "monthly": CapabilityRecord("supported", "calendar-month"),
                    "weekly": CapabilityRecord("supported", "subscription-week"),
                    "sessions": CapabilityRecord("supported", "legacy-session-rollup"),
                    "forensics": CapabilityRecord("supported", "legacy-projection"),
                    "quota": CapabilityRecord("supported", "subscription-week"),
                    # #556 S5 §3.6: the CONFIGURED period, not a constant. This
                    # record used to say `subscription-week` unconditionally
                    # while Codex advertised `calendar-period`, and once the
                    # published status beside it can carry `calendar-week` or
                    # `calendar-month` the constant contradicts the very object
                    # it describes. The default period IS `subscription-week`,
                    # so an install with no budget configured advertises exactly
                    # what it advertised before.
                    "budget": CapabilityRecord(
                        "supported", _tui_claude_budget_period(
                            semantics.claude_budget),
                    ),
                    "projects": CapabilityRecord("supported", "legacy-projection"),
                    "alerts": CapabilityRecord("supported", "provider-native"),
                },
                data={
                    **_tui_claude_data_with_budget(
                        _tui_claude_data_with_aggregates(
                            claude_data,
                            aggregate_payload,
                            fallback={
                                "hero": {
                                    "cost_usd": claude_cost_usd,
                                    "total_tokens": claude_total_tokens,
                                },
                                "periods": {"daily": {"total_cost_usd": claude_cost_usd, "total_tokens": claude_total_tokens}},
                                "sessions": {"rows": ()},
                                "projects": {"rows": ()},
                                "quota": {"blocks": (), "milestones": ()},
                                "budget": {"label": "Claude subscription budget"},
                                "alerts": {"rows": ()},
                            },
                        ),
                        claude_budget_overlay,
                    ),
                    **({"accounts": claude_accounts} if claude_accounts else {}),
                },
                domain_freshness=_tui_claude_domain_freshness(
                    claude_data, now_utc=now_utc,
                ),
                # #556 S5 §3.7: server-private, NEVER published. The idle clock
                # recomputes trailing-24h spend by iterating individual events,
                # which the status aggregate cannot supply.
                clock_data={
                    "claude_budget_cost_events": claude_budget_events,
                    **({_CLAUDE_BUDGET_PROJECTED_KEY: True}
                       if isinstance(claude_budget_events,
                                     _ProjectedBudgetEvents) else {}),
                    **_tui_cold_leg_mark("claude"),
                    _CLAUDE_BLOCK_ANCHORS_KEY: claude_block_anchors,
                },
                combined_accounting=claude_combined_accounting,
                aggregate_scope=claude_aggregate_scope,
                panel_read_failures=(tuple(claude_read_failures), ()),
            )
        # #819: did THIS tick build Codex, and therefore already establish the
        # authoritative account reading? Only a fresh build has one; the reuse
        # and degrade branches publish a generation some earlier tick produced,
        # and their scope is still resolved from the current tick below.
        codex_built_this_tick = False
        if codex is None:
            try:
                if codex_capture_failed or codex_context is None:
                    raise RuntimeError("Codex source capture failed")
                if codex_split_seams_unpatched:
                    if codex_capture is None:
                        raise RuntimeError("Codex source capture failed")
                    codex = build_codex_source_state_from_capture(
                        codex_capture,
                        data_version=codex_version,
                        path_scope=codex_path_scope_value,
                        # #769 S6 / #753: the prior bundle is handed forward so
                        # a build landing in the reconcile gap can republish the
                        # last coherent hero cohort instead of erasing a known
                        # spend. Retention is process-local publication state:
                        # after a restart whose first build is incoherent there
                        # is no prior generation, and the hero renders Pending.
                        prior_hero_cohort=(
                            prior_codex.hero_cohort
                            if prior_codex is not None else None
                        ),
                    )
                else:
                    codex = build_codex_source_state(
                        codex_context, data_version=codex_version,
                        prior_hero_cohort=(
                            prior_codex.hero_cohort
                            if prior_codex is not None else None
                        ),
                    )
                # Attached ONLY on a fresh build, never on the reuse or degrade
                # paths: those carry rows this tick did not produce, and their
                # own carrier already describes the range that bounds them.
                # #857: the quota-dependency identity follows the same rule, for
                # the same reason — it names the inputs THIS build read.
                codex = dataclasses.replace(
                    codex,
                    aggregate_scope=build_aggregate_scope(published_range),
                    clock_data={
                        **(codex.clock_data or {}),
                        _CODEX_QUOTA_DEPENDENCY_KEY: codex_dependency,
                        # #1108 V3: the scope this generation was built under.
                        _CODEX_ROOT_SCOPE_KEY: codex_root_scope,
                        **_tui_cold_leg_mark("codex", codex.clock_data,
                                             prior=prior_codex),
                    },
                )
                codex_built_this_tick = True
                if cold_legs is not None and _cctally_read_model_query \
                        .build_cut("codex") is None:
                    cold_legs["codex"] = (codex, captured_retractions[1])
            except Exception:
                _lib_log.get_logger("dashboard").error(
                    "codex_read_model source build failed",
                    exc_info=True,
                )
                warning = SourceDashboardWarning(
                    "source_build_failed", "Source data could not be built.", "read_model",
                )
                codex = (
                    degrade_source_state(prior_codex, warning)
                    if prior_codex is not None
                    else unavailable_source_state("codex", warning)
                )
                if prior_codex is not None:
                    retained_providers.add("codex")
        codex_health = (
            codex.metadata_health
            if isinstance(codex.metadata_health, Mapping)
            else {}
        )
        codex_retry_entry = _PARTIAL_RETRY_STATE.get("codex")
        if codex_built_this_tick and (
            codex.availability != "partial"
            or bool(codex_health.get("retryable"))
            or (
                codex_health.get("state") == "healthy"
                and getattr(codex_retry_entry, "cause", None)
                == "metadata_incomplete"
            )
        ):
            # A forced rebuild bypasses `_tui_retain_refused_partial`. Once it
            # publishes healthy metadata, the prior metadata retry is obsolete
            # even when an independent projection condition keeps the overall
            # provider partial. Never clear another partial cause on that
            # metadata fact alone.
            _PARTIAL_RETRY_STATE = clear_partial_retry(
                _PARTIAL_RETRY_STATE, provider="codex",
            )
        # #350 spec §3.3: clock Codex UNCONDITIONALLY — after every build /
        # reuse / degrade branch and before composition — so the retained
        # cycle's expiry invariant holds on EVERY path, including the reuse
        # path that returns the exact prior object (§2.5). Same-instant identity
        # is preserved by ``refresh_codex_source_clock``'s own data-equality
        # guard, so a freshly built state is handed back unchanged.
        # #862 T11: a frozen state keeps its original stamps and freshness
        # and reads nothing from the refilling store. #862 §1 Amendment F1
        # (F1.2): a prior state was clocked in the covered phase above; what
        # is clocked here was built (or degraded) after the cut handle's end.
        if "codex" not in frozen_sources and not codex_clocked:
            codex = _tui_clock_after_release(
                refresh_codex_source_clock, codex, now_utc=now_utc)
        # #862 §7.3: a projected generation's task names are re-read before
        # the bundle is installed (a rename reaches no feed).
        codex = refresh_codex_session_titles(codex)
        # #556 S5 §3.7: Claude is clocked here too, on the same terms and for
        # the same reason. This comment used to say Claude was deliberately
        # untouched, and that was correct only while Claude published nothing
        # time-dependent. It now publishes a budget pace, and exact-version
        # reuse returns the PRIOR OBJECT unchanged — so any tick another source
        # forced would have republished a budget frozen at its build instant.
        # Only the budget leg runs here: the two freshness axes need the legacy
        # `current_week` object, which this builder does not hold, and they are
        # already advanced by the pure-idle clock that does.
        if "claude" not in frozen_sources and not claude_clocked:
            claude = _tui_clock_after_release(
                _refresh_claude_budget_clock, claude, now_utc=now_utc)
        # #556 S1 §3.8: the decoration fact reaches composition as authoritative
        # server-only metadata. It is attached HERE, after every build / reuse /
        # degrade / clock branch, so no branch can publish a state without it.
        claude = _tui_with_account_scope(
            claude, _tui_resolve_account_scope(stats_conn, "claude"),
        )
        # #819: a fresh Codex build already read the registry once, for its own
        # R8 decoration gate, and published what it read as this state's
        # `account_scope`. Reading again here is what let one tick decorate the
        # Codex envelope while the combined figure was withheld for
        # `account_scope_unresolved`, and it is also why a read failure could
        # be reported by this surface and by nothing else. Reuse and degrade
        # branches establish no reading, so they still resolve from this tick.
        codex = _tui_with_account_scope(
            codex,
            codex.account_scope if codex_built_this_tick
            else _tui_resolve_account_scope(stats_conn, "codex"),
        )
        # #1146: the build's last step replaces this with the current one
        # (`_tui_publish_antigravity`); until then All keeps the published
        # third source.
        antigravity = (
            prior_bundle.sources["antigravity"] if prior_bundle is not None
            else _dashboard_antigravity().hydrating_state())
        bundle = SourceDashboardBundle(
            source_schema_version=SOURCE_SCHEMA_VERSION,
            default_source=(prior_bundle.default_source
                            if prior_bundle is not None else "claude"),
            default_source_pending=(prior_bundle is None
                                    or prior_bundle.default_source_pending),
            source_order=SOURCE_ORDER,
            sources={"claude": claude, "codex": codex, "antigravity": antigravity,
                     "all": compose_all_sources(claude, codex, antigravity)},
            retractions=captured_retractions,
        )
        # #862 §1 Amendment F1 (F1.5): a provider the build's cut does not
        # cover was built by the legacy path (an uncovered capture, F1.3's
        # cold fallback, or a process that does not project), and the graph
        # its published state retains is an owner. A frozen state is a prior
        # publication's own object. A reused one is already charged and only
        # gains a holder.
        charge_legacy_source_states(tuple(
            state for provider, state in (("claude", claude),
                                          ("codex", codex))
            if provider not in frozen_sources
            and _cctally_read_model_query.build_cut(provider) is None))
        # The cache pin ended after carrier capture. These cheap post-build
        # signatures intentionally reject only stats-side movement; a cache
        # commit during the pure folds belongs to the next generation.
        #
        # The two digests below may be served by the warm-digest memo, and that
        # is safe only because its key is the stats file's own write identity:
        # any commit that lands mid-build moves it, whether or not it moved the
        # journal cursor, because an entry is stored only for a settled file
        # and the settle window guarantees the next commit a newer timestamp
        # even on a coarse-timestamp filesystem. So these reads rescan and see
        # the new generation (#857; `_stats_relations_digest_signal`).
        #
        # #1050 spec 4.5 item 5 (revision 6): only this bracket — the
        # builder's start read against the post-build read, #857's terms —
        # rejects a build. A movement only against the Claude INPUT identity
        # (the dispatch read: a cache leg between it and the pinned start
        # read, or a stats leg, the retired digest or the content revision
        # between it and the post-build read) publishes the build, warm or
        # cold. That is safe because the Claude version names the dispatch
        # read, which precedes every supplied Claude value, and every such leg
        # is a dispatch-key leg the next tick reads again: whatever moved
        # makes the next tick non-idle, so it rebuilds and this source is
        # never reused by exact version. Rejecting instead would discard the
        # whole warm build, Codex part included, whenever a hook-tick cache
        # sync or a status-line ingest committed inside the dispatch-to-start
        # window — continuously under active use, and never rejected by
        # `main`, whose bracket starts at the start read. Nothing compares
        # against the input identity here, so the post-build read re-reads
        # neither the content revision nor the retired digest.
        with _perf.phase("source.reconciliation"):
            post_stats_digest = codex_stats_digest(stats_conn)
            post_accounts_digest = accounts_identity_digest(stats_conn)
            post_claude_digest = claude_stats_digest(stats_conn)
            if _cctally_read_model_query.held_build():
                # #862 §1 Amendment F1 (F1.2): a held build's cache inputs
                # were all read in its cut handle, where nothing moves, and
                # only stats-side movement rejects a build here, so only the
                # stats legs are read again (stats.db, outside the handle).
                post_signature = _tui_stats_signature_legs(stats_conn)
            else:
                # #787 / #861 AD21: under query, the validation reads cache
                # in a fresh session, so it observes every commit since the
                # pin.
                validation_conn = (_tui_open_source_read() if session_pin
                                   else cache_conn)
                try:
                    post_signature = c.compute_signature(
                        validation_conn,
                        stats_conn,
                        generation=c.current_generation(),
                        codex_stats_digest=post_stats_digest,
                        accounts_digest=post_accounts_digest,
                        claude_stats_digest=post_claude_digest,
                    )
                finally:
                    if validation_conn is not cache_conn:
                        validation_conn.close()
            stats_generation_moved = (
                post_signature.max_wus_id != signature.max_wus_id
                or post_signature.max_wcs_id != signature.max_wcs_id
                or post_signature.reset_sig != signature.reset_sig
                or post_stats_digest != stats_digest
                or post_accounts_digest != accounts_digest
                or post_claude_digest != claude_digest
            )
        if stats_generation_moved:
            if prior_bundle is not None:
                # #888 S2 §5.2: a whole-bundle fallback retains both.
                if attempt is not None:
                    attempt["retained_providers"] = frozenset(
                        ("claude", "codex"))
                # #857: the prior bundle, never re-validated by this build.
                # When this build scheduled the Codex pass, that pass may have
                # consumed the pending accounting — so the retained Codex
                # generation loses its provenance and the next tick rebuilds it
                # once, whichever path it takes
                # (`_tui_withdraw_codex_quota_dependency`). A build that reused
                # or degraded Codex consumed nothing, and the retained stamp is
                # exactly as current as before.
                if codex_pass_attempted:
                    return _tui_withdraw_codex_quota_dependency(prior_bundle)
                return prior_bundle
            raise RuntimeError("source read generation moved during build")
        if attempt is not None:
            attempt["claude_published_current"] = bool(
                claude_published_current
                and not aggregate_scope_failed(claude))
            attempt["claude_constructed"] = claude_constructed
            # #888 S2: this attempt validated and returned its own bundle.
            attempt["validated"] = True
            attempt["retained_providers"] = frozenset(retained_providers)
        # #862 §1 Amendment F1 (F1.2): the published Codex was built from
        # the uncovered read's snapshot, so the attempt restamps its
        # snapshot's stamps with that read's Codex legs.
        uncovered_reads = _TUI_UNCOVERED_READ.get()
        if uncovered_codex_read is not None and codex_built_this_tick \
                and uncovered_reads is not None:
            uncovered_reads["codex"] = uncovered_codex_read
        return bundle
    finally:
        if codex_capture is not None and codex_capture.overlay.open:
            # #1199: the build ended between the Codex capture and its fold;
            # an open overlay holds the source gate every share render needs.
            sys.modules["_cctally_dashboard_sources"] \
                ._restore_codex_source_capture(codex_capture)
        _record_cache_pin()
        if cache_read_tx:
            cache_conn.rollback()
        if codex_scope_cm is not None:
            codex_scope_cm.__exit__(None, None, None)
        cache_conn.close()
        # #862 T11 (§5.9): a build the Codex cut served to its end retains
        # none of the derived view caches it filled from the projected
        # population (the child rebuilds §5.9 retires): its next build derives
        # them from the bounded projection read again, or reuses the prior
        # Codex state by exact version. A build with no matching cut
        # (bootstrap, a lost race) keeps them as its cold accelerators,
        # within their own budgets. The retained projected report and
        # session stores (#862 §1 F3.9 Q9) are not delta-advanced and
        # certify each reuse themselves, so they survive the reset.
        if _cctally_read_model_query.build_cut("codex") is not None:
            sys.modules["_cctally_dashboard_sources"] \
                .reset_codex_account_scope_cache(keep_counters=True,
                                                 keep_retained=True)


def _tui_uncovered_binding(conn, provider, *, opened_file,
                           dependency) -> tuple:
    """What an uncovered provider's read must find unchanged since the
    build's cut (#862 §1 Amendment F1, F1.2): the store file and its
    incarnation; ``provider``'s readiness and generation state (its rebuild
    token, its serving generation and whether the cut would cover it now, so
    a provider that became covered, or began or finished a refill, is a
    mismatch); and its external dependency's file binding (for Codex, the
    #857 quota-dependency identity's version and file legs; Claude has
    none). Not the provider's own data counters, which may advance: its
    state is stamped with the ones its own snapshot read. Read once in the
    cut handle and once in the uncovered read's snapshot. ``opened_file`` is
    the file observed before ``conn`` opened and ``dependency`` the
    provider's dependency identity read on ``conn`` (None for Claude)."""
    import _cctally_db
    import _cctally_read_model_owner
    generation = _cctally_read_model_owner.serving_generation(conn, provider)
    return (
        None if opened_file is None else tuple(opened_file),
        _cctally_read_model_owner.store_incarnation(conn),
        _cctally_db.accounting_provider_readiness(conn, provider),
        None if generation is None
        else (generation.generation, generation.feed_epoch),
        _cctally_read_model_query.capture_cut(conn, (provider,)) is not None,
        None if dependency is None else tuple(dependency[:3]),
    )


def _tui_release_for_uncovered(provider, cache_conn, *, opened_file,
                               dependency):
    """End the build's cut handle before ``provider``'s uncovered read and
    return ``(conn, dependency)``: the cache connection that read uses, its
    snapshot pinned, and the provider's dependency identity read on it (the
    #857 quota dependency for Codex, None for Claude; #862 §1 Amendment F1,
    F1.2).

    ``cache_conn`` is the handle's view, ``opened_file`` the file the
    handle bound to and ``dependency`` the identity read in it. The bound
    identities (``_tui_uncovered_binding``) are read in the handle, the
    handle is released and recorded, and a fresh read unit opens; the same
    identities read there must equal the handle's. The provider's data legs
    are not bound: the caller stamps its state with the ones read on the
    returned connection. A difference (the store file was replaced, the
    provider's readiness or generation state moved, or its dependency names
    another file) installs nothing: ``UncoveredReadMoved`` keeps the
    covered providers' publications as a lost lease does, before any
    capture or fold of the provider."""
    covered = tuple(
        item.provider for item in _cctally_read_model_query.build_cut()
        .providers)
    expected = _tui_uncovered_binding(
        cache_conn, provider, opened_file=opened_file, dependency=dependency)
    with _perf.phase("read_model.release_uncovered") as phase:
        _tui_release_cut_handle(phase)
    fresh_file = _tui_cache_file_before_open()
    conn = _tui_open_cache_read()
    try:
        if not getattr(conn, "query_session_snapshot", False) \
                and not conn.in_transaction:
            conn.execute("BEGIN")
        fresh_dependency = (
            _tui_read_codex_quota_dependency(
                conn, opened_file=fresh_file, site="release")
            if provider == "codex" else None)
        actual = _tui_uncovered_binding(
            conn, provider, opened_file=fresh_file,
            dependency=fresh_dependency)
    except BaseException:
        conn.close()
        raise
    if actual != expected:
        conn.close()
        import _cctally_read_model_owner
        _cctally_read_model_owner._diagnostic(
            "read-model-capture", "uncovered-moved", provider=provider)
        raise _cctally_read_model_query.UncoveredReadMoved(provider, covered)
    return conn, fresh_dependency


def _tui_release_for_uncovered_codex(cache_conn, *, opened_file,
                                     dependency):
    """``_tui_release_for_uncovered`` for Codex, its #857 quota dependency
    bound."""
    return _tui_release_for_uncovered(
        "codex", cache_conn, opened_file=opened_file, dependency=dependency)


def _tui_release_for_uncovered_claude(cache_conn, *, opened_file):
    """``_tui_release_for_uncovered`` for Claude, which has no external
    dependency."""
    return _tui_release_for_uncovered(
        "claude", cache_conn, opened_file=opened_file, dependency=None)


def _dashboard_antigravity():
    """The dashboard's Antigravity source (#1146). Only a dashboard build
    loads it: the TUI publishes no source bundle."""
    import _cctally_dashboard_antigravity
    return _cctally_dashboard_antigravity


#: A change signal's Antigravity part (`publication_suffix`), always last.
_TUI_ANTIGRAVITY_SUFFIX = re.compile(r"\.g[0-9a-f]{16}\Z")
#: The data directory and those of its Claude and Codex known to hold data.
_TUI_PROVIDERS_WITH_DATA: "tuple[str, frozenset]" = ("", frozenset())


def _tui_provider_has_data(provider: str, stats_conn) -> bool:
    """Whether the stores retain anything of ``provider`` (#1146 §6.9). Asked
    until it is true, which it then stays for this process."""
    global _TUI_PROVIDERS_WITH_DATA
    data_dir = str(_cctally_core.APP_DIR)
    found = (_TUI_PROVIDERS_WITH_DATA[1]
             if _TUI_PROVIDERS_WITH_DATA[0] == data_dir else frozenset())
    if provider in found:
        return True

    def one(conn, sql: str) -> bool:
        return conn.execute(sql).fetchone() is not None
    has = provider == "claude" and one(
        stats_conn, "SELECT 1 FROM weekly_usage_snapshots LIMIT 1")
    if not has:
        cache_conn = _tui_open_cache_read()
        try:
            has = one(cache_conn, "SELECT 1 FROM session_entries LIMIT 1"
                      if provider == "claude"
                      else "SELECT 1 FROM codex_session_entries LIMIT 1") or (
                provider == "codex" and one(
                    cache_conn, "SELECT 1 FROM quota_window_snapshots"
                    " WHERE source = 'codex' LIMIT 1"))
        finally:
            cache_conn.close()
    if has:
        _TUI_PROVIDERS_WITH_DATA = (data_dir, found | {provider})
    return has


def _tui_default_source(build, *, stats_conn, unread) -> "tuple[str, bool]":
    """`default_source` over what this rebuild knows. ``unread`` names the
    providers whose ingest failed or whose rows are being refilled: one with
    no data among them is not known to have none."""
    known: dict = {}
    for provider in ("claude", "codex"):
        try:
            has = _tui_provider_has_data(provider, stats_conn)
        except (sqlite3.Error, _cctally_core.StoreUnavailable, OSError):
            has = False
            unread = (*unread, provider)
        known[provider] = True if has else None if provider in unread else False
        if has:
            break
    decided = build.has_data or (
        _dashboard_antigravity().worker_view().first_attempt_done
        and not build.read_failed)
    return default_source(
        claude=known["claude"], codex=known.get("codex", False),
        antigravity=build.has_data if decided else None)


def _tui_publish_antigravity(snap, *, stats_conn, now_utc: dt.datetime,
                             display_tz: "dt.tzinfo | None", raw_config,
                             unread: "tuple[str, ...]" = ()):
    """``snap`` with the Antigravity source as it is now, All composed from
    it, the first-visit source and the change signal (#1146 §6.4, §6.9).

    The last read of every dashboard build, idle or full: after the cut
    handle's release, so it spends none of the pin, and after the project
    sweep, so a regroup reaches this source in the same build. A frame it
    leaves untouched is returned itself."""
    bundle = snap.source_bundle
    if bundle is None:
        return snap
    source = _dashboard_antigravity()
    config = raw_config if raw_config is not None else load_config()

    def context():
        return source.read_context(
            stats_conn=stats_conn, now_utc=now_utc,
            range_start=_tui_common_source_range_start(
                snap.daily_panel, now_utc=now_utc, display_tz=display_tz),
            display_tz_name=getattr(display_tz, "key", None),
            week_start_idx=_cctally().WEEKDAY_MAP[
                _cctally_core.get_week_start_name(config)],
            raw_config=config)
    build = source.next_antigravity_build(context)
    default, pending = _tui_default_source(
        build, stats_conn=stats_conn, unread=unread)
    version = _TUI_ANTIGRAVITY_SUFFIX.sub("", snap.data_version)
    if version:
        version += source.publication_suffix(build)
    if build.state is not bundle.sources["antigravity"]:
        claude, codex = bundle.sources["claude"], bundle.sources["codex"]
        antigravity = build.state
        try:
            combined = compose_all_sources(claude, codex, antigravity)
        except Exception:  # noqa: BLE001 — never at Claude's or Codex's cost
            _lib_log.get_logger("dashboard").error(
                "antigravity source composition failed", exc_info=True)
            antigravity = source.failed_state()
            combined = compose_all_sources(claude, codex, antigravity)
        bundle = dataclasses.replace(bundle, sources={
            "claude": claude, "codex": codex, "antigravity": antigravity,
            "all": combined})
    if (default, pending) != (bundle.default_source, bundle.default_source_pending):
        bundle = dataclasses.replace(
            bundle, default_source=default, default_source_pending=pending)
    if bundle is snap.source_bundle and version == snap.data_version:
        return snap
    return dataclasses.replace(snap, source_bundle=bundle, data_version=version)


def _tui_hydrating_source_bundle(
        unread: "tuple[str, ...]" = ()) -> SourceDashboardBundle:
    """Return the honest no-ingest source state used by the cheap dashboard seed.

    The seed has not coordinated either provider ingest or derived projection,
    so it must not present those partial headline fields as a coherent provider
    generation.  The dashboard's existing ``hydrating`` flag identifies this
    short-lived state; the first background rebuild replaces the whole frozen
    bundle atomically. ``unread`` names the panel reads nothing is about to
    make (#1179: a rebuild whose admission failed).
    """
    claude = SourceDashboardState(
        source="claude",
        availability="partial",
        freshness="stale",
        warnings=(),
        data_version="hydrating:claude",
        last_success_at=None,
        capabilities={},
        data=None,
        domain_freshness={"hero": "stale", "quota": "stale", "sessions": "stale"},
        panel_read_failures=(unread, ()),
    )
    codex = SourceDashboardState(
        source="codex",
        availability="partial",
        freshness="stale",
        warnings=(),
        data_version="hydrating:codex",
        last_success_at=None,
        capabilities={},
        data=None,
        domain_freshness={"hero": "stale", "quota": "stale", "sessions": "stale"},
        panel_read_failures=(unread, ()),
    )
    antigravity = _dashboard_antigravity().hydrating_state()
    return SourceDashboardBundle(
        source_schema_version=SOURCE_SCHEMA_VERSION,
        default_source="claude",
        default_source_pending=True,
        source_order=SOURCE_ORDER,
        sources={"claude": claude, "codex": codex, "antigravity": antigravity,
                 "all": compose_all_sources(claude, codex, antigravity)},
    )


def _tui_source_bundle_can_idle(
    bundle: SourceDashboardBundle | None,
    *,
    codex_dependency: "tuple | None",
    codex_ingest_degraded: bool = False,
    now_utc: dt.datetime | None = None,
    codex_root_scope_changed: bool = False,
    retained_failure: bool = False,
) -> bool:
    """Return whether both physical provider generations are safe to retain.

    ``codex_root_scope_changed`` (#1108 spec §3.2): a generation built under
    another current-root read scope is never retained.

    ``retained_failure`` (#888 S2 §5.1): the bundle was kept across a failed
    keyed build, so it is memoized under a key it was not built for. Never
    retained, frozen provider or not: the bounded adapter runs instead, until
    a validated replacement clears the marker.

    A stable dispatch key alone cannot prove that a previously unavailable or
    degraded provider remains unavailable: a projection certificate can be
    repaired without changing accounting facts.  Such a source must take the
    full source-bundle path again; that path still independently reuses the
    healthy provider by its own data version.

    #857: a Codex generation of ANY availability idles only on current
    provenance (`_tui_codex_dependency_current`): the identity it was built
    from equals ``codex_dependency``, the identity read this tick, and its
    accounting provenance token equals the token of the population the process
    last consumed. The key being unchanged establishes neither. A generation
    retained across an abandoned rebuild may be memoized under a key naming
    inputs it never read (its stamp is then WITHDRAWN), or may have had its
    accounting consumed by the attempt (its token is then behind the consumed
    one); one built while the identity was unreadable carries no stamp. Any of
    them would otherwise be retained for as long as the key stays unchanged.
    Refused, it takes the bounded source adapter, which rebuilds Codex once and
    stamps the result, after which it idles again. ``codex_dependency`` is
    REQUIRED, with no default: ``None`` idles no Codex generation, so a caller
    that could omit it would silently disable Codex idling.

    ONE degraded Codex shape is exempt from the availability refusal — the
    settled cycle-unavailable generation (``settled_codex_cycle_unavailable``),
    whose rebuild re-derives the same partial state on every tick. It also
    needs ``now_utc`` with its decision deadline not passed, and no Codex
    ingest failed or contended this tick. Entering the exception clears
    Codex's retry key, never Claude's. The retryable-carrier scan still runs
    first, for both providers.
    """
    global _PARTIAL_RETRY_STATE
    if not isinstance(bundle, SourceDashboardBundle):
        return False
    if codex_root_scope_changed:
        return False
    physical_states: dict[str, SourceDashboardState] = {}
    for source in ("claude", "codex"):
        state = bundle.sources.get(source)
        if not isinstance(state, SourceDashboardState):
            return False
        physical_states[source] = state
    # #862 FIX3b (§5.9): a cold-leg generation never idles under a cut that
    # covers its provider; the bounded source adapter rebuilds it once.
    if any(_tui_cold_leg_retires(source, state)
           for source, state in physical_states.items()):
        return False
    retryable_carrier = False
    for source, state in physical_states.items():
        # #846 §4.6: the retryable carrier is authoritative and must be read
        # for BOTH providers before any broader availability refusal. A real
        # transient metadata generation is partial, so checking availability
        # source-by-source could return on Claude without clearing Codex's
        # armed key. Refuse AND clear each retryable provider at the idle
        # boundary; provider-keyed clearing leaves unrelated deadlines intact.
        health = state.metadata_health
        if health is not None and bool(health.get("retryable")):
            _PARTIAL_RETRY_STATE = clear_partial_retry(
                _PARTIAL_RETRY_STATE, provider=source,
            )
            retryable_carrier = True
    if retryable_carrier or retained_failure:
        return False
    # #1179: a Codex generation missing a failed read's rows is rebuilt until
    # the read succeeds. Claude's are retried by the panel retry record.
    if any(physical_states["codex"].panel_read_failures):
        return False
    settled_codex = False
    for source, state in physical_states.items():
        if source == "codex" and not _tui_codex_dependency_current(
            state, codex_dependency=codex_dependency,
        ):
            # #857: no current provenance, whatever the availability.
            return False
        if (
            source == "codex"
            and now_utc is not None
            and not codex_ingest_degraded
            and _tui_codex_settled_cycle_holds(
                state, codex_dependency=codex_dependency, now_utc=now_utc,
            )
        ):
            # #857: the settled cycle-unavailable generation over unchanged
            # inputs. Its predicate already excludes a failed aggregate fold.
            settled_codex = True
            continue
        # Idle eligibility is provider-generation coherence, deliberately not a
        # hero/quota/sessions age aggregate.
        if (state.availability not in ("ok", "empty")
                or state.freshness != "fresh"
                or state.data is None):
            return False
        # #556 S2 §3.6, gate 1 of 2. A locally caught fold failure leaves an
        # otherwise `ok` and `fresh` provider, so without this leg the bundle
        # would qualify for idle reuse and one transient failure would withhold
        # the aggregate for the life of the process. Falling through here routes
        # to the bounded source-adapter rebuild, which re-folds — at most one
        # rebuild per tick, so it creates no retry loop.
        if aggregate_scope_failed(state):
            return False
    if settled_codex:
        # #857: the exception bypasses `_tui_retain_refused_partial`, so it
        # retires an obsolete Codex key itself (see the active-path twin in
        # `_tui_build_source_bundle`).
        _PARTIAL_RETRY_STATE = clear_partial_retry(
            _PARTIAL_RETRY_STATE, provider="codex",
        )
    return True


def _tui_common_source_range_start(
    daily_panel: Sequence[TuiDailyPanelRow],
    *,
    now_utc: dt.datetime,
    display_tz: dt.tzinfo | None,
) -> dt.datetime:
    """Return the shared provider interval from the already-built daily rows.

    #556 S2 §3.2: the start bound is now resolved by
    ``_cctally_dashboard.resolve_shared_range``, which also owns the exclusive
    upper bound the Claude folds enforce. This wrapper stays because every
    existing caller wants only the start, and because it is the monkeypatch
    surface the source-invalidation tests already use.
    """
    start, _end_exclusive = _cctally().resolve_shared_range(
        daily_panel, now_utc=now_utc, display_tz=display_tz,
    )
    return start


def _tui_publish_final(tick, hub, snap, *, publication="final",
                       monotonic_ns=None, utcnow=None):
    """Publish a tick's closing frame, then close its record (#583 S1 §1.2).

    The order is the contract and it is asserted by spec §7.3: the record is
    written AFTER ``hub.publish`` returns, so a reader that sees a ring entry
    knows the frame reached the hub rather than merely having been built. The
    two clocks are injectable for that gate; production passes neither.

    ``tick`` may be None so a caller outside a tick boundary still publishes.
    """
    hub.publish(snap)
    if tick is None:
        return
    monotonic_ns = monotonic_ns or time.monotonic_ns
    utcnow = utcnow or (lambda: dt.datetime.now(dt.timezone.utc))
    tick.set_publication(publication)
    tick.finish(published_ns=monotonic_ns(), published_at=utcnow().isoformat())


def _tui_build_snapshot(
    *,
    now_utc: dt.datetime | None = None,
    skip_sync: bool = False,
    display_tz_pref_override: "str | None" = None,
    precompute_envelope: bool = False,
    runtime_bind: "str | None" = None,
) -> DataSnapshot:
    """Build once, then perform at most one post-query stats heal/reopen.

    #583 S1 §1.2/§1.3: opens a STANDALONE tick context only when no dashboard
    tick is already open on this thread, so a build made outside a refresh is
    recorded while an A2 partial build nested inside a live refresh is not
    double-counted as a second tick. THREE callers reach it that way — ``tui
    --render-once``, ``cctally-snapshot-measure``, and the dashboard's own
    pre-bind seed on the ``--no-sync`` branch of
    ``_dashboard_initial_snapshot_once``. The spec names only the first two and
    says the A1 seed is outside the tick boundary because "it bypasses
    ``_tui_build_snapshot``"; that is true of the ingesting branch and false of
    the ``--no-sync`` one, which calls straight through here. Recording it is
    right — it is a real build with a real cost — so the surface names the
    class rather than enumerating callers. The
    builder span is installed here as well as at the dashboard's own ``_build``
    wrapper, because those two standalone callers never reach that wrapper and
    would otherwise carry a total duration with no split.
    """
    if _tick_stats.current() is not None:
        return _tui_build_snapshot_impl(
            now_utc=now_utc, skip_sync=skip_sync,
            display_tz_pref_override=display_tz_pref_override,
            precompute_envelope=precompute_envelope,
            runtime_bind=runtime_bind,
        )
    tick = _tick_stats.begin_tick(standalone=True)
    try:
        with tick.build_span():
            snap = _tui_build_snapshot_impl(
                now_utc=now_utc, skip_sync=skip_sync,
                display_tz_pref_override=display_tz_pref_override,
                precompute_envelope=precompute_envelope,
                runtime_bind=runtime_bind,
            )
    except BaseException:
        tick.mark_degraded()
        raise
    finally:
        tick.finish(
            published_ns=time.monotonic_ns(),
            published_at=dt.datetime.now(dt.timezone.utc).isoformat(),
        )
    return snap


@contextlib.contextmanager
def _tui_stats_build_scope():
    """#1199 §4.2: the one allowance a build call may wait for a stats.db
    writer, over all its attempts (the post-heal rebuild included)."""
    access = _tui_store_access()
    with access.stats_beside_writer(access.STATS_BUILD_ALLOWANCE_S):
        yield


@_tui_stats_build_scope()
def _tui_build_snapshot_impl(
    *,
    now_utc: dt.datetime | None = None,
    skip_sync: bool = False,
    display_tz_pref_override: "str | None" = None,
    precompute_envelope: bool = False,
    runtime_bind: "str | None" = None,
) -> DataSnapshot:
    """The build-and-heal body. See ``_tui_build_snapshot`` for the boundary.

    #1156 spec §5.3: the outermost build call owns the panel-retry admission
    (`_tui_panel_retry_claim`), so the stats-heal and cut retries inside it
    are attempts of one call, charged once when it completes.

    #888 S2 §5.5: it is also the outer refresh tick of the unreadable
    quota-identity latch, so every attempt's identity reads (the heal and cut
    retries included) count once, and a nested build counts with its tick."""

    retry_owner = _tui_panel_retry_claim()
    _TUI_QUOTA_IDENTITY_DIAGNOSTICS.begin_tick()
    try:
        try:
            return _tui_build_snapshot_coherent(
                now_utc=now_utc,
                skip_sync=skip_sync,
                display_tz_pref_override=display_tz_pref_override,
                precompute_envelope=precompute_envelope,
                runtime_bind=runtime_bind,
                stats_heal_attempted=False,
            )
        except _StatsSnapshotCorruption as fault:
            # ``_tui_build_snapshot_once`` closes its live stats connection before
            # this boundary. The replacement-capable hook can therefore satisfy
            # the whole-family drain gate, and the retry opens the published family.
            #
            # #496 S3 §6: the heal now DEFERS, and its signal is a
            # `BaseException`. This call sits before the retry's own `except`, so
            # the shared deferral base is caught AT the heal-call boundary and the
            # corruption-typed degraded frame is built directly. The retry must not
            # spin: after deferral the index is still corrupt, so a second attempt
            # would only fail again, and the frame converges on a later tick.
            try:
                _tui_heal_post_query_stats(fault.cause)
            except _cctally().StatsRebuildDeferred as deferred:
                return _tui_stats_retry_degraded_snapshot(
                    now_utc=now_utc or dt.datetime.now(dt.timezone.utc),
                    exc=deferred,
                    precompute_envelope=precompute_envelope,
                    runtime_bind=runtime_bind,
                )
            try:
                return _tui_build_snapshot_coherent(
                    now_utc=now_utc,
                    # The first attempt already completed the one cache ingest plan.
                    skip_sync=True,
                    display_tz_pref_override=display_tz_pref_override,
                    precompute_envelope=precompute_envelope,
                    runtime_bind=runtime_bind,
                    stats_heal_attempted=True,
                )
            except Exception as retry_exc:
                # A fresh opener can still lose a race to damage/maintenance after
                # the heal returns. Corruption on this one retry is a stable,
                # typed degraded frame—not a third attempt or a dashboard crash.
                if not _cctally()._is_sqlite_corruption_error(retry_exc):
                    raise
                return _tui_stats_retry_degraded_snapshot(
                    now_utc=now_utc or dt.datetime.now(dt.timezone.utc),
                    exc=retry_exc,
                    precompute_envelope=precompute_envelope,
                    runtime_bind=runtime_bind,
                )
    finally:
        _TUI_QUOTA_IDENTITY_DIAGNOSTICS.end_tick(
            eligible=_TUI_QUOTA_IDENTITY_DIAGNOSTICS.signature_readable())
        _tui_panel_retry_release(retry_owner)


#: #862 §1 Amendment F1 (F1.3): the providers a retry decides per provider
#: whatever its cut handle holds (``keep_uncovered``'s ``keep``): those the
#: cut handle of its previous attempt covered when that attempt could not
#: install (``CutHandleExpired``). Each keeps its live publication or, with
#: none, is built cold once.
_TUI_KEEP_PLAN: "contextvars.ContextVar[frozenset]" = contextvars.ContextVar(
    "_TUI_KEEP_PLAN", default=frozenset())
#: #862 §1 Amendment F1 (F1.2, F1.5): the cold provider legs one coherent
#: call (``_tui_build_snapshot_coherent``) completed, ``{provider: (state,
#: retraction_seq)}``, so a retry reuses a completed leg through the
#: ordinary provenance gates instead of building it again (at most one cold
#: Codex build per coherent call). None outside a coherent call.
_TUI_COLD_LEGS: "contextvars.ContextVar[dict | None]" = contextvars.ContextVar(
    "_TUI_COLD_LEGS", default=None)
#: #862 §1 Amendment F1 (F1.2): what the current attempt read for a
#: provider its cut did not cover, after the cut handle's release,
#: ``{provider: (signature, dependency)}``: the signature with that
#: provider's data legs as its own snapshot read them, and the #857
#: identity read there. The attempt restamps its snapshot's ``data_version``
#: and dispatch key with them (``_tui_restamp_uncovered``). None outside an
#: attempt.
_TUI_UNCOVERED_READ: "contextvars.ContextVar[dict | None]" = \
    contextvars.ContextVar("_TUI_UNCOVERED_READ", default=None)
#: #862 §5.5 amendment 5a: a build with no next tick (the single build of
#: ``dashboard --no-sync``, ``_tui_single_build``): a pin past its ceiling
#: falls back to the existing bounded cache-only initialization instead of
#: keeping.
_TUI_SINGLE_BUILD: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "_TUI_SINGLE_BUILD", default=False)
#: Set for that fallback: the build opens no cut handle and reads cold.
_TUI_COLD_PLAN: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "_TUI_COLD_PLAN", default=False)
#: #1196 spec §6.6: True around a dashboard refresh's final build when that
#: tick registered a failed walk. The build's cut then never projects (the
#: failed walk's committed prefix), as a build whose own ingest failed does
#: not.
_TUI_WALK_FAILED_BUILD: "contextvars.ContextVar[bool]" = \
    contextvars.ContextVar("_TUI_WALK_FAILED_BUILD", default=False)


#: #1156 spec §5.3: the panel-retry admission of the outermost build call,
#: ``{"reserved": DataSnapshot | None}``: the memo frame this call reserved
#: (its record at ``+inf``) before running a full build, or None. A nested
#: attempt (the stats-heal or cut retry) of a call that reserved runs the
#: full build without idling and is not charged again. None outside a call.
_TUI_PANEL_RETRY_ADMISSION: "contextvars.ContextVar[dict | None]" = \
    contextvars.ContextVar("_TUI_PANEL_RETRY_ADMISSION", default=None)


def _tui_panel_retry_claim():
    """Own the panel-retry admission when no enclosing build call does
    (spec §5.3): returns the token `_tui_panel_retry_release` settles and
    resets, or None for a nested call."""
    if _TUI_PANEL_RETRY_ADMISSION.get() is not None:
        return None
    return _TUI_PANEL_RETRY_ADMISSION.set({"reserved": None})


def _tui_panel_retry_release(token) -> None:
    """End an owned call (spec §5.3): settle the memo after every attempt
    inside it ended, then drop the admission. A nested call does nothing."""
    if token is None:
        return
    try:
        _tui_panel_retry_settle()
    finally:
        _TUI_PANEL_RETRY_ADMISSION.reset(token)


def _tui_panel_retry_reserve(memo_key, memo_snap) -> DataSnapshot:
    """Reserve the memo frame's record before a full build (spec §5.3):
    re-store the memo under its own key with ``not_before = +inf``, so no
    admission overlaps the attempt and an aborted one is still charged."""
    rec = memo_snap.panel_retry
    reserved = dataclasses.replace(
        memo_snap,
        panel_retry=dataclasses.replace(rec, not_before=math.inf))
    _cctally()._load_sibling("_lib_snapshot_cache").store_dispatch_state(
        memo_key, reserved)
    holder = _TUI_PANEL_RETRY_ADMISSION.get()
    if holder is not None:
        holder["reserved"] = reserved
    return reserved


def _tui_panel_retry_gate(ordinary_idle: bool, memo_key, memo_snap) -> bool:
    """Whether a keyed dashboard build idles (#1156 spec §5.3), given
    ``ordinary_idle`` (the existing four idle conditions) and the memo read
    at dispatch. In order:

    1. a nested attempt of a call that reserved never idles (no charge);
    2. an ordinary idle whose memo record is due reserves and builds;
    3. any other ordinary idle idles, as before;
    4. a forced build reserves first when the memo has a record, so an
       aborted forced attempt is charged too.
    """
    holder = _TUI_PANEL_RETRY_ADMISSION.get()
    if holder is not None and holder["reserved"] is not None:
        return False
    rec = (getattr(memo_snap, "panel_retry", None)
           if memo_key is not None else None)
    if ordinary_idle and (
            rec is None or _tui_panel_retry_now() < rec.not_before):
        return True
    if rec is not None:
        _tui_panel_retry_reserve(memo_key, memo_snap)
    return False


def _tui_panel_retry_settle() -> None:
    """Charge the owning call's attempts (spec §5.3): a memo frame whose
    record is pending (``+inf``) — the reserved copy after an attempt that
    installed nothing, or a continuing-episode frame this call installed —
    becomes due 120 s after now, read here, after every attempt ended. A
    clean, due, already settled or reset memo is left alone."""
    sc = _cctally()._load_sibling("_lib_snapshot_cache")
    key, snap = sc.dispatch_state()
    rec = getattr(snap, "panel_retry", None)
    if rec is None or rec.not_before != math.inf:
        return
    sc.store_dispatch_state(key, dataclasses.replace(
        snap, panel_retry=dataclasses.replace(
            rec, not_before=(_tui_panel_retry_now()
                             + _TUI_PANEL_RETRY_INTERVAL_S))))


@contextlib.contextmanager
def _tui_single_build():
    """Mark the builds inside as having no next tick (#862 §5.5 amendment
    5a, *Lifetime*): ``dashboard --no-sync``'s single build."""
    token = _TUI_SINGLE_BUILD.set(True)
    try:
        yield
    finally:
        _TUI_SINGLE_BUILD.reset(token)


def _tui_first_attempt() -> bool:
    """Whether the current build is a coherent call's first attempt, so it
    may still be retried once (#862 §1 Amendment F1, F1.3): neither the
    keep-plan retry nor the cache-only fallback of a build with no next
    tick."""
    return not _TUI_KEEP_PLAN.get() and not _TUI_COLD_PLAN.get()


def _tui_build_attempt(**kwargs) -> DataSnapshot:
    """One attempt of a coherent build: ``_tui_build_snapshot_once`` with
    its own record of what it read uncovered (``_TUI_UNCOVERED_READ``), so a
    discarded attempt's reads never restamp its retry."""
    token = _TUI_UNCOVERED_READ.set({})
    try:
        return _tui_build_snapshot_once(**kwargs)
    finally:
        _TUI_UNCOVERED_READ.reset(token)


def _tui_build_snapshot_coherent(**kwargs) -> DataSnapshot:
    """``_tui_build_snapshot_once``, with the cut handle's pin ceiling and
    the keep plan (#862 §5.5 amendment 5a, *Lifetime*, as §1 Amendment F1,
    F1.2 and F1.3, replaces it).

    A build reads every covered projection and stamp input in its cut
    handle, so no commit can move what it reads and nothing re-verifies.
    The handle is released at the last covered read, before any read of a
    provider the cut does not cover. A build whose protected reads reach
    the 60 s ceiling releases the handle and unwinds (``CutHandleExpired``);
    so does a build whose generation lease is gone at installation
    (``GenerationLeaseLost``) or whose uncovered read moved since the cut
    (``UncoveredReadMoved``). It is then built once more, without
    re-ingesting and without a handle, deciding each provider that handle
    covered on its own (``keep_uncovered``): a live publication is kept
    under its original stamps; a readable ``ready`` provider with none is
    built cold once and published with its actual values; a refilling one
    keeps §5.6's freeze or unavailable state. A cold leg the first attempt
    completed is reused only while its provenance holds (``_TUI_COLD_LEGS``),
    so one call builds the cold Codex leg at most once. The next tick
    builds again. A build with no next tick (``_tui_single_build``) instead
    falls back to the existing bounded cache-only initialization: the cold
    build, with no handle."""
    legs_token = _TUI_COLD_LEGS.set({})
    try:
        try:
            snap = _tui_build_attempt(**kwargs)
        except _cctally_read_model_query.CutHandleExpired as expired:
            kwargs["skip_sync"] = True
            if _TUI_SINGLE_BUILD.get():
                token = _TUI_COLD_PLAN.set(True)
                try:
                    snap = _tui_build_attempt(**kwargs)
                finally:
                    _TUI_COLD_PLAN.reset(token)
            else:
                token = _TUI_KEEP_PLAN.set(frozenset(expired.providers))
                try:
                    snap = _tui_build_attempt(**kwargs)
                finally:
                    _TUI_KEEP_PLAN.reset(token)
    finally:
        _TUI_COLD_LEGS.reset(legs_token)
    # #862 F1.5: a published copy of a charged legacy component (an idle
    # re-clock, a reuse) keeps that component charged while it holds it.
    bundle = getattr(snap, "source_bundle", None)
    sources = getattr(bundle, "sources", None)
    if isinstance(sources, Mapping):
        note_source_states(tuple(sources.values()))
    return snap


def _tui_project_identity_now() -> float:
    """The monotonic clock of the project-identity sweep (a test seam)."""
    return time.monotonic()


def _tui_codex_regroup_selector(buckets: "frozenset"):
    """Select retained Codex entries whose opaque key names a bucket in ``B``.

    #1059 §6.2 step 4. The opaque key is per root, so the stale keys are
    computed once per root an entry carries. An entry whose key came from
    ``git_json`` never matches, because it was not built from a bucket path.
    Over-selection costs a reload, never correctness.
    """
    opaque_project_key = _cctally()._load_sibling(
        "_lib_source_analytics").opaque_project_key
    stale_by_root: "dict[str, frozenset]" = {}

    def select(entry) -> bool:
        if not buckets:
            return False
        root = str(entry.source_root_key)
        stale = stale_by_root.get(root)
        if stale is None:
            stale = frozenset(
                opaque_project_key("codex", root, bucket) for bucket in buckets)
            stale_by_root[root] = stale
        return entry.project_key in stale

    return select


def _tui_revalidate_project_identities(
    *, now_monotonic: "float | None" = None,
) -> int:
    """Run the #1059 project-identity sweep when due; apply its flips.

    Called once per snapshot build, after the single top-of-build ingest and
    before the dispatch read, for every build (the dashboard's periodic,
    ``/api/sync`` and settings builds, and the TUI's). On a successful sweep
    with flips, with ``B`` its stale buckets, in this order: evict every cached
    closed week holding a bucket in ``B`` (totals included); reset the
    current-week slot iff it holds one; reset the whole-envelope memo; force
    the retained Codex entries keyed to a bucket in ``B`` to be re-qualified;
    bump the generation exactly once and record it as the pending regroup
    generation ``G``. The bump leaves the idle path in the same build and
    mismatches the range memo's ``base``, which refolds it cold. Nothing else
    is cleared.

    Cadence retry: a successful due sweep without flips bumps once (and
    records the new ``G``) while a regroup is still pending or Codex
    re-qualification is outstanding, so a regroup whose rebuild failed is
    retried at most once per interval. A failed sweep never bumps; its
    deadline stays due and it retries itself.

    Returns the build generation, read after these steps; the acknowledgement
    at the end of the build compares it with ``G``.
    """
    c = _cctally()
    sc = c._load_sibling("_lib_snapshot_cache")
    now = _tui_project_identity_now() if now_monotonic is None else now_monotonic
    sweep = sc.revalidate_project_identities(
        resolve=c._resolve_project_key, now_monotonic=now)
    if sweep is not None:
        if sweep.flips:
            buckets = sweep.old_buckets
            try:
                sc.evict_projects_env_weeks_for_buckets(buckets)
                sc.reset_projects_env_current_if_holds(buckets)
                c._projects_reset_memo()
                sc.force_codex_accounting_paths(
                    _tui_codex_regroup_selector(buckets))
                sc.bump_generation()
                sc.mark_project_regroup_pending(sc.current_generation())
            except BaseException:
                # The sweep already committed `{fresh}`; without the stale
                # identities back, no later sweep would see this flip and
                # the stale grouping would last until restart. The deadline
                # stays, so the next due sweep retries the whole flip.
                sc.restore_project_identity_flips(sweep)
                raise
        elif (
            sc.project_regroup_pending() is not None
            or sc.codex_accounting_work_outstanding()
        ):
            sc.bump_generation()
            sc.note_project_identity_retry_bump()
            sc.mark_project_regroup_pending(sc.current_generation())
    return sc.current_generation()


def _tui_acknowledge_project_regroup(
    *,
    build_generation: int,
    envelope_built: bool,
    published_claude=None,
    claude_published_current: bool = True,
    dashboard: bool,
) -> None:
    """Clear the pending regroup generation ``G`` once this build published it.

    (a) Every path: this build constructed the projects envelope without an
    exception, and its build generation (read right after the sweep) is at
    least ``G``. (b) The dashboard path also requires that the published
    Claude source is the one this build constructed or reused at its own
    input version (``claude_published_current``), that its aggregate scope
    did not fail, and that the range memo committed under a generation at
    least ``G`` (its ``base[3]``), which needs both of its folds to succeed.
    A build that fails any condition leaves ``G`` set for the cadence retry.
    """
    sc = _cctally()._load_sibling("_lib_snapshot_cache")
    pending = sc.project_regroup_pending()
    if pending is None:
        return
    if not envelope_built or build_generation < pending:
        return
    if dashboard:
        if not claude_published_current or published_claude is None:
            return
        if aggregate_scope_failed(published_claude):
            return
        committed = sys.modules[
            "_cctally_dashboard"].committed_range_aggregate_generation()
        if committed is None or committed < pending:
            return
    sc.acknowledge_project_regroup()


def _tui_card_five_hour_milestones(conn: sqlite3.Connection, cw) -> list[dict]:
    """The five-hour milestones of the block ``cw`` displays."""
    win_key = None
    acct_key = None
    block_id = None
    if cw is not None and isinstance(cw.five_hour_block, dict):
        win_key = cw.five_hour_block.get("five_hour_window_key")
        # #834 S1 (#836): the internal selector fields
        # `_select_current_block_for_envelope` carries. They are
        # stripped before publication (see `_five_hour_block_wire`),
        # so the wire shape is unchanged. `_block_id` is the precise
        # selector; `_account_key` scopes the window-key fallback,
        # which is what a stubbed or pre-#836 block dict takes.
        acct_key = cw.five_hour_block.get("_account_key")
        block_id = cw.five_hour_block.get("_block_id")
    return _tui_build_five_hour_milestones(
        conn, win_key, acct_key, block_id=block_id)


def _tui_quota_rate_change(conn, account_key):
    """Only a clean, unsuperseded transition in this calibration bucket."""
    qcal = _cctally()._load_sibling("_cctally_quota_calibration")
    model = _cctally()._load_sibling("_cctally_quota_model")
    state = model.read_stored_state_readonly()
    if state is None:
        return None
    return qcal.clean_active_rate_change(
        account_key, regimes=model.stored_regimes(state, account_key),
        stats_conn=conn)


def _tui_displayed_rate_change(conn, cw):
    """The rate change of the account the card ``cw`` shows (#1038): the
    merged bucket's with one account, and none with several and no card or an
    unattributed one."""
    qcal = _cctally()._load_sibling("_cctally_quota_calibration")
    usable, account_key = qcal.rate_change_account(
        conn, getattr(cw, "account_key", None))
    return _tui_quota_rate_change(conn, account_key) if usable else None


def _tui_build_claude_account_weeks(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    *,
    cw: "TuiCurrentWeek | None",
    percent_milestones: list,
    five_hour_milestones: list,
    week_index: list,
    failed_legs: "frozenset[str]",
    index_legs: "tuple | None",
    skip_sync: bool,
    capture_failure,
) -> "tuple[TuiClaudeAccountWeek, ...]":
    """One `TuiClaudeAccountWeek` per Claude account, in roster order (#960).

    Empty below the R8 threshold. The account of the build's own card ``cw``
    reuses that card and its three legs, so its child cannot disagree with
    `current_week`; any of them in ``failed_legs`` fails its child without a
    second attribution. Every other account is read here under the legs' own
    names (``capture_failure``, which raises control flow and stats
    corruption), and one account's failure never touches another's child.
    """
    try:
        if not _decorated_claude(conn):
            return ()
        roster = claude_account_roster(conn)
    except Exception as exc:
        # Without the roster no child can be named; the leg retries it. The
        # card reads the same gate, so its failure is not attributed twice.
        if "current-week" not in failed_legs:
            capture_failure("current-week", "stats", exc)
        return ()
    import _cctally_milestone_history as _mh_memo
    build_index = sys.modules["cctally"].build_claude_week_index
    index_store = str(_cctally_core.DB_PATH)

    def past_cycles(key: str, legs) -> tuple:
        return tuple(_mh_memo.memoized_claude_week_index(
            build_index, conn, legs=legs, store=index_store, account_key=key,
            now_utc=now_utc, past_only=True))

    def child(key: str, label: str) -> TuiClaudeAccountWeek:
        if key == UNATTRIBUTED:
            return TuiClaudeAccountWeek(key, label, "unattributed")
        failed = TuiClaudeAccountWeek(key, label, "build_failed")
        owned = (cw is not None and getattr(cw, "account_decorated", False)
                 and cw.account_key == key)
        if owned and failed_legs & {
                "milestones", "five-hour-milestones", "week-index"}:
            return failed
        leg, database = "current-week", "stats_or_cache"
        reading_errors: list[Exception] = []
        try:
            card = cw if owned else _tui_build_account_current_week(
                conn, now_utc, key, skip_sync=skip_sync,
                reading_errors=reading_errors, current_only=True)
            if card is None or not _tui_week_holds(card, now_utc):
                leg, database = "week-index", "stats"
                # The owner's memo entry holds its full index, so its
                # past-cycles one is built directly rather than swapped in.
                return TuiClaudeAccountWeek(
                    key, label, "no_current_reading",
                    week_index=past_cycles(key, None if owned else index_legs))
            if owned:
                return TuiClaudeAccountWeek(
                    key, label, "available", card, tuple(percent_milestones),
                    tuple(five_hour_milestones), tuple(week_index))
            leg, database = "milestones", "stats"
            crossings = _tui_build_percent_milestones(
                conn, account_key=key, cycle_scope=card.cycle_scope)
            leg = "five-hour-milestones"
            block_crossings = _tui_card_five_hour_milestones(conn, card)
            leg = "week-index"
            index = _mh_memo.memoized_claude_week_index(
                build_index, conn, legs=index_legs, store=index_store,
                account_key=key, cycle_scope=card.cycle_scope)
            return TuiClaudeAccountWeek(
                key, label, "available", card, tuple(crossings),
                tuple(block_crossings), tuple(index))
        except Exception as exc:
            capture_failure(leg, database, exc)
            return failed
        finally:
            for exc in reading_errors:
                capture_failure("current-week-reading", "stats_or_cache", exc)

    def with_forecast(week):
        # Outside child()'s try block so capture_failure can propagate
        # corruption and control flow without a second attribution.
        if week.state != "available":
            return week
        try:
            view = _cctally().build_forecast_view(
                conn, now_utc=now_utc, targets=(100, 90), skip_sync=True,
                account_key=week.account_key, account_card=week.current_week)
        except Exception as exc:
            capture_failure("forecast", "stats_or_cache", exc)
            return dataclasses.replace(week, forecast_failed=True)
        marker = None
        try:
            marker = _tui_quota_rate_change(conn, week.account_key)
        except Exception as exc:
            capture_failure("quota_rate_change", "calibration", exc)
        return dataclasses.replace(week, forecast_view=view, quota_rate_change=marker)

    return tuple(with_forecast(child(key, label)) for key, label in roster)


def _tui_week_index_legs(sig) -> "tuple | None":
    """The dispatch-signature legs that certify the Claude week index (#862
    §6 H2): every stats input it reads. ``None`` (never reuse) without a
    signature or on an untrusted content revision (a fresh nonce)."""
    if sig is None:
        return None
    revision = sig.claude_content_revision
    if not isinstance(revision, str) or revision.startswith("?"):
        return None
    return (sig.max_wus_id, tuple(sig.reset_sig), revision,
            sig.claude_weekly_retired_digest, sig.accounts_digest)


def _tui_build_snapshot_once(
    *,
    now_utc: dt.datetime | None = None,
    skip_sync: bool = False,
    display_tz_pref_override: "str | None" = None,
    precompute_envelope: bool = False,
    runtime_bind: "str | None" = None,
    stats_heal_attempted: bool,
) -> DataSnapshot:
    """Single-shot build of a DataSnapshot from the DB + cache.

    Runs in the sync thread. Catches exceptions per sub-build and records
    them on `last_sync_error` so the UI can surface them without crashing.

    ``display_tz_pref_override`` (F3): a canonical tz token (``"local"``
    / ``"utc"`` / IANA name) that overrides ``config.display.tz`` for
    the lifetime of this build. Used by ``cmd_dashboard`` when ``--tz``
    is supplied so the in-memory zone wins over the persisted config
    without modifying it. ``None`` means "respect config".

    ``precompute_envelope`` (#268 M4, spec §6): when True, precompute the
    dashboard envelope's doctor / config / update-state reads once here (on
    the sync thread, doctor behind a short-TTL memo) and attach them to
    ``DataSnapshot.doctor_payload`` / ``.envelope_precompute`` so
    ``snapshot_to_envelope`` stays a pure renderer. Set True ONLY by the
    DASHBOARD callers (the sync-thread rebuild + the initial snapshot); the
    terminal TUI leaves it False so it never forks the `security` keychain
    subprocess it doesn't render. ``runtime_bind`` is the actual host the
    dashboard bound to, threaded into the doctor gather so
    ``safety.dashboard_bind`` reflects the running state.
    """
    import time
    now_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    # #276 perf: reset any prior tree on this thread, then bracket the whole
    # snapshot build as the "snapshot" root phase. Opened via the context-
    # manager protocol so the long body below is not reindented; closed +
    # stashed at each return. Near-noop when CCTALLY_PERF_TRACE is unset.
    _perf.reset_thread()
    _p_snapshot = _perf.phase("snapshot")
    _p_snapshot.__enter__()
    # Read config ONCE per rebuild and reuse it for the display-tz resolution
    # here AND the envelope precompute below (#268 M4) — the envelope used to
    # call ``load_config()`` twice per SSE client per tick.
    raw_config = load_config()
    # Resolve the display tz once per snapshot so labels rendered into
    # BlocksPanelRow / future panel rows share a single zone with the
    # envelope's `display` block. Routed through the shared
    # `_resolve_display_tz_obj` helper so this site, `_compute_display_block`,
    # and `_handle_get_block_detail` share identical fallback semantics
    # (one-shot stderr warning on local-resolution failure). Not threaded
    # into label-FOR-LOOKUP paths like `_aggregate_monthly` keys (out of
    # scope for Task 11).
    _build_display_tz = _resolve_display_tz_obj(
        _apply_display_tz_override(raw_config, display_tz_pref_override)
    )
    # #787 / #861 spec 5.12, AD21: the build's owner phase, then a stats
    # reader for the narrowed reads (`_tui_build_owner_phase`); an owner
    # connection only for a caller with no established authority.
    # #1216 §5.7: a no-ingest owner cache open the classifier finds
    # redundant is deferred into `deferred_owner_open`, for this build's own
    # doctor precompute only.
    deferred_owner_open: list = []
    deferral_token = _TUI_OWNER_PHASE_DEFERRAL.set(deferred_owner_open)
    # #1199 §4.3: a busy owner open has waited longer than the build's whole
    # allowance, so it ends the build as a refused read of its own would: it
    # is raised again inside the `try` whose handler settles that.
    busy_open = None
    try:
        try:
            narrow, conn = _tui_build_owner_phase(skip_sync=skip_sync)
        finally:
            _TUI_OWNER_PHASE_DEFERRAL.reset(deferral_token)
        if conn is None:
            conn = open_db()
    except _cctally()._cctally_db.StatsDbBusyError as exc:
        narrow, conn, busy_open = False, None, exc
    build_query = _TuiBuildQueryScope(precompute_envelope=precompute_envelope)
    build_query_token = None
    build_cut_token = None
    cut_handle = None
    # #1156 spec §5.3: a direct caller with no enclosing build call owns the
    # panel-retry admission itself; inside `_tui_build_snapshot_impl` this
    # is None and the outermost call settles.
    retry_owner = _tui_panel_retry_claim()
    doctor_outcome = None
    envelope_outcome = None
    errors: list[str] = []
    sync_failures: list[SyncFailureAttribution] = []
    try:
        if busy_open is not None:
            try:
                raise busy_open
            finally:
                busy_open = None    # its traceback holds this frame (#1104)

        def capture_failure(
            leg: str,
            database: str,
            exc: Exception,
        ) -> None:
            _tui_capture_sync_failure(
                conn,
                errors,
                sync_failures,
                leg=leg,
                database=database,
                exc=exc,
                stats_heal_attempted=stats_heal_attempted,
            )

        cw: TuiCurrentWeek | None = None
        fc: Any | None = None
        trend: list[TuiTrendRow] = []
        sessions: list[TuiSessionRow] = []
        milestones: list[TuiPercentMilestone] = []
        history: list[TuiTrendRow] = []
        weekly_periods: list[WeeklyPeriodRow] = []
        monthly_periods: list[MonthlyPeriodRow] = []
        blocks_panel: list[BlocksPanelRow] = []
        blocks_panel_anchors: "tuple | None" = None
        daily_panel:  list[DailyPanelRow]  = []
        alerts: list[dict] = []
        alert_diagnostics: tuple = ()
        meter_rate_changes: list[dict] = []
        quota_rate_change: "dict | None" = None
        # ── Sync-once (spec §4, #268) ──────────────────────────────────
        # Ingest new JSONL bytes into the cache EXACTLY ONCE at the top of
        # the rebuild, then read every builder with skip_sync=True (pure
        # SQLite reads). Before this, each of the ~8 wide builders called
        # get_entries(..., skip_sync=False) which ran its own sync_cache —
        # ~8-10 redundant whole-tree globs + per-file stats per rebuild,
        # the CPU-side cost that pegs a core on a large instance.
        #
        # The caller's skip_sync flag expresses the --no-sync intent:
        # honor it by gating ONLY this top-of-rebuild ingest. Downstream
        # builders always read pure regardless (skip_sync is reassigned to
        # True below), so --no-sync means "no ingest, still read".
        do_ingest = not skip_sync
        claude_ingest_contended = False
        claude_ingest_failed = False
        codex_ingest_contended = False
        codex_ingest_failed = False
        # #1108: this build's own Codex ingest result, when it ran one.
        codex_sync_stats = None
        _tick = _tick_stats.current()
        with _perf.phase("sync") as _p_sync:
            _p_sync.set_meta(ingest=do_ingest)
            if do_ingest:
                # #583 S1 §1.3: the internal-sync ingest span, for the direct
                # build path (`tui --render-once`, `cctally-snapshot-measure`).
                # Bracketed rather than a `with` block so the body below is not
                # reindented; a leaked span is closed by `TickContext.finish`.
                _ingest_span = (
                    _tick.ingest_span() if _tick is not None else None
                )
                if _ingest_span is not None:
                    _ingest_span.__enter__()
                try:
                    cache_conn = _cctally().open_cache_db()
                    cache_mod = _cctally()._load_sibling("_cctally_cache")
                    try:
                        def _claude_leg(active_conn):
                            try:
                                return _discovery_sync(
                                    active_conn, "claude", "accounting",
                                    role="one_shot",
                                    sync_fn=lambda conn, **kw: sync_cache(
                                        conn, **kw),
                                ).stats, None
                            except sqlite3.DatabaseError as exc:
                                if cache_mod._cctally_db_sib._is_sqlite_corruption_error(
                                    exc
                                ):
                                    raise
                                return None, without_tracebacks(exc)
                            except Exception as exc:
                                return None, without_tracebacks(exc)

                        operations = [_claude_leg]
                        operation_origins = ["view_model.claude.sync"]
                        if precompute_envelope:
                            def _codex_leg(active_conn):
                                try:
                                    return _discovery_sync(
                                        active_conn, "codex", "accounting",
                                        role="one_shot",
                                        sync_fn=lambda conn, **kw: (
                                            sync_codex_cache(conn, **kw)),
                                    ).stats, None
                                except sqlite3.DatabaseError as exc:
                                    if cache_mod._cctally_db_sib._is_sqlite_corruption_error(
                                        exc
                                    ):
                                        raise
                                    return None, without_tracebacks(exc)
                                except Exception as exc:
                                    return None, without_tracebacks(exc)

                            operations.append(_codex_leg)
                            operation_origins.append("view_model.codex.sync")

                        results, cache_conn = (
                            cache_mod._run_cache_plan_with_recovery(
                                cache_conn,
                                tuple(operations),
                                origins=tuple(operation_origins),
                            )
                        )
                        claude_ingest, claude_error = results[0]
                        if claude_error is None:
                            claude_ingest_contended = bool(
                                getattr(claude_ingest, "lock_contended", False)
                            )
                        else:
                            claude_ingest_failed = True
                            capture_failure(
                                "sync-cache", "cache", claude_error
                            )
                        if precompute_envelope:
                            codex_ingest, codex_error = results[1]
                            if codex_error is None:
                                codex_sync_stats = codex_ingest
                                codex_ingest_contended = bool(
                                    getattr(codex_ingest, "lock_contended", False)
                                )
                            else:
                                codex_ingest_failed = True
                                capture_failure(
                                    "sync-codex-cache", "cache", codex_error
                                )
                    finally:
                        cache_conn.close()
                except _TuiStoreRefusalPending:
                    # #787 / #861 5.11: a leg above recorded a refusal that
                    # ends the build; never record the signal as a leg.
                    raise
                except Exception as exc:
                    claude_ingest_failed = True
                    if precompute_envelope:
                        codex_ingest_failed = True
                    capture_failure("sync-cache-open", "cache", exc)
                if _ingest_span is not None:
                    _ingest_span.__exit__(None, None, None)
        # #787 / #861 spec 5.11: the failures recorded from here on are the
        # build's reads; one naming a database makes the frame incoherent
        # (`store_leg_failed`). A failed refresh above leaves the reads, and
        # so the frame, intact.
        read_failures_start = len(sync_failures)
        # ---- #268 M4: doctor / config / update-state precompute (spec §6) ----
        # Precompute the envelope's doctor / config / update-state reads ONCE
        # here (dashboard callers only), so `snapshot_to_envelope` stays a pure
        # renderer that never forks `security` / reads config.json per SSE
        # client per tick. AD28: both precomputes are owner work, at
        # `process`, outside the narrowed reads. #862 §5.5 amendment 5a: and
        # before the build's cut handle opens, since no owner step runs
        # inside it; the full and idle paths settle the outcomes below (a
        # failure is recorded on `last_sync_error` where they publish it).
        if precompute_envelope:
            with _tui_owner_precompute_scope():
                # #1216 §5.7: a memo miss runs the deferred owner open first.
                deferred_token = _TUI_DEFERRED_CACHE_OWNER_OPEN.set(
                    deferred_owner_open[0] if deferred_owner_open else None)
                try:
                    with _perf.phase("doctor"):
                        doctor_outcome = _tui_precompute_outcome(
                            _tui_precompute_doctor_payload, now_utc,
                            runtime_bind)
                finally:
                    _TUI_DEFERRED_CACHE_OWNER_OPEN.reset(deferred_token)
                with _perf.phase("envelope.precompute"):
                    envelope_outcome = _tui_precompute_outcome(
                        _tui_precompute_envelope_config, raw_config)
        # #862 T9 (§5.5): project after this build's own ingest and BEFORE any
        # read, then open the build's cut handle at the owner's authority,
        # before the build narrows to `query`. A build that ingested nothing
        # here (the dashboard tick projects between its own ingest and this
        # build; `--no-sync` never projects) only captures. Its own phase:
        # projection and the capture are store work that would otherwise
        # land in the root's unattributed remainder.
        serving_decisions = None
        with _perf.phase("read_model"):
            # #862 T11: a build whose own ingest failed does not project: the
            # projector's open would retry the store the failure named.
            if do_ingest and not (claude_ingest_failed
                                  or codex_ingest_failed):
                import _cctally_read_model_owner
                _cctally_read_model_owner.owner_tick()
            # #862 T11 (§5.6): which providers this build serves frozen (or
            # unavailable) because their base rows are being refilled; owner
            # work, before the cut handle opens and the build narrows. The
            # TUI decides on the same terms as the dashboard (#862 F5).
            serving_decisions = _tui_serving_owner_phase(now_utc)
            # #862 §5.5 amendment 5a: the last owner step. It ends with the
            # build's cut handle open (one held cache.db snapshot, the cut
            # read in it); from here to its release before installation no
            # owner step runs, and every projection and stamp read of the
            # build reads in that snapshot.
            build_cut_token = _tui_install_build_cut()
            cut_handle = _cctally_read_model_query.opened_handle()
            # §5.5 step 3: a provider the handle's cut does not cover although
            # it has a compatible ready generation is kept at its last
            # coherent publication (no store work).
            serving_decisions = _tui_keep_uncovered(
                serving_decisions, cut_handle)
            # #1196 §6.2: a provider whose refresh walk failed is served its
            # retained generation in place of any other decision, a rebuild
            # freeze included, on every attempt (keep-plan and straddle
            # retries rebuild through here). No store work.
            if serving_decisions is not None:
                import _cctally_read_model_serving
                serving_decisions = _cctally_read_model_serving.with_failed(
                    serving_decisions)
        # #787 / #861 spec 5.12: the refresh is done; the rest of the build
        # reads under `query(interactive)` until the `finally` below leaves
        # it, before any post-query heal.
        if narrow:
            build_query.enter()
            build_query_token = _TUI_BUILD_QUERY.set(build_query)
        # Force pure reads for every view builder below, independent of the
        # caller's flag: the single ingest above is the only glob per tick.
        skip_sync = True
        # ── #1059: project-identity sweep (cadence-gated, every build) ──
        # After the ingest and BEFORE the dispatch read, so a filesystem-only
        # flip bumps the generation this build's dispatch key reads and the
        # regroup is published by this same build. Outside the
        # `precompute_envelope` branch and not gated on the caller's
        # `skip_sync`: an `/api/sync`, settings or TUI build sweeps when due.
        # `regroup_build_generation` is read once here, before any envelope
        # construction, and is what the acknowledgement compares with `G`.
        # Its own phase: a due sweep re-resolves every registered spelling
        # through the git-root resolver, which is filesystem work that grows
        # with the project corpus and would otherwise land in the root's
        # unattributed remainder.
        with _perf.phase("project_identity"):
            try:
                regroup_build_generation = _tui_revalidate_project_identities()
            except Exception as exc:
                capture_failure("project-identity", "other", exc)
                regroup_build_generation = _cctally()._load_sibling(
                    "_lib_snapshot_cache").current_generation()
        projects_envelope_built = False
        # The out-parameter of `_tui_build_source_bundle`: whether the Claude
        # source it published is current for this build (#1059 ack (b)).
        source_attempt: dict[str, bool] = {}
        # ── #269 M3.1: shared per-weekref immutable-cost cache (spec §4/§6) ──
        # Gated OFF by default; flipped ON only on the dashboard sync-thread
        # NON-IDLE path below, AFTER the once-per-rebuild `reconcile_weekref_cache`
        # has run. Off ⇒ the trend / weekly-history / forecast builders compute
        # per-closed-week cost directly (CLI / TUI byte-identical). B2 (the
        # cache-report per-day cache) was DROPPED at the M2.0 byte-identity gate
        # (by_project net_usd is not associative across the day partition — see
        # the spec §5 finding note), so only the weekref cache is wired here.
        use_weekref_cost_cache = False
        # ── #269 M4.5: projects-envelope per-(project, week) cache (spec §14) ──
        # Same gating as the weekref cache: OFF by default, flipped ON only on
        # the dashboard sync-thread NON-IDLE path after the once-per-rebuild
        # `reconcile_projects_env_cache` succeeds. Off ⇒ `_build_projects_envelope`
        # does the full-window walk (CLI / drill / test byte-identical).
        use_projects_env_cache = False
        # ── #272: cache-report per-day cache (spec §5/§6) ───────────────────
        # Same gating: OFF by default, flipped ON only on the dashboard
        # sync-thread NON-IDLE path after the once-per-rebuild
        # `reconcile_cache_report_cache` succeeds. Off ⇒ `build_cache_report_snapshot`
        # fetches + folds the full 14d window every tick (byte-identical to the
        # cached path). A failed/absent reconcile falls back to full recompute.
        use_cache_report_cache = False
        # ── Three-path dispatch — idle short-circuit (spec §3, #268 M5.1) ──
        # Compute the composite data-version signature (cheap MAX(id) descents
        # over cache.db + stats.db + the reset-event change-signal + the
        # generation counter). When it is UNCHANGED versus the last published
        # rebuild AND no wall-clock day/week/month boundary has rolled over,
        # take the IDLE path: reuse the prior snapshot's heavy period/session
        # rows and re-patch ONLY the time-derived fields + doctor-on-TTL, then
        # return — NO re-aggregation, so an idle dashboard sits near 0% CPU.
        # Dashboard-only (``precompute_envelope``) + sync-thread-only, mirroring
        # the Group A / session cache gating; the shared ``(signature,
        # snapshot)`` memo lives in ``_lib_snapshot_cache`` (single-writer here).
        # The signature is computed AFTER the top-of-rebuild ingest so a fresh
        # tail-ingested row is reflected before the idle decision is made.
        def unread_providers():
            """The providers this build does not know to be without data
            (#1146 §6.9): a failed or contended ingest, or a refill."""
            frozen = (serving_decisions.frozen_states()
                      if serving_decisions is not None else None) or {}
            if claude_ingest_failed or claude_ingest_contended or "claude" in frozen:
                yield "claude"
            if codex_ingest_failed or codex_ingest_contended or "codex" in frozen:
                yield "codex"

        dispatch_key = None
        # #862 H2: read by the week index memo, set by the dispatch read.
        dispatch_sig = None
        # #1050: `(dispatch_sig, its ContentRevision)`, set with the dispatch
        # read below; `None` when no dispatch identity was established.
        claude_input_identity = None
        # #300: the change signal surfaced on the dashboard envelope. Empty
        # unless a dispatch signature is computed below (the non-precompute /
        # TUI path never consumes it). The idle short-circuit carries the prior
        # value forward via ``dataclasses.replace`` (idle ⇒ signature unchanged).
        data_version = ""
        prior_source_bundle: SourceDashboardBundle | None = None
        _sc = None
        prior_key = None
        prior_snap = None
        # #1050: this tick's resolved Codex tier, captured with the dispatch
        # read below (`None` off the dashboard path, which builds no sources).
        codex_speed = None
        # #1108 spec §3.2: this tick's current-root read scope, resolved
        # before the dispatch comparison (`None` off the dashboard path), and
        # the evidence the source build re-checks it with.
        codex_read_scope = None
        codex_read_evidence = None
        if precompute_envelope:
            # The last published provider generation is independently useful
            # when calculating today's signature fails.  Read it before the
            # new digest so an identity/build failure can retain the complete
            # old bundle rather than publishing a missing replacement.
            try:
                _sc = _cctally()._load_sibling("_lib_snapshot_cache")
                prior_key, prior_snap = _sc.dispatch_state()
                # #583 S1 §1.1: cold versus warm. A build with no prior
                # dispatch memo has nothing to reuse, so it pays the whole
                # source construction; the flag is sticky across the refresh,
                # because one cold build makes the tick a cold tick.
                if _tick is not None:
                    _tick.set_cold(prior_snap is None)
                if prior_snap is not None:
                    prior_source_bundle = getattr(prior_snap, "source_bundle", None)
            except Exception as exc:
                capture_failure("prior-source-bundle", "other", exc)
            dispatch_sig = None
            dispatch_retractions = None
            # #1050: the content revision read with `dispatch_sig`, or `None`.
            dispatch_content_revision = None
            # #857: the Codex quota-dependency identity, read on the
            # signature's own cache handle. An unreadable identity is `None`.
            codex_dependency = None
            # #1015 spec 5.4: the calibration dependency, read on this tick's
            # own stats connection (`_tui_read_calibration_dependency`).
            calibration_dependency = None
            # #1050: the same pricing selector goes into the dispatch key,
            # Codex construction and every cycle stamp. Request tiers are
            # covered by the accounting revision.
            with _perf.phase("signature"):
                codex_speed = _tui_resolve_codex_speed()
                try:
                    codex_read_scope, codex_read_evidence = (
                        _tui_resolve_codex_read_scope_evidence(
                            codex_sync_stats))
                except _TuiStoreRefusalPending:
                    raise
                except Exception as exc:
                    capture_failure("codex-read-scope", "cache", exc)
                    codex_read_scope = None
                    codex_read_evidence = None
                try:
                    _revision_sink: list = []
                    dispatch_sig, codex_dependency = (
                        _tui_compute_dispatch_signature(
                            conn, with_codex_dependency=True,
                            revision_sink=_revision_sink,
                        )
                    )
                    # #1050 spec 4.5 items 1 and 3: the content revision this
                    # dispatch read certified, the second half of the Claude
                    # input identity every source build below is passed. An
                    # unreadable one is recorded like any failed dispatch leg,
                    # and its nonce leg already keeps the tick off the idle path.
                    if _revision_sink:
                        dispatch_content_revision, _revision_error = (
                            _revision_sink[0])
                        if _revision_error is not None:
                            capture_failure(
                                "dispatch-signature", "stats_or_cache",
                                _revision_error)
                    calibration_dependency = (
                        _tui_read_calibration_dependency(conn))
                    # #888 S2 §5.5: the tick's identity reads count only
                    # when its dispatch signature was readable.
                    _TUI_QUOTA_IDENTITY_DIAGNOSTICS.note_signature_readable()
                except _TuiStoreRefusalPending:
                    # #787 / #861 5.11: the revision refusal recorded above
                    # ends the build; the handlers below would record it as
                    # a generic dispatch failure and build on.
                    raise
                except QuotaProjectionIncomplete as exc:
                    # #496 S5b §4.7: ahead of the generic handler on purpose.
                    # Below it the refusal is sanitized into a generic
                    # stats-or-cache failure, which names no cause and no
                    # remedy; the message this leg records carries both.
                    capture_failure("quota-projection", "other", exc)
                    dispatch_sig = None
                    codex_dependency = None
                except Exception as exc:
                    capture_failure("dispatch-signature", "stats_or_cache", exc)
                    dispatch_sig = None
                    codex_dependency = None
            # #1050 spec 4.5 item 3: the identity under which every Claude
            # input this tick supplies to a source build is assembled — the
            # legacy snapshot and Projects envelope below, or on the idle path
            # the prior snapshot's values, whose stored key equals this read.
            claude_input_identity = (
                (dispatch_sig, dispatch_content_revision)
                if dispatch_sig is not None
                and dispatch_content_revision is not None else None
            )
            if dispatch_sig is not None:
                # The idle decision keys on the DB signature AND a render key
                # that captures the config-derived inputs the composite
                # signature does NOT cover (spec §3 is DB-only): the resolved
                # display-tz override + the full raw config (display.tz,
                # alerts_settings, budget, dashboard prefs). A `POST /api/settings`
                # edit advances neither `MAX(id)` nor the reset legs, so without
                # this a settings change would idle-serve the stale envelope; a
                # render-key change forces a full rebuild that re-buckets the
                # calendar builders (their Group A cache already keys tz) and
                # refreshes every config-derived envelope block.
                render_key = _tui_render_key(
                    display_tz_pref_override, raw_config)
                # #862 T11: a frozen build never idles past the end of its
                # freeze (only while one is served, so other keys keep their
                # bytes).
                if serving_decisions is not None \
                        and serving_decisions.identity():
                    render_key = (*render_key, serving_decisions.identity())
                # #857: the Codex quota-dependency identity — the dedicated
                # quota change ledger, the attribution revision, the projection
                # certificate and the cache file's identity, none of which the
                # signature above carries. It rides the dispatch KEY rather
                # than `SnapshotSignature`, so the published `data_version`
                # bytes and the signature's own contract are unchanged. `None`
                # (an unreadable identity) is a value like any other here; the
                # idle gate is what refuses to idle any Codex generation on it.
                # #1015 spec 5.4: the calibration dependency — the sidecar's
                # file identity and the correction-lineage and supersession
                # digests — rides the key on the same terms, so a refit, a
                # recorded attempt, a completed correction batch or a
                # supersession leaves the idle path and rebuilds the forecast
                # and the rate-change array on the next tick.
                # #1050 spec 4.7: the resolved Codex tier is the fifth element;
                # whole-key equality is the idle gate and the snapshot memo
                # treats the key as opaque.
                # #1108 spec §3.2: the read scope's identity is the sixth
                # element, so a filesystem-only recognition flip never idles.
                dispatch_key = (
                    dispatch_sig, render_key, codex_dependency,
                    calibration_dependency, codex_speed,
                    _tui_codex_root_scope_identity(codex_read_scope),
                )
                # #300: carry the change signal onto the non-idle snapshot built
                # below. (The idle path returns `idle_snap`, which inherits the
                # prior — equal, since idle ⇒ signature unchanged — value.)
                # #862 F14 (§5.10): a provider served in place keeps the
                # legs its publication was built at.
                dispatch_retractions = _tui_captured_retractions(dispatch_sig)
                data_version = _snapshot_data_version(
                    *(serving_decisions.published(
                        dispatch_sig, dispatch_retractions)
                      if serving_decisions is not None
                      else (dispatch_sig, dispatch_retractions)))
                ordinary_idle = (
                        not _TUI_IDLE_VETO[0]
                        and prior_snap is not None and prior_key is not None
                        and dispatch_key == prior_key
                        and not any(
                            failure.database == "stats" and failure.corruption
                            for failure in getattr(
                                prior_snap, "sync_failures", ()
                            )
                        )
                        and not _snapshot_period_rolled_over(
                            prior_snap, now_utc, _build_display_tz)
                        # #836 spec 5.7 item 2: evidence the prior build
                        # excluded by its as-of is eligible now.
                        and not _tui_evidence_matured(prior_snap, now_utc))
                # #1156 spec §5.3: a due panel retry of the memo frame turns
                # an ordinary idle into a full build, and every full build
                # reserves the memo's record while an episode is open.
                if _tui_panel_retry_gate(ordinary_idle, prior_key, prior_snap):
                    with _perf.phase("idle-decision") as _p_idle:
                        idle_snap = _tui_build_idle_snapshot(
                            prior_snap, now_utc=now_utc,
                            precompute_envelope=precompute_envelope,
                            runtime_bind=runtime_bind, raw_config=raw_config,
                            display_tz_pref_override=display_tz_pref_override,
                            source_stats_conn=conn,
                            failures=sync_failures,
                            stats_heal_attempted=stats_heal_attempted,
                            source_display_tz_name=(
                                getattr(_build_display_tz, "key", None)
                                if _build_display_tz is not None else None
                            ),
                            source_display_tz=_build_display_tz,
                            codex_ingest_contended=codex_ingest_contended,
                            codex_ingest_failed=codex_ingest_failed,
                            claude_ingest_contended=claude_ingest_contended,
                            claude_ingest_failed=claude_ingest_failed,
                            errors=errors,
                            codex_dependency=codex_dependency,
                            claude_input_identity=claude_input_identity,
                            codex_speed=codex_speed,
                            codex_root_scope=codex_read_scope,
                            codex_scope_evidence=codex_read_evidence,
                            frozen_sources=(
                                serving_decisions.frozen_states()
                                if serving_decisions is not None else None),
                            owner_precomputes=(doctor_outcome,
                                               envelope_outcome),
                        )
                        # #862 §5.5 amendment 5a: the adapter's source build
                        # was the last read in the cut handle; it ends here,
                        # before the readiness bracket and the memo.
                        with _tui_post_release_read() as open_read:
                            _tui_release_cut_handle(_p_idle)
                            _tui_revalidate_cut_leases(open_read)
                            # #862 §1 Amendment F1 (F1.2): a Codex the adapter
                            # built from its own read after the release names
                            # that read's legs.
                            restamped_sig, codex_dependency, dispatch_key = (
                                _tui_restamp_uncovered(
                                    dispatch_sig, codex_dependency,
                                    dispatch_key))
                            if restamped_sig is not dispatch_sig:
                                dispatch_sig = restamped_sig
                                dispatch_retractions = (
                                    _tui_captured_retractions(dispatch_sig))
                                idle_snap = dataclasses.replace(
                                    idle_snap,
                                    data_version=_snapshot_data_version(
                                        *(serving_decisions.published(
                                            dispatch_sig, dispatch_retractions)
                                          if serving_decisions is not None
                                          else (dispatch_sig,
                                                dispatch_retractions))))
                            # #862 T11 (§5.6): the idle adapter rebuilds sources
                            # too, so it serves the freezes on the same terms.
                            if serving_decisions is not None:
                                import _cctally_read_model_serving
                                idle_snap = _cctally_read_model_serving.finish(
                                    idle_snap, serving_decisions,
                                    open_read=open_read,
                                    now_utc=now_utc, sig=dispatch_sig,
                                    retractions=dispatch_retractions,
                                    restamp=_tui_restamp(
                                        dispatch_sig, dispatch_retractions),
                                    retry_unlive=_tui_first_attempt())
                        with _perf.phase("build.antigravity"):
                            idle_snap = _tui_publish_antigravity(
                                idle_snap, stats_conn=conn, now_utc=now_utc,
                                display_tz=_build_display_tz,
                                raw_config=raw_config,
                                unread=tuple(unread_providers()))
                        assert _sc is not None
                        # #1108: the key records the scope the published
                        # Codex was built under, which the adapter's own
                        # gate check may have downgraded.
                        _sc.store_dispatch_state(
                            _tui_dispatch_key_with_applied_scope(
                                dispatch_key, idle_snap.codex_root_scope),
                            idle_snap)
                    if _tick is not None:
                        _tick.set_dispatch("idle")   # §1.4: the reuse branch
                    _p_snapshot.__exit__(None, None, None)
                    if _perf.enabled():
                        _perf.stash_last(
                            _perf.current_root(), generation=None,
                            generated_at=now_utc.isoformat(),
                        )
                    return idle_snap
                # ── #269 M3.1: non-idle rebuild — reconcile the shared
                # per-weekref immutable-cost cache ONCE here (spec §4/§6),
                # before the builders run, using the dispatch-signature legs
                # already computed for the idle decision (no extra MAX(id) /
                # reset query). A SHORT-LIVED cache.db conn is opened only for
                # reconcile's new-entry watermark query (Codex-4), mirroring
                # `_tui_compute_dispatch_signature`. On success the trend /
                # weekly-history / forecast builders opt into the cache via
                # `use_weekref_cost_cache=True`; any failure leaves the flag OFF
                # (safe direct-compute fallback, byte-identical output).
                try:
                    with _perf.phase("reconcile.cache_open"):
                        _rc_cache_conn = _tui_open_cache_read()
                    try:
                        with _perf.phase("reconcile.weekref") as _pr:
                            _pr.set_meta(hit=False)
                            _sc.reconcile_weekref_cache(
                                _rc_cache_conn,
                                max_entry_id=dispatch_sig.max_entry_id,
                                max_mutation_seq=dispatch_sig.entry_mutation_seq,
                                reset_sig=dispatch_sig.reset_sig,
                            )
                            use_weekref_cost_cache = True
                            _pr.set_meta(hit=True)
                        # #269 M4.5: reconcile the projects-envelope cache with
                        # the SAME short-lived cache conn (session_files_sig +
                        # the new-entry watermark both live in cache.db). Only
                        # after this succeeds does `_build_projects_envelope`
                        # opt into the cache below.
                        with _perf.phase("reconcile.projects_env") as _pr:
                            _pr.set_meta(hit=False)
                            _sc.reconcile_projects_env_cache(
                                _rc_cache_conn,
                                max_entry_id=dispatch_sig.max_entry_id,
                                max_mutation_seq=dispatch_sig.entry_mutation_seq,
                                max_wus_id=dispatch_sig.max_wus_id,
                                sf_sig=_sc.session_files_sig(_rc_cache_conn),
                            )
                            use_projects_env_cache = True
                            _pr.set_meta(hit=True)
                        # #272: reconcile the cache-report per-day cache with the
                        # SAME short-lived cache conn (its watermark query +
                        # session_files_sig both live in cache.db), using the
                        # dispatch-signature legs already computed. `sf_sig`
                        # closes the lazy-`project_path`-backfill hole (Codex-1);
                        # `tz_key` full-clears on a display-tz change (every
                        # calendar-day key shifts). Only after this succeeds does
                        # `build_cache_report_snapshot` opt into the cache below.
                        with _perf.phase("reconcile.cache_report") as _pr:
                            _pr.set_meta(hit=False)
                            _sc.reconcile_cache_report_cache(
                                _rc_cache_conn,
                                max_entry_id=dispatch_sig.max_entry_id,
                                max_mutation_seq=dispatch_sig.entry_mutation_seq,
                                reset_sig=dispatch_sig.reset_sig,
                                sf_sig=_sc.session_files_sig(_rc_cache_conn),
                                # `_load_sibling` is the canonical idempotent
                                # sibling-access idiom (it returns the already-loaded
                                # cctally-bound kernel instance). `_lib_cache_report`
                                # is loaded eagerly at import (bin/cctally), so this
                                # is a plain re-fetch of a populated `sys.modules`
                                # entry — NOT a first-tick KeyError guard.
                                bucket_tz=_cctally()._load_sibling(
                                    "_lib_cache_report"
                                )._resolve_bucket_tz(_build_display_tz),
                                tz_key=str(_build_display_tz),
                            )
                            use_cache_report_cache = True
                            _pr.set_meta(hit=True)
                    finally:
                        _rc_cache_conn.close()
                except Exception as exc:
                    capture_failure("snapshot-cache-reconcile", "cache", exc)
        # #862 T11 (§5.6): while Claude's base rows are being refilled, its
        # top-level panels are never read from them. They take the frozen
        # values (or, with no freeze, the unavailable defaults), and only the
        # stats-derived panels in between are built, over the frozen card.
        claude_frozen = (serving_decisions is not None
                         and "claude" in serving_decisions.frozen)
        _tui_note_cold_claude_build(claude_frozen)  # #1135 (§5.9)
        claude_freeze_panels = (
            dict(serving_decisions.frozen["claude"].panels or {})
            if claude_frozen else {})
        if claude_frozen:
            cw = claude_freeze_panels.get("current_week")
        if not claude_frozen:
            with _perf.phase("build.current_week"):
                reading_errors: list[Exception] = []
                try:
                    cw = _tui_build_current_week(
                        conn, now_utc, skip_sync=skip_sync,
                        reading_errors=reading_errors)
                except Exception as exc:
                    capture_failure("current-week", "stats_or_cache", exc)
                # #1018 twin review F1: the confirming-reading lookup's failure is
                # recorded like the card's other reads (stats corruption raises
                # the heal signal here, outside the builder's own handler) without
                # costing the card, which keeps what the idle refresh retries.
                for exc in reading_errors:
                    capture_failure("current-week-reading", "stats_or_cache", exc)
        fc_view = None
        if not claude_frozen:
            with _perf.phase("build.forecast"):
                try:
                    # Issue #57: build the ForecastView once so we capture both
                    # the legacy ``ForecastOutput`` (for ``snap.forecast``, which
                    # the many TUI panel consumers still read) and the surface
                    # fields the envelope adapter used to re-derive inline.
                    fc_view = _tui_build_forecast_view(
                        conn, now_utc, skip_sync=skip_sync,
                        use_weekref_cost_cache=use_weekref_cost_cache,
                    )
                    fc = fc_view.output if fc_view is not None else None
                except Exception as exc:
                    capture_failure("forecast", "stats_or_cache", exc)
        # Trend: source from build_trend_view so we capture the 3-sample
        # avg_dollars_per_pct alongside the rows. The TUI build path
        # historically called _tui_build_trend (which now wraps the
        # builder); calling the builder directly here saves one
        # `_aggregate_*` round-trip.
        trend_avg_dpp = None
        if not claude_frozen:
            with _perf.phase("build.trend"):
                try:
                    c = _cctally()
                    _trend_view = c.build_trend_view(
                        conn, now_utc=now_utc, n=8, display_tz=_build_display_tz,
                        skip_sync=skip_sync,
                        use_weekref_cost_cache=use_weekref_cost_cache,
                    )
                    trend = list(_trend_view.rows)
                    trend_avg_dpp = _trend_view.avg_dollars_per_pct
                except Exception as exc:
                    capture_failure("trend", "stats_or_cache", exc)
        if not claude_frozen:
            with _perf.phase("build.sessions"):
                try:
                    # The sessions aggregator goes through
                    # `get_claude_session_entries`, which runs `sync_cache` unless
                    # `skip_sync=True` is threaded through. Honor the caller's
                    # intent so `--no-sync` and the initial cache-only paint
                    # both avoid ingest latency/lock contention.
                    sessions = _tui_build_sessions(
                        now_utc, skip_sync=skip_sync, use_session_cache=True,
                        # ``precompute_envelope`` is this build's documented
                        # DASHBOARD marker (set by the sync-thread rebuild + the
                        # initial snapshot, never by the terminal TUI), and the
                        # Session-column title is a dashboard-only field — so it
                        # also gates the bounded transcript-store title read.
                        with_titles=precompute_envelope,
                    )
                except Exception as exc:
                    capture_failure("sessions", "cache", exc)
        # ---- v2 additions ----
        with _perf.phase("build.milestones"):
            try:
                if cw is not None:
                    # #836 (spec 5.3): a decorated card's milestones are its
                    # owner's, from the card's own cycle identity.
                    if getattr(cw, "account_decorated", False):
                        milestones = _tui_build_percent_milestones(
                            conn, account_key=cw.account_key,
                            cycle_scope=cw.cycle_scope)
                    else:
                        milestones = _tui_build_percent_milestones(conn)
            except Exception as exc:
                capture_failure("milestones", "stats", exc)
        history: list = []
        history_median_dpp: "float | None" = None
        if not claude_frozen:
            with _perf.phase("build.weekly_history"):
                try:
                    # Issue #59: build the full TrendView so we capture the
                    # pre-computed 4-week-median-non-current scalar alongside
                    # the row list; the dashboard envelope adapter surfaces
                    # the scalar as ``trend.history_median_dpp`` so
                    # TrendModal.tsx stops re-deriving it client-side.
                    history_view = _tui_build_weekly_history_view(
                        conn, now_utc, skip_sync=skip_sync, display_tz=_build_display_tz,
                        use_weekref_cost_cache=use_weekref_cost_cache,
                    )
                    history = list(history_view.rows)
                    history_median_dpp = history_view.median_dpp_non_current_4w
                except Exception as exc:
                    capture_failure("weekly-history", "stats_or_cache", exc)
        # ---- v2.1 additions: dashboard Weekly / Monthly panels ----
        # Sync-thread view-model totals (spec §6.6): sum directly over
        # the panel rows the dashboard ACTUALLY renders, rather than calling
        # ``build_weekly_view`` a second time to capture totals. That second
        # call has undercounted the rendered footer before (by ~$372 on a
        # credit week in the v1.7.2 round-5 data) whenever the panel held a
        # row the parallel builder did not produce. Sum-over-visible-rows is
        # a structural invariant — see
        # ``test_weekly_envelope_total_matches_sum_of_visible_rows``.
        weekly_total_cost_usd = 0.0
        weekly_total_tokens = 0
        # #1218: this attempt's weekly periods and projects grid read the
        # subscription anchors once.
        anchor_rows = _cctally()._load_sibling(
            "_lib_subscription_weeks").BuildAnchorRows()
        if not claude_frozen:
            with _perf.phase("build.weekly_periods"):
                try:
                    weekly_periods = _dashboard_build_weekly_periods(
                        conn, now_utc, n=12, skip_sync=skip_sync,
                        use_group_a_cache=True,
                        anchor_rows=anchor_rows,
                    )
                    # ``stable_sum`` (math.fsum) returns float ``0.0`` on empty rows,
                    # so the envelope stays byte-stable with the pre-fix ``0.0`` shape
                    # (the dashboard fixture goldens assert exact JSON match).
                    weekly_total_cost_usd = stable_sum(
                        r.cost_usd for r in weekly_periods
                    )
                    weekly_total_tokens = sum(
                        (r.total_tokens for r in weekly_periods), 0,
                    )
                except Exception as exc:
                    capture_failure("weekly-periods", "stats_or_cache", exc)
        # Sync-thread view-model totals (spec §6.6): sum-over-visible-rows
        # (same invariant as weekly above). Monthly has no credit-split
        # analogue, but coupling the footer total to the panel-row source of
        # truth eliminates a parallel ``build_monthly_view`` pass that did the
        # same arithmetic with no behavioral upside.
        monthly_total_cost_usd = 0.0
        monthly_total_tokens = 0
        if not claude_frozen:
            with _perf.phase("build.monthly_periods"):
                try:
                    monthly_periods = _dashboard_build_monthly_periods(
                        conn, now_utc, n=12, skip_sync=skip_sync,
                        use_group_a_cache=True,
                        display_tz=_build_display_tz,
                    )
                    monthly_total_cost_usd = stable_sum(
                        r.cost_usd for r in monthly_periods
                    )
                    monthly_total_tokens = sum(
                        (r.total_tokens for r in monthly_periods), 0,
                    )
                except Exception as exc:
                    capture_failure("monthly-periods", "cache", exc)
        # ---- v2.2 additions: dashboard Blocks / Daily panels ----
        # Issue #56: build the BlocksView once and read both rows
        # (presentation) and totals (envelope scalars) from the same
        # pass. ``_dashboard_build_blocks_view`` is the view-returning
        # counterpart to ``_dashboard_build_blocks_panel`` (which is
        # kept as a thin shim for monkeypatch surfaces).
        blocks_total_cost_usd = 0.0
        blocks_total_tokens = 0
        if not claude_frozen:
            with _perf.phase("build.blocks"):
                try:
                    if cw is not None:
                        _blocks_view = _dashboard_build_blocks_view(
                            conn, now_utc,
                            week_start_at=cw.week_start_at,
                            week_end_at=cw.week_end_at,
                            skip_sync=skip_sync,
                            display_tz=_build_display_tz,
                        )
                        blocks_panel = list(_blocks_view.rows)
                        blocks_panel_anchors = _blocks_view.recorded_anchors
                        blocks_total_cost_usd = _blocks_view.total_cost_usd
                        blocks_total_tokens = _blocks_view.total_tokens
                except Exception as exc:
                    capture_failure("blocks-panel", "stats_or_cache", exc)
        # Sync-thread view-model totals (Bundle 1 / spec §6.6):
        # sum-over-visible-rows (same invariant as weekly/monthly above).
        # Gap days in the materialized panel carry ``cost_usd=0.0`` /
        # ``total_tokens=0``, so summing the panel rows preserves the
        # gap-free totals semantically — and removes a duplicate
        # ``build_daily_view`` pass that did the same arithmetic.
        daily_total_cost_usd = 0.0
        daily_total_tokens = 0
        if not claude_frozen:
            with _perf.phase("build.daily"):
                try:
                    daily_panel = _dashboard_build_daily_panel(
                        conn, now_utc, n=30, skip_sync=skip_sync,
                        use_group_a_cache=True,
                        display_tz=_build_display_tz,
                    )
                    daily_total_cost_usd = stable_sum(
                        r.cost_usd for r in daily_panel
                    )
                    daily_total_tokens = sum(
                        (r.total_tokens for r in daily_panel), 0,
                    )
                except Exception as exc:
                    capture_failure("daily-panel", "cache", exc)
        # ---- threshold-actions T5: alerts envelope array ----
        # Precomputed at sync time so `snapshot_to_envelope` stays a pure
        # renderer (no DB I/O on the dashboard hot path; mirrors how
        # `current_week.five_hour_block` is precomputed via
        # `_select_current_block_for_envelope`).
        with _perf.phase("build.alerts"):
            try:
                alerts = _build_alerts_envelope_array(conn)
                alert_diagnostics = unreadable_alert_times(conn)
            except Exception as exc:
                capture_failure("alerts", "stats", exc)
        # Its OWN phase, not `build.alerts` (#661 S2 Stage C review, F13).
        # `cctally dashboard-perf --trace` reads these names as the
        # attribution of where a tick's cost went, so a second query billed to
        # a phase that did not run it makes that attribution wrong — however
        # small the query is. §6.1 keeps this family out of `AXIS_REGISTRY`
        # precisely because it is not one of the threshold axes, and the trace
        # names follow the same separation.
        with _perf.phase("build.meter_rate_changes"):
            try:
                meter_rate_changes = _build_meter_rate_change_array(conn)
            except Exception as exc:
                capture_failure("meter_rate_changes", "stats", exc)
            try:
                # §6.6's predicate, from the calibration FILE. One small
                # read through the non-mutating reader — never
                # `load_calibrations`, which quarantines by renaming — and
                # no store at all. An unreadable file yields no marker,
                # which is the same thing an absent one yields, because the
                # reader cannot tell them apart without scanning sidecars.
                #
                # #1015 spec 5.6: over the CLEAN regimes, on this tick's own
                # stats connection; a superseded transition or unverifiable
                # correction facts show no marker.
                quota_rate_change = _tui_displayed_rate_change(conn, cw)
            except Exception as exc:
                capture_failure("quota_rate_change", "calibration", exc)
        # ---- 5h in-place credit (v1.7.x) ----
        # Load 5h milestones (pre + post credit) for the current
        # block's window so CurrentWeekModal can render a merged
        # chronological timeline alongside its weekly milestones.
        # Spec §5.3 (Codex r1 finding 3).
        fh_milestones: list[dict] = []
        with _perf.phase("build.five_hour_milestones"):
            try:
                fh_milestones = _tui_card_five_hour_milestones(conn, cw)
            except Exception as exc:
                capture_failure("five-hour-milestones", "stats", exc)
        # ---- hero-modal historical milestones week index (spec §1a/§3) ----
        # Built ONLY here on the non-idle rebuild (the idle short-circuit
        # returns before this phase and carries the prior index forward via
        # ``dataclasses.replace``), so an idle dashboard issues NONE of the
        # index queries. Reached via the ``cctally`` namespace so tests can
        # monkeypatch it (a call-counter drives the hot-path guard).
        week_index: list[dict] = []
        with _perf.phase("build.week_index"):
            try:
                # #836 spec 5.5 (U1): a decorated card names its account and
                # its cycle, and the index is that account's history derived
                # with the SAME scope, so the current entry is the card's
                # cycle. Undecorated: today's merged index. A decorated store
                # with no card publishes no index (it rides `current_week`),
                # so the merged one is not built for it (review F9); the
                # extra predicate runs only when there is no card.
                #
                # #862 §6 H2: reused while the stats legs of the dispatch
                # signature that certify it hold (`_tui_week_index_legs`).
                import _cctally_milestone_history as _mh_memo
                build_index = sys.modules["cctally"].build_claude_week_index
                index_legs = _tui_week_index_legs(dispatch_sig)
                index_store = str(_cctally_core.DB_PATH)
                if cw is not None and getattr(cw, "account_decorated", False):
                    week_index = _mh_memo.memoized_claude_week_index(
                        build_index, conn, legs=index_legs, store=index_store,
                        account_key=cw.account_key,
                        cycle_scope=cw.cycle_scope)
                elif cw is None and _decorated_claude(conn):
                    week_index = []
                else:
                    week_index = _mh_memo.memoized_claude_week_index(
                        build_index, conn, legs=index_legs, store=index_store)
            except Exception as exc:
                capture_failure("week-index", "stats", exc)
        # ---- one Current Week per Claude account (#960) ----
        # Dashboard builds only, and only on a decorated store (R8), after
        # every leg the owner's child reuses. Never while Claude's base rows
        # are being refilled: the serving freeze supplies them whole.
        claude_account_weeks: "tuple[TuiClaudeAccountWeek, ...]" = ()
        # #1179: the children record their failures under the root legs' own
        # names, so theirs are excluded by position.
        child_failures_start = len(sync_failures)
        if precompute_envelope and not claude_frozen:
            with _perf.phase("build.claude_account_weeks"):
                claude_account_weeks = _tui_build_claude_account_weeks(
                    conn, now_utc, cw=cw, percent_milestones=milestones,
                    five_hour_milestones=fh_milestones, week_index=week_index,
                    failed_legs=frozenset(
                        f.leg for f in sync_failures[read_failures_start:]),
                    index_legs=_tui_week_index_legs(dispatch_sig),
                    skip_sync=skip_sync, capture_failure=capture_failure)
        child_failures_end = len(sync_failures)
        # ---- Projects panel + modal envelope (spec §5.2, plan Task 1) -----
        # Per-tick aggregation lives on the sync thread; the dashboard's
        # pure ``snapshot_to_envelope`` reads ``snap.projects_envelope``
        # back unchanged. Errors are recorded on ``last_sync_error`` —
        # the client renders the panel-empty state when the field is
        # None (first tick, or sub-build failure).
        #
        # ATTACH cache.db onto the open stats conn so
        # ``_build_projects_envelope`` (which reads ``session_entries`` +
        # ``session_files`` + ``weekly_usage_snapshots`` off one conn —
        # the test contract per tests/test_projects_envelope.py) sees
        # all three tables. ATTACH/DETACH is cheap and scoped to this
        # sub-build; no schema migration / lock acquisition is needed.
        projects_envelope_block: dict | None = None
        # #276 perf: time the projects-envelope build (ATTACH + walk + DETACH).
        # CM protocol, not a ``with`` block, to avoid reindenting the ~40-line
        # try/except/finally; the broad except + finally guarantee no escape.
        if not claude_frozen:
            _p_pe = _perf.phase("build.projects_envelope")
            _p_pe.__enter__()
            # #787 / #861 AD21: under query, a per-statement stats reader with
            # cache attached read-only as `cache_db` (spec 5.13's attachment
            # name), whose every session carries the two TEMP views; the owner
            # path attaches cache to its own connection, as before.
            pe_conn = (
                _tui_store_access().statement_reader(
                    "stats", attach=("cache",), startup=False,
                    on_session=_tui_projects_cache_views)
                if _tui_store_access().reads_through_query() else None)
            try:
                c = _cctally()
                if pe_conn is None:
                    pe_conn = conn
                    cache_db_path = _cctally_core.CACHE_DB_PATH
                    conn.execute(
                        "ATTACH DATABASE ? AS cache_db",
                        (str(cache_db_path),),
                    )
                    _tui_projects_cache_views(conn)
                projects_envelope_block = c._build_projects_envelope(
                    pe_conn,
                    now_utc=now_utc,
                    current_week=cw,
                    weeks_back=12,
                    use_projects_env_cache=use_projects_env_cache,
                    # #1050 spec 4.5 item 7: the dispatch leg, read before the
                    # memo lookup; `None` (no dispatch read, the TUI) reads it.
                    content_revision_leg=(
                        claude_input_identity[0].claude_content_revision
                        if claude_input_identity is not None else None),
                    # #1059: this owner build retains the result through the
                    # envelope memo, so its resolutions feed the identity sweep.
                    project_resolver_cache=c._load_sibling(
                        "_lib_snapshot_cache").observing_project_memo(),
                    stats_legs=_tui_week_index_legs(dispatch_sig),
                    anchor_rows=anchor_rows,
                )
                projects_envelope_built = True
            except Exception as exc:
                capture_failure("projects-envelope", "stats_or_cache", exc)
                # #787 / #861 revision 35, R35-1: a live cache.db repair refuses
                # this leg as `maintenance`, and only cache.db can answer it (N2
                # forbids reading it during the repair). Carry the last published
                # build's Projects envelope forward, as the idle path reuses that
                # snapshot's heavy rows, so a running dashboard keeps its Projects
                # data through a repair that finishes by itself. The failure stays
                # recorded above, so the frame is still not coherent
                # (`store_leg_failed`) and the sync chip still names the repair;
                # the memo holds no earlier envelope for a dashboard started
                # during the repair, which keeps `None`. `projects_envelope_built`
                # stays False: this build resolved no project identity.
                # The reuse takes the idle path's guards too: the prior frame's
                # render key (display zone override and config) must match this
                # tick's, and no day/week/5h period may have rolled over since it
                # was built. Otherwise nothing is carried, and the panel shows its
                # loading skeleton under `maintenance_active`.
                if (_tui_is_query_maintenance(exc, "cache")
                        and _tui_can_keep_repair_projects(
                            prior_key, prior_snap, now_utc, _build_display_tz,
                            display_tz_pref_override, raw_config)):
                    projects_envelope_block = getattr(
                        prior_snap, "projects_envelope", None)
            finally:
                if pe_conn is not None and pe_conn is not conn:
                    pe_conn.close()
                else:
                    try:
                        conn.execute("DROP VIEW IF EXISTS session_entries")
                        conn.execute("DROP VIEW IF EXISTS session_files")
                    except Exception:
                        pass
                    try:
                        conn.execute("DETACH DATABASE cache_db")
                    except Exception:
                        pass
            _p_pe.__exit__(None, None, None)
        # Late-bind disambiguated `project_key` onto each SessionsPanel
        # row so the SessionsPanel → ProjectsModal cross-nav (spec §4.1)
        # routes by the same identity the Projects envelope emits.
        # Cheap dict-lookup per row; no second aggregation pass.
        #
        # `key_by_bucket_path` is indexed by git-root bucket_path (the
        # envelope builder calls `_resolve_project_key(..., "git-root")`
        # in `_build_projects_envelope`), but `srow.project_path` is the
        # raw cwd from `_aggregate_claude_sessions` — typically a
        # subdirectory of the repo root for monorepo sessions. We must
        # resolve each cwd through the same production resolver so the
        # lookup hits; otherwise `project_key` stays None and the
        # cross-nav button degrades to plain text.
        if projects_envelope_block is not None:
            try:
                key_by_bucket_path: dict[str, str] = {}
                for r in projects_envelope_block.get(
                    "current_week", {}
                ).get("rows", []):
                    bp = r.get("bucket_path")
                    k = r.get("key")
                    if bp and k:
                        key_by_bucket_path[bp] = k
                for r in projects_envelope_block.get(
                    "trend", {}
                ).get("projects", []):
                    bp = r.get("bucket_path")
                    k = r.get("key")
                    if bp and k and bp not in key_by_bucket_path:
                        key_by_bucket_path[bp] = k
                _resolve = _cctally()._resolve_project_key
                # #1059: an observing memo, so the identity sweep covers the
                # spellings this binding resolves on the owner.
                resolver_cache: dict = _cctally()._load_sibling(
                    "_lib_snapshot_cache").observing_project_memo()
                annotated: list[TuiSessionRow] = []
                for srow in sessions:
                    pkey = None
                    if srow.project_path:
                        bp = _resolve(
                            srow.project_path, "git-root", resolver_cache,
                        ).bucket_path
                        pkey = key_by_bucket_path.get(bp)
                    if pkey is None:
                        annotated.append(srow)
                    else:
                        annotated.append(
                            dataclasses.replace(srow, project_key=pkey)
                        )
                sessions = annotated
            except Exception as exc:
                capture_failure(
                    "projects-cross-nav-bind", "stats_or_cache", exc
                )

        # Cache-report panel + modal envelope block (spec
        # 2026-05-21-cache-report-panel-design.md §5.2). Per-tick build
        # alongside the projects envelope. Threshold is read from
        # ``config.json:cache_report.anomaly_threshold_pp`` and resolved
        # by ``_lib_cache_report.resolve_cache_report_threshold`` — the
        # one definition shared with the Codex read path and the
        # persistence gate (#443 S3 F17), strict and silent (anything
        # that is not an in-range int becomes the default 15);
        # ``anomaly_window_days`` is hardcoded at 14 in v1.
        # display_tz inherits the same resolved zone as every other
        # panel so today-bucketing matches the envelope's ``display``
        # block. Errors record on ``last_sync_error``; ``None`` lands
        # on the DataSnapshot field and the client renders the empty
        # state.
        cache_report_block = None
        if not claude_frozen:
            with _perf.phase("build.cache_report"):
                try:
                    cfg_cr = load_config().get("cache_report") or {}
                    threshold_pp = _cctally()._load_sibling(
                        "_lib_cache_report"
                    ).resolve_cache_report_threshold(
                        cfg_cr.get("anomaly_threshold_pp")
                    )
                    _dash_mod = sys.modules["_cctally_dashboard"]
                    _bcr = _dash_mod.build_cache_report_snapshot
                    cache_report_block = _bcr(
                        now_utc=now_utc,
                        anomaly_threshold_pp=threshold_pp,
                        # Hardcoded for v1; F10 tracks lifting via cache_report.anomaly_window_days config.
                        anomaly_window_days=_dash_mod.CACHE_REPORT_ANOMALY_WINDOW_DAYS,
                        display_tz=_build_display_tz,
                        skip_sync=skip_sync,
                        use_cache_report_cache=use_cache_report_cache,
                    )
                except Exception as exc:
                    capture_failure("cache-report", "cache", exc)
        if claude_frozen:
            # The finish step installs the same values on the snapshot; the
            # locals feed the shared range start the Codex source reads.
            import _cctally_read_model_serving
            _defaults = _cctally_read_model_serving.CLAUDE_FIELDS
            _panel = {name: (claude_freeze_panels[name]
                             if name in claude_freeze_panels else make())
                      for name, make in _defaults.items()}
            (cw, fc, trend, sessions, history, weekly_periods,
             monthly_periods, blocks_panel, daily_panel) = (
                _panel["current_week"], _panel["forecast"], _panel["trend"],
                _panel["sessions"], _panel["weekly_history"],
                _panel["weekly_periods"], _panel["monthly_periods"],
                _panel["blocks_panel"], _panel["daily_panel"])
            blocks_panel_anchors = claude_freeze_panels.get(
                "blocks_panel_anchors")
            daily_total_cost_usd = _panel["daily_total_cost_usd"]
            daily_total_tokens = _panel["daily_total_tokens"]
            monthly_total_cost_usd = _panel["monthly_total_cost_usd"]
            monthly_total_tokens = _panel["monthly_total_tokens"]
            weekly_total_cost_usd = _panel["weekly_total_cost_usd"]
            weekly_total_tokens = _panel["weekly_total_tokens"]
            blocks_total_cost_usd = _panel["blocks_total_cost_usd"]
            blocks_total_tokens = _panel["blocks_total_tokens"]
            trend_avg_dpp = _panel["trend_avg_dollars_per_pct"]
            history_median_dpp = _panel["trend_history_median_dpp"]
            fc_view = _panel["forecast_view"]
            projects_envelope_block = _panel["projects_envelope"]
            cache_report_block = _panel["cache_report"]
            claude_account_weeks = _panel["claude_account_weeks"]

        # ---- #268 M4: doctor / config / update-state precompute (spec §6) ----
        # Precompute the envelope's doctor / config / update-state reads ONCE
        # here (dashboard callers only), so `snapshot_to_envelope` stays a pure
        # renderer that never forks `security` / reads config.json per SSE
        # client per tick. Errors are folded into `errors` (recorded on
        # `last_sync_error`); the fields stay None on failure → the envelope
        # falls back to its inline computation, preserving behavior.
        doctor_payload_block: "dict | None" = None
        envelope_precompute_block: "dict | None" = None
        if precompute_envelope:
            # AD28: computed by the owner before the cut handle opened (top of
            # the build); the Doctor precompute always yields a block.
            doctor_payload_block = _tui_doctor_precompute_leg(
                now_utc, runtime_bind, capture_failure,
                outcome=doctor_outcome)
            envelope_precompute_block = _tui_envelope_config_precompute_leg(
                raw_config, capture_failure, outcome=envelope_outcome)

        # Determine the shared visible interval before publishing either source.
        # The actual source bundle is built after ``snap`` exists, so Claude's
        # entry can be projected from this exact completed legacy snapshot.
        common_range_start: dt.datetime | None = None
        if precompute_envelope:
            common_range_start = _tui_common_source_range_start(
                daily_panel, now_utc=now_utc, display_tz=_build_display_tz,
            )

        # #836 spec 5.7 item 2: recorded on every dashboard (non-idle) build;
        # the idle gate and the Claude source version read it.
        evidence_eligible_at: dt.datetime | None = None
        if precompute_envelope:
            with _perf.phase("build.evidence_eligibility"):
                try:
                    evidence_eligible_at = _tui_evidence_eligible_at(
                        conn, now_utc)
                except Exception as exc:
                    capture_failure("evidence-eligibility", "stats", exc)
        snap = DataSnapshot(
            current_week=cw,
            forecast=fc,
            trend=trend,
            sessions=sessions,
            last_sync_at=time.monotonic(),
            last_sync_error=("; ".join(errors) if errors else None),
            generated_at=now_utc,
            sync_failures=tuple(sync_failures),
            percent_milestones=milestones,
            weekly_history=history,
            weekly_periods=weekly_periods,
            monthly_periods=monthly_periods,
            blocks_panel=blocks_panel,
            blocks_panel_anchors=blocks_panel_anchors,
            daily_panel=daily_panel,
            alerts=alerts,
            alert_diagnostics=alert_diagnostics,
            meter_rate_changes=meter_rate_changes,
            quota_rate_change=quota_rate_change,
            five_hour_milestones=fh_milestones,
            week_index=week_index,
            claude_account_weeks=claude_account_weeks,
            panel_read_failures=_tui_panel_read_failures(
                failure.leg for failure in (
                    sync_failures[read_failures_start:child_failures_start]
                    + sync_failures[child_failures_end:])),
            daily_total_cost_usd=daily_total_cost_usd,
            daily_total_tokens=daily_total_tokens,
            monthly_total_cost_usd=monthly_total_cost_usd,
            monthly_total_tokens=monthly_total_tokens,
            weekly_total_cost_usd=weekly_total_cost_usd,
            weekly_total_tokens=weekly_total_tokens,
            blocks_total_cost_usd=blocks_total_cost_usd,
            blocks_total_tokens=blocks_total_tokens,
            trend_avg_dollars_per_pct=trend_avg_dpp,
            trend_history_median_dpp=history_median_dpp,
            forecast_view=fc_view,
            projects_envelope=projects_envelope_block,
            cache_report=cache_report_block,
            doctor_payload=doctor_payload_block,
            envelope_precompute=envelope_precompute_block,
            data_version=data_version,
            source_bundle=None,
            evidence_eligible_at=evidence_eligible_at,
            store_leg_failed=any(
                failure.database != "other"
                for failure in sync_failures[read_failures_start:]),
            codex_root_scope=codex_read_scope,
        )
        if precompute_envelope:
            source_bundle: SourceDashboardBundle | None = None
            # #1156 spec §5.1, §5.5: the qualifying legs this build's reads
            # failed, captured before the tail, and whether the tail failed.
            build_failed_legs = _tui_panel_retry_legs(
                sync_failures, read_failures_start=read_failures_start,
                tail_leg=False, inherited=())
            tail_failed = False
            tail_keyed = False
            try:
                # ``snapshot_to_envelope`` is a pure snapshot projection when
                # its precomputed doctor/config blocks are present. If the
                # optional doctor precompute failed, use a local sentinel for
                # this source-only projection so it cannot recover by opening
                # another database connection; the Claude adapter ignores the
                # doctor field entirely.
                source_snapshot = snap
                if source_snapshot.doctor_payload is None:
                    source_snapshot = dataclasses.replace(
                        source_snapshot,
                        doctor_payload={
                            "severity": "fail",
                            "counts": {"ok": 0, "warn": 0, "fail": 1},
                            "generated_at": now_utc.isoformat(),
                            "fingerprint": "source-projection",
                        },
                    )
                # #566 §5.1 item 6: both calls carry their own phase. The two
                # of them are the tail of the build and were the only region
                # the trace never entered, so a slow store attributed 79% of
                # its build to the root's unnamed remainder.
                with _perf.phase("envelope.legacy_projection"):
                    legacy_envelope = _cctally().snapshot_to_envelope(
                        source_snapshot,
                        now_utc=now_utc,
                        # #1018 twin review F4: the configured freshness
                        # thresholds, as the idle clock uses, so the Claude
                        # source copies never flip label between ticks.
                        oauth_usage_cfg=_tui_oauth_usage_cfg(raw_config),
                        display_tz_pref_override=display_tz_pref_override,
                        runtime_bind=runtime_bind,
                    )
                with _perf.phase("build.source_bundle"):
                    source_bundle = _tui_build_source_bundle(
                        stats_conn=conn,
                        now_utc=now_utc,
                        display_tz_name=(
                            getattr(_build_display_tz, "key", None)
                            if _build_display_tz is not None else None
                        ),
                        codex_ingest_contended=codex_ingest_contended,
                        codex_ingest_failed=codex_ingest_failed,
                        claude_ingest_contended=claude_ingest_contended,
                        claude_ingest_failed=claude_ingest_failed,
                        claude_cost_usd=daily_total_cost_usd,
                        claude_total_tokens=daily_total_tokens,
                        claude_data=_tui_project_claude_source_data(legacy_envelope),
                        common_range_start=common_range_start,
                        projects_envelope=projects_envelope_block,
                        prior_bundle=prior_source_bundle,
                        raw_config=raw_config,
                        evidence_eligible_at=evidence_eligible_at,
                        claude_input_identity=claude_input_identity,
                        codex_speed=codex_speed,
                        attempt=source_attempt,
                        codex_root_scope=codex_read_scope,
                        codex_scope_evidence=codex_read_evidence,
                        frozen_sources=(
                            serving_decisions.frozen_states()
                            if serving_decisions is not None else None),
                        # #1156 spec §5.5: the Claude legs `claude_data`
                        # misses, so a failed-input state is never reused
                        # by exact version once its inputs recover.
                        claude_failed_legs=_tui_claude_projection_legs(
                            build_failed_legs),
                        claude_read_failures=snap.panel_read_failures,
                        claude_block_anchors=snap.blocks_panel_anchors,
                    )
                if source_bundle is None:
                    raise RuntimeError("source bundle builder returned no bundle")
            except QuotaProjectionIncomplete as exc:
                tail_failed = True
                # #496 S5b §4.7: ahead of the generic handler on purpose. Below
                # it the refusal was sanitized into a generic stats-or-cache
                # failure and the bundle fell back to `prior_source_bundle`,
                # which is `None` on a cold start — a permanently blank Codex
                # source panel with no cause and no remedy stated. The message
                # this leg records carries both.
                capture_failure("quota-projection", "other", exc)
                source_bundle = _tui_retain_failed_source_bundle(
                    prior_source_bundle, dispatch_key=dispatch_key,
                )
                tail_keyed = dispatch_key is not None
            except Exception as exc:
                # Public source warnings are stable/sanitized; the detailed
                # exception remains only on the internal rebuild-error string.
                # #857: `capture_failure` can raise `_StatsSnapshotCorruption`
                # before the retention below; the prior generation's accounting
                # provenance token refuses it on the heal's retry if this
                # build consumed accounting.
                tail_failed = True
                capture_failure("source-bundle", "stats_or_cache", exc)
                source_bundle = _tui_retain_failed_source_bundle(
                    prior_source_bundle, dispatch_key=dispatch_key,
                )
                tail_keyed = dispatch_key is not None
            # #888 S2 §5.1/§5.2: the retention outcome of this attempt.
            retained_failure, retained_providers = (
                _tui_source_attempt_retention(
                    source_attempt, tail_failed=tail_failed,
                    tail_keyed=tail_keyed,
                    bundle_kept=source_bundle is not None,
                    prior_retained_failure=bool(getattr(
                        prior_snap, "retained_failure", False))))
            # #1108 V3: the scope the PUBLISHED bundle's Codex was built under
            # is the one the snapshot (request paths) and the dispatch key
            # carry, so a later tick resolving another scope rebuilds. A
            # bundle retained across a lost race or a failed build keeps its
            # own scope, never this attempt's.
            codex_read_scope = _tui_published_codex_root_scope(
                source_bundle,
                source_attempt.get("codex_root_scope_applied", codex_read_scope))
            # #862 §1 Amendment F1 (F1.2): a Codex built from its own read
            # after the cut handle's release names that read's legs.
            restamped_sig, codex_dependency, dispatch_key = (
                _tui_restamp_uncovered(
                    dispatch_sig, codex_dependency, dispatch_key))
            if restamped_sig is not dispatch_sig:
                dispatch_sig = restamped_sig
                dispatch_retractions = _tui_captured_retractions(dispatch_sig)
                data_version = _snapshot_data_version(
                    *(serving_decisions.published(
                        dispatch_sig, dispatch_retractions)
                      if serving_decisions is not None
                      else (dispatch_sig, dispatch_retractions)))
            if dispatch_key is not None:
                dispatch_key = _tui_dispatch_key_with_applied_scope(
                    dispatch_key, codex_read_scope)
            # #1156 spec §5.2: the frame's record, final here. The Claude
            # state was constructed by this build only on the tail's normal
            # return (§5.5); otherwise the memo record's Claude legs are
            # still the published projection's.
            claude_constructed = (not tail_failed and bool(
                source_attempt.get("claude_constructed")))
            memo_retry = getattr(prior_snap, "panel_retry", None)
            retry_legs = _tui_panel_retry_legs(
                sync_failures, read_failures_start=read_failures_start,
                tail_leg=(tail_failed and dispatch_key is not None
                          and source_bundle is None),
                inherited=(
                    () if claude_constructed or memo_retry is None
                    else _tui_claude_projection_legs(memo_retry.legs)))
            panel_retry = None
            frame_errors = list(errors)
            frame_failures = list(sync_failures)
            if retry_legs:
                # A new episode is due at once; a continuing one is pending
                # until its outermost call settles it (§5.3).
                panel_retry = _TuiPanelRetry(
                    legs=retry_legs,
                    not_before=(-math.inf if memo_retry is None
                                else math.inf))
                carried_text, carried_failure = _tui_panel_retry_carried(
                    panel_retry)
                frame_errors.append(carried_text)
                frame_failures.append(carried_failure)
            error = "; ".join(frame_errors) if frame_errors else None
            snap = dataclasses.replace(
                snap,
                last_sync_error=error,
                upgrade_error=(error if build_query.cache_upgrade is not None
                               and len(frame_errors) == len(frame_failures)
                               else None),
                sync_failures=tuple(frame_failures),
                source_bundle=source_bundle,
                codex_root_scope=codex_read_scope,
                data_version=data_version,
                panel_retry=panel_retry,
                retained_failure=retained_failure,
                retained_providers=retained_providers,
            )
            # #862 §5.5 amendment 5a: the source bundle was the last read in
            # the cut handle; it ends here, before the readiness bracket, the
            # memo and any output.
            with _tui_post_release_read() as open_read:
                with _perf.phase("read_model.release") as _p_release:
                    _tui_release_cut_handle(_p_release)
                    _tui_revalidate_cut_leases(open_read)
                # #862 T11 (§5.6): bracket the owner phase's readiness, serve
                # each frozen provider's last coherent result (or unavailable)
                # in place of anything read from a refilling store, and record
                # the providers that stayed ready as the live publication.
                if serving_decisions is not None:
                    import _cctally_read_model_serving
                    with _perf.phase("read_model.finish"):
                        snap = _cctally_read_model_serving.finish(
                            snap, serving_decisions,
                            open_read=open_read, now_utc=now_utc,
                            sig=dispatch_sig, retractions=dispatch_retractions,
                            restamp=_tui_restamp(
                                dispatch_sig, dispatch_retractions),
                            retry_unlive=_tui_first_attempt())
            with _perf.phase("build.antigravity"):
                snap = _tui_publish_antigravity(
                    snap, stats_conn=conn, now_utc=now_utc,
                    display_tz=_build_display_tz, raw_config=raw_config,
                    unread=tuple(unread_providers()))
        else:
            # #862 §5.5 amendment 5a: the Claude panels were the last reads
            # in the cut handle (the TUI publishes no source bundle).
            with _tui_post_release_read() as open_read:
                with _perf.phase("read_model.release_panels") as _p_release:
                    _tui_release_cut_handle(_p_release)
                    _tui_revalidate_cut_leases(open_read)
                if serving_decisions is not None:
                    # #862 F5: the TUI's Claude panels are served on the same
                    # terms (it publishes no source bundle and no
                    # ``data_version``).
                    import _cctally_read_model_serving
                    with _perf.phase("read_model.finish_panels"):
                        snap = _cctally_read_model_serving.finish(
                            snap, serving_decisions,
                            open_read=open_read, now_utc=now_utc,
                            retry_unlive=_tui_first_attempt())
        # #268 M5.1: record the (signature+render key, snapshot) so the next
        # dashboard tick can idle-short-circuit when nothing changed. Full-build
        # path only sets it when the key was computed (precompute_envelope); the
        # TUI path never touches the dispatch memo.
        if precompute_envelope and dispatch_key is not None:
            _cctally()._load_sibling("_lib_snapshot_cache").store_dispatch_state(
                dispatch_key, snap,
            )
            _TUI_IDLE_VETO[0] = False
        # #1059: acknowledge a pending regroup only once this build published
        # it — on the dashboard after the snapshot is stored above, and only
        # when a dispatch key let it be stored at all.
        if not precompute_envelope or dispatch_key is not None:
            published_bundle = snap.source_bundle
            _tui_acknowledge_project_regroup(
                build_generation=regroup_build_generation,
                envelope_built=projects_envelope_built,
                published_claude=(
                    published_bundle.sources.get("claude")
                    if published_bundle is not None else None),
                claude_published_current=bool(
                    source_attempt.get("claude_published_current")),
                dashboard=precompute_envelope,
            )
        # #276 perf: close the "snapshot" root and freeze the completed tree
        # into the process-global slot for the loopback /api/debug/backend
        # endpoint. Whole-dict atomic assignment; never mutated after. No-op
        # when tracing is off.
        if _tick is not None:
            # §1.4: the full branch. `full` outranks a later `idle` inside the
            # same refresh, because a refresh containing one full build cost
            # what a full build costs.
            _tick.set_dispatch("full")
        _p_snapshot.__exit__(None, None, None)
        if _perf.enabled():
            _perf.stash_last(
                _perf.current_root(), generation=None,
                generated_at=now_utc.isoformat(),
            )
        return snap
    except (_StatsSnapshotCorruption,
            _cctally_read_model_query.CutHandleExpired,
            _cctally_read_model_query.HeldSnapshotViolation):
        _p_snapshot.__exit__(*sys.exc_info())
        raise
    except (_TuiStoreRefusalPending, _cctally_core.StatsReadInterrupted,
            _cctally()._cctally_db.StatsDbBusyError) as ended:
        # #862 §5.5 amendment 5a: the cut handle ends before the kept
        # frame's owner precomputes below.
        _tui_release_cut_handle(None)
        pending = _tui_ended_build_signal(ended, errors, sync_failures)
        # #787 / #861 spec 5.11: the publisher keeps its last coherent frame.
        # The Doctor and envelope precomputes read no refused store (AD28):
        # settle the ones this build already ran, or run them as it would
        # have, so the kept frame carries the current config / update /
        # Doctor state, not the one it was built under. Then close the phase,
        # as the maintenance path does.
        if isinstance(pending, _TuiStoreRefusalPending):
            pending.display_tz = _build_display_tz
            pending.display_tz_known = True
            if precompute_envelope:
                late_errors: list[str] = []
                late_failures: list[SyncFailureAttribution] = []

                def capture_late(leg, database, exc):
                    _tui_capture_sync_failure(
                        conn, late_errors, late_failures, leg=leg,
                        database=database, exc=exc,
                        stats_heal_attempted=stats_heal_attempted)

                try:
                    (pending.doctor_payload,
                     pending.envelope_precompute) = _tui_kept_frame_precomputes(
                        now_utc, runtime_bind, raw_config, capture_late,
                        outcomes=(doctor_outcome, envelope_outcome))
                except Exception as exc:  # noqa: BLE001 — keep the frame's own
                    late_errors.append(f"envelope-precompute: {exc}")
                pending.errors = (*pending.errors, *late_errors)
                pending.failures = (*pending.failures, *late_failures)
        _p_snapshot.__exit__(*sys.exc_info())
        try:
            raise pending
        finally:
            del pending     # its traceback holds this frame (#1104)
    except Exception as exc:
        if _tui_is_stats_query_maintenance(exc):
            _p_snapshot.__exit__(*sys.exc_info())
        raise
    finally:
        if build_cut_token is not None:
            # A build that raised before its release point still ends (and
            # records) its cut handle before the scopes unwind.
            _tui_release_cut_handle(None)
        build_query.exit()
        if build_query_token is not None:
            _TUI_BUILD_QUERY.reset(build_query_token)
        try:
            if build_cut_token is not None:
                try:
                    _tui_drop_retired_claude_owners()
                finally:
                    _cctally_read_model_query.uninstall_build_cut(
                        build_cut_token)
        finally:
            try:
                if conn is not None:
                    conn.close()
            finally:
                _tui_panel_retry_release(retry_owner)


def _tui_ended_build_signal(ended, errors, failures):
    """What a build that ``ended`` on a refused store read raises to its
    publisher (#1199 §4.3): the pending signal it already is, one for a
    refused stats.db read, or, under maintenance, the error a command read
    maps it to, which takes the crash path as before."""
    if isinstance(ended, _TuiStoreRefusalPending):
        return ended
    refusal = getattr(ended, "refusal", ended)   # the owner open's is typed
    if getattr(refusal, "reason", None) == "maintenance":
        _TUI_IDLE_VETO[0] = True
        signal = _tui_store_access()._command_unavailable(refusal)
    else:
        if getattr(refusal, "rollback_required", False):
            # Only an owner's read-write open rolls the journal back.
            _cctally_core.notify_owner(refusal.store, _cctally_core.Readiness(
                refusal.store, False, refusal.reason, frozenset()))
        signal = _tui_stats_read_pending(
            refusal, errors=errors, failures=failures)
    signal.__cause__ = refusal
    return signal


def _tui_stats_inputs():
    """The stats.db inputs of a build (#1199 §4.3): the dispatch signature's
    stats legs and the content revision, over one short read. A read refused
    for contention or maintenance gives a value equal to no other, so it
    counts as a change. Any other refusal (a store that does not exist, a
    data directory that is not private) equals itself: building again would
    meet it again. Never a file timestamp: two commits can share one."""
    access = _tui_store_access()

    def read(conn):
        return (_tui_stats_signature_legs(conn),
                _tui_read_content_revision(conn)[0])

    try:
        with access.stats_beside_writer():
            if access.holds_owner_startup() or access.reads_through_query():
                with _cctally_core.authority_scope(
                        "query", policy="interactive"), \
                        access.QueryService.session("stats") as session:
                    return read(session.conn)
            conn = open_db()
            try:
                return read(conn)
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001 — unread
        if (isinstance(exc, _cctally_core.StoreUnavailable)
                and not access._ends_the_build(exc)):
            return (exc.store, exc.reason, str(exc))
        return object()


def _tui_build_without_next_tick(build) -> DataSnapshot:
    """``build()``, repeated at most twice while a commit moved its stats.db
    inputs (#1199 §4.3, R1).

    Each panel reads stats.db on its own, so a commit between two of them
    leaves one frame showing both sides of it. A periodic build corrects that
    on its next tick; the builds of the no-ingest path may have none. A frame
    that still awaits stats.db is returned as it is: its settle loop builds
    again. A repeat that stats.db refuses returns the build completed before
    it, which no later tick would redo."""
    before = _tui_stats_inputs()
    snap = build()
    for _ in range(2):
        after = _tui_stats_inputs()
        if after == before or _tui_snapshot_awaits_stats(snap):
            break
        before = after
        try:
            snap = build()
        except (_TuiStoreRefusalPending,
                _cctally().StatsDbMaintenanceError):
            break
    return snap


def _tui_serving_owner_phase(now_utc: dt.datetime):
    """#862 T11: the build's rebuild-serving decisions (§5.6), at the
    owner's authority before the cut handle opens."""
    import _cctally_read_model_serving
    return _cctally_read_model_serving.owner_phase(now=now_utc)


def _tui_keep_uncovered(decisions, handle):
    """#862 §5.5 step 3: ``decisions`` plus a kept publication for each
    provider the build's cut handle does not cover although it has a
    compatible ready generation, and for each provider of a retry's keep
    plan that has a live publication (§1 Amendment F1, F1.3; one without
    is built cold). No store work."""
    if decisions is None:
        return None
    import _cctally_read_model_owner
    import _cctally_read_model_serving
    return _cctally_read_model_serving.keep_uncovered(
        decisions, handle,
        projecting=bool(_cctally_read_model_owner._PROJECTING[0]),
        keep=_TUI_KEEP_PLAN.get())


def _tui_release_cut_handle(phase) -> None:
    """End the build's cut handle at its release point (the last read that
    selects, stamps or authorizes reuse returned; installation and output
    follow) and record it, once: the hold, the peak WAL size and the
    checkpoint catch-up since the previous handle, on the tick
    (``/api/debug/backend``) and as ``phase``'s metadata. A build that holds
    none records nothing."""
    handle = _cctally_read_model_query.release_build_handle()
    if handle is None:
        return
    tick = _tick_stats.current()
    if tick is not None:
        tick.mark_cut_handle(handle.held_ns,
                             wal_peak_bytes=handle.wal_peak_bytes,
                             catchup_bytes=handle.catchup_bytes)
    if phase is not None:
        phase.set_meta(held_ms=round(handle.held_ns / 1e6, 3),
                       wal_peak_bytes=handle.wal_peak_bytes,
                       checkpoint_catchup_bytes=handle.catchup_bytes,
                       expired=handle.expired)


@contextlib.contextmanager
def _tui_post_release_read():
    """The one read unit for what a build checks after its cut handle's
    release (#1218): the lease revalidation and the readiness bracket. Yields
    an opener for `_tui_revalidate_cut_leases` and ``finish``'s
    ``open_read``. The unit opens at the first check, after the build's last
    read, so both see one state no older than anything the build read; each
    open costs a parse of the whole cache.db schema. The bracket's ``close``
    ends it, before anything is served or installed; a build without a
    bracket, or one that fails first, ends it here."""
    opened = []

    def open_read():
        if not opened:
            opened.append(_tui_open_source_read())
        return opened[0]

    try:
        yield open_read
    finally:
        for conn in opened:
            conn.close()


def _tui_revalidate_cut_leases(open_read) -> None:
    """#862 §5.5 amendment 5a (*Lifetime*): the generation lease is
    revalidated before installation. Right after the cut handle's release,
    in a fresh read, every generation the build's cut read must still carry
    this process's unexpired reader lease and admit a reader; otherwise
    (another owner collected or took it over during a long build, or the
    lease cannot be read) nothing the build read is installed:
    ``GenerationLeaseLost`` keeps every provider the handle covered at its
    last coherent publication, as an expiry does. A build with no held cut
    checks nothing."""
    if not _cctally_read_model_query.held_build():
        return
    cut = _cctally_read_model_query.build_cut()
    if cut is None:
        return
    import _cctally_read_model_owner
    providers = tuple(item.provider for item in cut.providers)
    try:
        held = _cctally_read_model_owner.reader_leases_held(
            open_read(), cut.generations)
    except Exception as exc:  # noqa: BLE001 — unvalidated: never installed
        _cctally_read_model_owner._diagnostic(
            "read-model-capture", "lease-unverified", exc=exc)
        raise _cctally_read_model_query.GenerationLeaseLost(
            providers, cut.generations) from exc
    lost = [item.generation for item in cut.providers
            if item.generation not in held]
    if lost:
        _cctally_read_model_owner._diagnostic(
            "read-model-capture", "lease-lost",
            detail="generations=" + ",".join(str(g) for g in lost))
        raise _cctally_read_model_query.GenerationLeaseLost(providers, lost)


def _tui_restamp(sig, retractions):
    """The ``data_version`` re-derivation the end of a build applies when it
    serves a provider in place that its start did not (#862 F14)."""
    if sig is None:
        return None
    import _cctally_read_model_serving

    def restamp(frozen):
        return _snapshot_data_version(
            *_cctally_read_model_serving.published_signature(
                frozen, sig, retractions))
    return restamp


def _tui_drop_retired_claude_owners() -> None:
    """#862 T11 (§5.9): a build the Claude cut served to its end retains no
    Group A bucket cache or current-bucket accumulator, which only a build
    with no matching cut fills. Its watermarks stop at that build while the
    projections serve, and its warm catch-up cannot see a non-maximum delete
    committed meanwhile, so a later cold build starts it from scratch (the
    T9 `SessionCache` rule, once per cold use). The weekref cost cache stays:
    the reset-event trend and history weeks still read it on a warm build."""
    if _cctally_read_model_query.build_cut("claude") is None:
        return
    # #1135 (§5.9): and the top-level panels' owners, when a cold build
    # filled them; after the handle ends, so no cleanup spends the pin.
    if not _cctally_read_model_query.in_route():
        _tui_retire_cold_claude_owners()
    dashboard_module = sys.modules.get("_cctally_dashboard")
    if dashboard_module is None:
        return
    sc = _cctally()._load_sibling("_lib_snapshot_cache")
    dashboard_module._rm_drop_cold_cache("group_a", sc.reset_group_a_state)


def _tui_install_build_cut():
    """Open the build's cut handle (#862 §5.5 amendment 5a) and install its
    cut held for the build; returns the token the build's ``finally``
    resets (the handle: ``_cctally_read_model_query.opened_handle``).

    Each provider is decided on its own: the cut, read in the handle's
    snapshot, covers the providers whose generation matches its head, and
    each provider's consumers read projections only through it
    (``_cctally_read_model_query.read_through``), in that snapshot. A
    provider the cut does not cover (disarmed, bootstrapping, rebuilding, a
    capture the fallback could not make) is kept at its last coherent
    publication or keeps its cold paths, so a publication is never built
    from a partial or mixed cut. A handle whose cut covers nothing is
    released at once: such a build reads no projection, and the stamps of
    a kept provider are its publication's. A keep-plan retry
    (``_TUI_KEEP_PLAN``) and the cache-only fallback of a build with no
    next tick (``_TUI_COLD_PLAN``) open none. Every handle pins under the
    one ceiling (``PIN_CEILING_SECONDS``, §1 Amendment F1, F1.2). A step-2
    handoff that committed and then could not pin its cut opens no second
    cut (§1 F2.2, revision 5): ``HandoffRefused`` unwinds this attempt, and
    the coherent build publishes through the keep plan."""
    import _cctally_read_model_owner
    handle = None
    if not _TUI_KEEP_PLAN.get() and not _TUI_COLD_PLAN.get():
        refused: list = []
        if _TUI_WALK_FAILED_BUILD.get():
            # #1196 spec §6.6: a failed walk's tick never projects its prefix.
            handle = _cctally_read_model_owner.open_build_cut(
                ("claude", "codex"), refused=refused, may_project=False)
        else:
            handle = _cctally_read_model_owner.open_build_cut(
                ("claude", "codex"), refused=refused)
        if refused:
            if handle is not None:
                handle.release()
            raise _cctally_read_model_query.HandoffRefused(tuple(refused))
    cut = handle.cut if handle is not None else None
    if handle is not None and cut is None:
        handle.release()
    return _cctally_read_model_query.install_build_cut(
        cut, handle=handle if cut is not None else None, opened=handle)


def _tui_precompute_outcome(compute, *args) -> tuple:
    """``(value, None)`` from ``compute(*args)``, or ``(None, exc)`` when it
    raised: an owner precompute run before the cut handle opens (#862 §5.5
    amendment 5a), whose failure is recorded where the build publishes it."""
    try:
        return compute(*args), None
    except Exception as exc:  # noqa: BLE001 — settled by the publishing leg
        return None, without_tracebacks(exc)


def _tui_doctor_precompute_leg(now_utc: dt.datetime,
                               runtime_bind: "str | None", capture, *,
                               outcome: "tuple | None" = None) -> dict:
    """The dashboard build's Doctor block (#268 M4 spec §6), which always
    yields one: a failure is recorded through ``capture(leg, database,
    exc)`` and yields the fail block.

    AD28: owner work, inside `_tui_owner_precompute_scope()` and a "doctor"
    phase its caller opens. ``outcome``: a `_tui_precompute_outcome` the
    build computed before its cut handle opened (#862 §5.5 amendment 5a),
    settled here without computing again."""
    if outcome is None:
        outcome = _tui_precompute_outcome(
            _tui_precompute_doctor_payload, now_utc, runtime_bind)
    value, exc = outcome
    if exc is None:
        return value
    fail_block = _tui_doctor_fail_block(now_utc, exc)
    capture("doctor-precompute", "other", exc)
    return fail_block


def _tui_envelope_config_precompute_leg(raw_config: dict, capture, *,
                                        outcome: "tuple | None" = None
                                        ) -> "dict | None":
    """The dashboard build's config / update-state precompute (#268 M4 spec
    §6). A failure is recorded through ``capture(leg, database, exc)`` and
    yields None, so the envelope falls back to its inline reads.

    AD28: owner work, inside `_tui_owner_precompute_scope()` and an
    "envelope.precompute" phase, as the Doctor leg is; ``outcome`` as
    there."""
    if outcome is None:
        outcome = _tui_precompute_outcome(
            _tui_precompute_envelope_config, raw_config)
    value, exc = outcome
    if exc is None:
        return value
    capture("envelope-precompute", "other", exc)
    return None


def _tui_kept_frame_precomputes(now_utc: dt.datetime,
                                runtime_bind: "str | None",
                                raw_config: dict, capture, *,
                                outcomes: tuple = (None, None)) -> tuple:
    """The precomputes of a build that ended to keep its publisher's last
    coherent frame (#787 / #861 spec 5.11), ``(doctor_payload,
    envelope_precompute)``: the same owner scope, phases and legs as the
    build's own call in `_tui_build_snapshot_once`. That call opens the
    phases at its call site; this one runs in the build's
    `_TuiStoreRefusalPending` handler, so it opens them here, where the
    phase-name audit does not count them twice. ``outcomes``: the
    `_tui_precompute_outcome` pair the build had already computed, if any."""
    with _tui_owner_precompute_scope():
        with _perf.phase("doctor"):
            doctor_payload = _tui_doctor_precompute_leg(
                now_utc, runtime_bind, capture, outcome=outcomes[0])
        with _perf.phase("envelope.precompute"):
            envelope_precompute = _tui_envelope_config_precompute_leg(
                raw_config, capture, outcome=outcomes[1])
    return doctor_payload, envelope_precompute


def _tui_precompute_doctor_payload(
    now_utc: dt.datetime,
    runtime_bind: "str | None",
    *,
    use_memo: bool = True,
) -> dict:
    """Precompute the dashboard envelope's small doctor block, via the
    short-TTL memo (#268 M4, spec §6).

    Returns the SAME ``{severity, counts, generated_at, fingerprint,
    rebuild_worker}`` dict (``_lib_doctor.envelope_block``)
    ``snapshot_to_envelope`` used to build inline (or a synthetic FAIL block
    with ``_error`` on a doctor gather/checks failure), so moving the
    computation onto the snapshot is byte-identical for a given
    ``now_utc``/``runtime_bind``. Guarded by ``doctor_payload_memo`` so
    back-to-back warm rebuilds don't re-fork the `security` keychain
    subprocess every tick.
    """
    c = _cctally()

    def _compute(now: dt.datetime, bind: "str | None") -> dict:
        # #1216 §5.7: the build's deferred owner cache open, once, before
        # this memo-miss gather (none outside a deferring build).
        deferred = _TUI_DEFERRED_CACHE_OWNER_OPEN.get()
        if deferred is not None:
            _TUI_DEFERRED_CACHE_OWNER_OPEN.set(None)
            deferred()
        try:
            _ld = c._load_sibling("_lib_doctor")
            # #789 fix round 1: a dashboard build's owner lends the census its
            # memoized Codex listing (spec 5.8), so an idle covered dashboard
            # does not re-walk every Codex location each memo period. Without
            # one, a caller's own `codex_census_owner` (the update thread's,
            # read-only) stands, or the census lists once, as a one-shot.
            owner = _TUI_CODEX_SCOPE_OWNER.get()
            census_owner = (
                c._load_sibling("_cctally_cache").codex_census_owner(owner)
                if owner is not None else contextlib.nullcontext())
            with _perf.phase("doctor.gather"), _tui_doctor_gather_scope(), \
                    census_owner:
                _doc_state = c.doctor_gather_state(
                    now_utc=now, runtime_bind=bind)
            with _perf.phase("doctor.checks"):
                _doc_report = _ld.run_checks(_doc_state)
            return _ld.envelope_block(_doc_report)
        except Exception as exc:  # noqa: BLE001 — never crash the rebuild
            return _tui_doctor_fail_block(now, exc)

    # AD28: the owner always publishes a block. A memo that raises is
    # bypassed (the gather runs without it); a gather that raises yields the
    # base envelope's inline FAIL block, never `None` and never an exception.
    if use_memo:
        try:
            sc = c._load_sibling("_lib_snapshot_cache")
            # #973 spec 5.9: the quota conflict revision is a memo key.
            try:
                handed = _TUI_TICK_DOCTOR_DEPENDENCY.get()
                if (handed is not None
                        and handed[0] == _tui_cache_write_stamp()):
                    dependency = handed[1]
                else:
                    dependency = c._load_sibling(
                        "_cctally_doctor").codex_quota_conflict_dependency()
            except Exception:  # noqa: BLE001 — the TTL alone still holds
                dependency = None
            return sc.doctor_payload_memo(
                now_utc, runtime_bind, ttl_s=sc.DOCTOR_MEMO_TTL_S,
                compute=_compute, dependency=dependency,
            )
        except Exception:  # noqa: BLE001 — fall through to the plain gather
            pass
    return _compute(now_utc, runtime_bind)


def _tui_doctor_fail_block(now: dt.datetime, exc: BaseException) -> dict:
    """The base envelope's inline Doctor FAIL block (`snapshot_to_envelope`'s
    fallback; dashboard `_iso_z`: strftime, no microseconds), so a Doctor
    failure serves the same shape wherever it is computed. ``_error`` marks
    it for owner recomputation (AD28)."""
    return {
        "severity": "fail",
        "counts": {"ok": 0, "warn": 0, "fail": 1},
        "generated_at": now.astimezone(dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "fingerprint": "sha1:" + ("0" * 40),
        "rebuild_worker": None,
        "_error": f"{type(exc).__name__}: {exc}",
    }


def _tui_doctor_payload_needs_owner(snap) -> bool:
    """Whether a published snapshot's Doctor block awaits an owner's
    recomputation (AD28): none at all, or one recording a gather exception
    (``_error``). A stats deferral frame keeps its prior payload or the
    placeholder until a build replaces it (#997 D10), so it never does."""
    if snap is None or _tui_snapshot_is_stats_deferral(snap):
        return False
    payload = getattr(snap, "doctor_payload", None)
    return payload is None or (isinstance(payload, dict)
                               and "_error" in payload)


def _deferred_doctor_placeholder(now_utc: dt.datetime) -> dict:
    """The schema-valid, privacy-safe doctor block a deferred frame carries
    while the real doctor gather cannot run (it opens stats repeatedly); the
    first successful snapshot replaces it with a real doctor payload."""
    return {
        "severity": "warn",
        "counts": {"ok": 0, "warn": 1, "fail": 0},
        "generated_at": now_utc.astimezone(dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "fingerprint": "sha1:" + ("0" * 40),
        "rebuild_worker": None,
    }


def _tui_rebuild_worker_value(now_utc: dt.datetime, fallback=None):
    """#997 D10: the doctor block's ``rebuild_worker`` value for a deferred
    frame (``{severity, summary}`` or ``None``), via a short-TTL memo.

    While an epoch rebuild is pending or running every live stats open
    defers, so neither the deferred startup frame nor a deferred tick can run
    the doctor gather; without this the chip would show only its placeholder
    for the whole run. The value comes from the worker snapshots alone
    (`_cctally_store.rebuild_worker_snapshot`: file reads, the stats.db
    header bytes and a `ps` probe; it never opens stats.db and takes no
    cctally lock, because the detached worker owns maintenance-exclusive)
    through the same `_lib_doctor` assessment as the `db.rebuild_worker`
    check. Never raises: a failure returns ``fallback``.
    """
    try:
        c = _cctally()
        sc = c._load_sibling("_lib_snapshot_cache")

        def _compute(now: dt.datetime):
            _ld = c._load_sibling("_lib_doctor")
            _cd = c._load_sibling("_cctally_doctor")
            return _ld.rebuild_worker_envelope_value(
                _cd._gather_rebuild_workers(), now)

        return sc.rebuild_worker_memo(
            now_utc, ttl_s=sc.REBUILD_WORKER_MEMO_TTL_S, compute=_compute)
    except Exception:  # noqa: BLE001 — a frame must never fail on this
        return fallback


def _tui_precompute_envelope_config(raw_config: dict) -> dict:
    """Precompute the config / update-state reads `snapshot_to_envelope`
    needs (#268 M4, spec §6).

    Returns ``{config, update_state, update_suppress}``, and
    ``pricing_notice`` while one is pending (#1185): the raw
    ``load_config()`` dict (the envelope layers the display-tz override on it
    purely and reads the alerts/budget/dashboard blocks off it) plus the
    update-state / update-suppress payloads with the SAME error sentinels the
    envelope used inline, so the derived ``update`` block is unchanged.
    """
    c = _cctally()
    try:
        update_state = c._load_update_state()
    except c.UpdateError:
        update_state = {"_error": "update-state.json invalid"}
    except Exception:
        update_state = {"_error": "update-state.json read failed"}
    try:
        update_suppress = c._load_update_suppress()
    except Exception:
        update_suppress = {"skipped_versions": [], "remind_after": None}
    notice = c._cctally_pricing_pack.pending_notice()
    return {
        "config": raw_config,
        "update_state": update_state,
        "update_suppress": update_suppress,
        **({} if notice is None else {"pricing_notice": notice}),
    }


def _tui_open_observed_cache(c):
    """The dispatch read's cache handle, opened after observing its file (#857).

    ``(opened_file, conn)``: `_tui_cache_file_before_open`'s observation and
    the handle opened immediately after it, so the Codex quota-dependency
    identity read on ``conn`` is bound to ``opened_file`` strictly.

    When that observation fails, the handle has opened anyway, and the usual
    cause is the absence this very open repaired: a fresh install's first
    dispatch read is what creates cache.db. Nothing binds an identity to that
    handle — a stat taken after an open cannot show which file the open got —
    so it is closed, the file observed again, and a second handle opened,
    which is bound exactly like any other. Without that, a fresh install's
    first dispatch key would carry no identity and its second would carry one,
    and the second tick would pay a full rebuild for nothing. A second failed
    observation is final: ``opened_file`` stays ``None`` and so does the
    identity (rebuild). The extra open happens only on a tick whose file could
    not be observed, never on an ordinary tick.
    """
    opened_file = _tui_cache_file_before_open()
    conn = _tui_open_cache_read()
    if opened_file is not None:
        return opened_file, conn
    conn.close()
    opened_file = _tui_cache_file_before_open()
    return opened_file, _tui_open_cache_read()


#: The identity a read records when the Claude content revision cannot be read
#: at all (`StatsContentRevisionUnreadable`: a malformed store, or more than one
#: publication stamp). Untrusted exactly like ``absent``: its published leg is
#: a fresh nonce per read, and a bracket compares it as ``("unreadable",)``.
_TUI_UNREADABLE_CONTENT_REVISION = _content_revision.ContentRevision(
    "unreadable", None, None)


def _tui_read_content_revision(stats_conn):
    """``(ContentRevision, error)`` for one read of the Claude content
    revision (#1050 spec 4.4). An unreadable identity is never an empty one:
    it is `_TUI_UNREADABLE_CONTENT_REVISION`, and the error is returned so the
    dispatch read can record it in the tick's failure capture."""
    try:
        return _content_revision.read_claude_content_revision(stats_conn), None
    except _content_revision.StatsContentRevisionUnreadable as exc:
        return (_TUI_UNREADABLE_CONTENT_REVISION,
                without_tracebacks(exc))


def _tui_read_claude_input_identity(stats_conn):
    """``(SnapshotSignature, ContentRevision)``: the dispatch read on its
    own, for a caller of `_tui_build_source_bundle` that has no tick (a bench,
    a test). It must be read BEFORE the Claude inputs it is passed with are
    assembled, exactly as the tick's dispatch read is (#1050 spec 4.5 item 3).
    """
    sink: list = []
    try:
        signature = _tui_compute_dispatch_signature(
            stats_conn, revision_sink=sink)
    except QuotaProjectionIncomplete:
        # #496 S5b §4.7: a caller with no tick has no failure capture, so the
        # typed refusal propagates as itself rather than through a broad
        # handler that would sanitize its cause and remedy away. The typed
        # handler is also what satisfies
        # `tests/test_selector_state_496_s5b.py::test_the_tui_catches_the_refusal_before_its_broad_handlers`,
        # which counts one at every tick-less caller of the dispatch read.
        raise
    return signature, sink[0][0]


def _tui_resolve_codex_speed() -> str:
    """Capture the CLI pricing selector for dispatch, source and cycle stamps."""
    return _cctally()._resolve_codex_speed("auto")


def _tui_compute_dispatch_signature(stats_conn, *, with_codex_dependency=False,
                                    revision_sink=None):
    """Composite data-version signature for the three-path dispatch (#268 M5.1).

    Cheap ``MAX(id)`` b-tree descents over cache.db + stats.db, the reset-event
    change-signal, and the module generation counter (spec §3). ``stats_conn``
    is the already-open stats.db connection the rebuild holds; a throwaway
    cache.db connection is opened for the ``session_entries`` / ``codex`` legs.
    ``compute_signature`` never raises (each leg degrades to 0 on a missing
    table); a cache-open failure propagates so the caller skips the idle path
    and does a full rebuild.

    ``with_codex_dependency`` (#857) returns ``(signature, codex_dependency)``
    instead: the Codex quota-dependency identity read on the SAME throwaway
    handle (`_tui_open_observed_cache`), strictly bound to the file observed
    before that handle opened, and read in the SAME read transaction as the
    signature's cache legs — so a commit landing between the two cannot pair
    an older signature with a newer identity in one dispatch key. The tick
    pays no second connection for it. ``None`` when it cannot be established,
    which the idle gate treats as "rebuild".

    #1050 spec 4.5 item 1: the stats.db Claude content revision is read here,
    beside the other stats legs and before every builder, and its published
    leg is the signature's ``claude_content_revision``. ``revision_sink``, a
    list, receives ``(ContentRevision, error)``: the identity the tick passes
    to `_tui_build_source_bundle` as its Claude input identity, and the
    `StatsContentRevisionUnreadable` (else ``None``) the tick records in its
    failure capture. An unreadable revision never idles the tick: its leg is a
    fresh nonce, like every untrusted state's.
    """
    # #862 §5.5 amendment 5a: a held build stamps only from its cut handle.
    _cctally_read_model_query.require_handle("dispatch signature")
    c = _cctally()
    sc = c._load_sibling("_lib_snapshot_cache")
    # Same gate as `_tui_build_source_bundle`, for the same reason: this is the
    # second caller of `codex_stats_digest`, whose relation table reads the two
    # projection tables from a pure kernel (#496 S5b section 4.7).
    from _cctally_quota import assert_projection_readable
    with _tui_store_access().read_group(stats_conn):        # #1218
        assert_projection_readable(stats_conn)
        content_revision, revision_error = _tui_read_content_revision(
            stats_conn)
    if revision_sink is not None:
        revision_sink.append((content_revision, revision_error))
    if with_codex_dependency:
        opened_file, cache_conn = _tui_open_observed_cache(c)
    else:
        opened_file, cache_conn = None, _tui_open_cache_read()
    try:
        # One deferred read transaction on the cache handle: it pins nothing
        # until `compute_signature`'s first cache read, and every cache read
        # after that — the signature's legs and the identity's — shares that
        # snapshot. The stats legs stay statement-scoped, as before.
        with sc.one_read_snapshot(cache_conn):
            signature = sc.compute_signature(
                cache_conn,
                stats_conn,
                generation=sc.current_generation(),
                codex_stats_digest=codex_stats_digest(stats_conn),
                accounts_digest=accounts_identity_digest(stats_conn),
                claude_stats_digest=claude_stats_digest(stats_conn),
                claude_weekly_retired_digest=(
                    claude_weekly_retired_digest(stats_conn)),
                claude_content_revision=_content_revision.revision_leg(
                    content_revision),
            )
            if not with_codex_dependency:
                return signature
            return signature, _tui_read_codex_quota_dependency(
                cache_conn, opened_file=opened_file, site="dispatch",
            )
    finally:
        cache_conn.close()


def _tui_read_calibration_dependency(stats_conn) -> tuple:
    """The dispatch key's `calibration_dependency` component (#1015 spec 5.4).

    A tuple of the calibration sidecar's file identity
    (``(st_ino, st_size, st_mtime_ns)``, or None when it is absent), the
    correction-lineage digest (completed batches, their footprints, and the
    reviewed decision rows with their op coordinates) and the supersession
    digest (the explicit rows and the transitions' frozen lineage).

    What the forecast refusal and the rate-change array's supersession label
    depend on, and what no dispatch-signature leg reads: a sweep that only
    rewrites the sidecar (a refit, an annotation, a recorded attempt) moves
    the first leg, a correction batch moves the second. Both digests go
    through `_stats_relations_digest` on ``stats_conn``, the connection the
    tick already holds, each under its own memo namespace, so an unchanged,
    settled stats file costs no relation scan and no extra connection, and
    the sidecar leg is one ``stat()``. A sidecar that cannot be ``stat``-ed
    for another reason is its own stable value: the reader treats it as no
    calibration on every tick, so there is nothing to rebuild for.
    """
    qmg = _cctally()._load_sibling("_cctally_quota_model")
    try:
        st = os.stat(qmg.calibration_path())
        sidecar = (st.st_ino, st.st_size, st.st_mtime_ns)
    except FileNotFoundError:
        sidecar = None
    except OSError as exc:
        sidecar = ("unreadable", exc.errno)
    return (
        sidecar,
        calibration_basis_digest(stats_conn),
        calibration_supersession_digest(stats_conn),
    )


def _tui_render_key(display_tz_pref_override, raw_config) -> tuple:
    """The config-derived half of the dispatch key (the idle gate's render
    key): the resolved display-tz override and the full raw config."""
    return (
        display_tz_pref_override,
        json.dumps(raw_config, sort_keys=True, default=str),
    )


def _snapshot_next_day_start(prior, display_tz):
    """The UTC instant at which ``prior``'s display-tz day ends (#789 spec
    5.9): the forward day-change boundary `_snapshot_period_rolled_over`
    tests by day label. None without a build instant."""
    prev = getattr(prior, "generated_at", None)
    if prev is None:
        return None
    if display_tz is not None:
        local = prev.astimezone(display_tz)
        nxt = dt.datetime.combine(local.date() + dt.timedelta(days=1),
                                  dt.time(0), tzinfo=display_tz)
    else:
        local = prev.astimezone()  # internal fallback: host-local intentional
        nxt = dt.datetime.combine(
            local.date() + dt.timedelta(days=1), dt.time(0)
        ).astimezone()  # internal fallback: host-local intentional
    return nxt.astimezone(dt.timezone.utc)


def _available_account_weeks(snap) -> tuple:
    """The available children of ``snap`` (#960)."""
    return tuple(child for child in getattr(snap, "claude_account_weeks", ())
                 if child.current_week is not None)


def _account_week_boundaries(snap, after: dt.datetime) -> tuple:
    """The instants later than ``after`` at which a child of ``snap`` (#960)
    changes what it can serve. A clock before the child's cycle (rollback,
    pinned build) also needs its effective start as a template boundary.
    An expiry the build already withheld is not one, or it would never settle."""
    return tuple(
        instant for child in _available_account_weeks(snap)
        for instant in (child.current_week.week_start_at,
                        child.current_week.week_end_at,
                        child.current_week.five_hour_expires_at)
        if instant is not None and instant > after)


def _snapshot_forward_boundaries(prior):
    """The absolute instants at or after which `_snapshot_period_rolled_over`
    holds for ``prior``'s current week (#789 spec 5.9): the week end and the
    5-hour reset, and each account child's own (#960). One source for the
    idle gate and the dashboard's deadline scheduler, so the two cannot
    diverge."""
    built = getattr(prior, "generated_at", None)
    children = () if built is None else _account_week_boundaries(prior, built)
    cw = getattr(prior, "current_week", None)
    if cw is None:
        return children
    return tuple(
        instant for instant in (getattr(cw, "week_end_at", None),
                                getattr(cw, "five_hour_resets_at", None))
        if instant is not None) + children


def _snapshot_period_rolled_over(prior, now_utc, display_tz):
    """True if a day/week/month boundary was crossed since ``prior`` was built.

    The idle short-circuit reuses ``prior``'s period rows, which is only valid
    while the current day/week/month is unchanged (spec §3). A day change in the
    display tz subsumes a month change (a new month starts on a new day), so
    daily+monthly reduce to one day-label compare. Weekly rollover is checked
    against the subscription week's absolute boundaries carried on
    ``prior.current_week`` (reset-anchored UTC datetimes) — a week can roll at a
    mid-day reset hour without the calendar day changing.

    The 5-hour block is also boundary-checked here (#268 M5 Finding 4): a 5h
    reset with zero new usage across a full window on a truly-idle dashboard
    advances no DB signature and crosses no calendar day, so without this leg the
    idle path would keep serving the prior "current block" past its reset. The
    reset-anchored UTC instant carried on ``prior.current_week.five_hour_resets_at``
    forces a full rebuild once ``now`` reaches it, re-anchoring the block.
    """
    prev = getattr(prior, "generated_at", None)
    if prev is None:
        return True

    def _day(dtm):
        # Day label in the resolved display tz — matches how the daily builder
        # buckets (display tz, host-local when None). Not a user-facing render,
        # only a same-day equality check.
        localized = dtm.astimezone(display_tz) if display_tz is not None \
            else dtm.astimezone()  # internal fallback: host-local intentional
        return localized.strftime("%Y-%m-%d")

    if _day(prev) != _day(now_utc):
        return True
    cw = getattr(prior, "current_week", None)
    if cw is not None:
        week_start = getattr(cw, "week_start_at", None)
        if week_start is not None and now_utc < week_start:
            return True
    if any(now_utc < child.current_week.week_start_at
           for child in _available_account_weeks(prior)):
        return True
    # The week end, and the 5h block rollover (#268 M5 Finding 4): the reset
    # instant is the reset-anchored UTC end of the active block (already
    # suppressed to None by `_tui_build_current_week` once it has elapsed, so
    # a non-None value is a future boundary at build time). Once now crosses
    # it, force a full rebuild so the blocks panel re-anchors even with zero
    # new usage. #789: the same instants schedule the dashboard's due tick.
    return any(now_utc >= boundary
               for boundary in _snapshot_forward_boundaries(prior))


def _tui_build_idle_snapshot(prior, *, now_utc, precompute_envelope,
                             runtime_bind, raw_config, errors,
                             display_tz_pref_override=None,
                             source_stats_conn=None,
                             source_display_tz_name=None,
                             source_display_tz: dt.tzinfo | None = None,
                             codex_ingest_contended=False,
                             codex_ingest_failed=False,
                             claude_ingest_contended=False,
                             claude_ingest_failed=False,
                             failures=None,
                             stats_heal_attempted=False,
                             codex_dependency,
                             claude_input_identity,
                             codex_speed=None,
                             codex_root_scope=None,
                             codex_scope_evidence=None,
                             frozen_sources=None,
                             owner_precomputes=None):
    """Fresh snapshot reusing ``prior``'s heavy rows, re-patching only the
    time-derived fields + the doctor payload / envelope precompute on each idle
    tick (spec §3 idle path).

    ``dataclasses.replace`` builds a NEW ``DataSnapshot`` sharing ``prior``'s
    immutable row objects (never mutated in place — Codex F7), so an SSE client
    thread serializing the previously-published snapshot can't observe a torn
    value. ``generated_at`` moves to ``now_utc`` (drives the envelope's display
    block + the emitted timestamp); ``last_sync_at`` refreshes (the ingest ran,
    so "synced Xs ago" resets); the doctor payload is refreshed through the TTL
    memo so the doctor chip stays live on a long-idle dashboard (Codex F6). All
    the wall-clock countdowns / freshness ages are computed from a LIVE now at
    envelope-render time (the SSE loop passes its own ``now_utc`` /
    ``time.monotonic()``), so nothing else needs patching here.

    ``envelope_precompute`` is ALSO refreshed each idle tick (#268 M5 Finding 1):
    since M4 the envelope reads update-state / update-suppress off the snapshot's
    ``envelope_precompute`` rather than re-reading the JSON files per client.
    ``_DashboardUpdateCheckThread`` writes ``update-state.json`` OUT OF BAND
    (advancing no DB signature and no config render key), so carrying
    ``prior.envelope_precompute`` forward would freeze the version banner on a
    long-idle / --no-sync dashboard until new usage or a config edit lands. This
    mirrors the doctor-on-idle treatment (spec §6): config is render-key-stable on
    the idle path (the short-circuit only runs when the render key — which bundles
    the full raw config — is unchanged), so recomputing is cheap small-JSON I/O,
    not CPU, and byte-matches a full rebuild's envelope for the same state.

    ``codex_dependency`` (#857) is this tick's Codex quota-dependency identity,
    REQUIRED with no default for the reason `_tui_source_bundle_can_idle`
    states: ``None`` idles no Codex generation.

    ``claude_input_identity`` (#1050 spec 4.5 item 3) is this idle tick's
    dispatch read, ``(SnapshotSignature, ContentRevision)``, REQUIRED with no
    default: the bounded source adapter below supplies ``prior``'s Claude
    values, which were built under the stored key this read equals, so this
    read is the identity that certifies them — never the adapter's own later
    start read.
    """
    import time
    doctor_payload = prior.doctor_payload
    envelope_precompute = prior.envelope_precompute
    if precompute_envelope:
        # #862 §5.5 amendment 5a: ``owner_precomputes`` is the
        # ``(doctor, envelope)`` pair of `_tui_precompute_outcome`s the build
        # computed before its cut handle opened; a caller without them
        # computes them here.
        doctor_outcome, envelope_outcome = owner_precomputes or (None, None)
        if doctor_outcome is None:
            doctor_outcome = _tui_precompute_outcome(
                _tui_precompute_doctor_payload, now_utc, runtime_bind)
        if envelope_outcome is None:
            envelope_outcome = _tui_precompute_outcome(
                _tui_precompute_envelope_config, raw_config)
        if doctor_outcome[1] is None:
            doctor_payload = doctor_outcome[0]
        else:
            errors.append(f"doctor-precompute: {doctor_outcome[1]}")
        if envelope_outcome[1] is None:
            envelope_precompute = envelope_outcome[0]
        else:
            errors.append(f"envelope-precompute: {envelope_outcome[1]}")
    idle_failures = failures if failures is not None else []
    # #1018 twin spec 5.5: the idle tick re-runs the card's confirming-reading
    # lookup and re-derives its freshness at this instant, because a flat
    # reading adds an index row but no stored row and leaves the dispatch
    # signature unchanged. The card is replaced, never mutated; on a stats
    # error the prior card (and below, the prior source copies) is kept and
    # the failure is captured like the source adapter's own.
    # #960: each account's child refreshes the same way; the owner's takes the
    # card refreshed here, and a failed lookup keeps that child as it was.
    current_week = prior.current_week
    current_week_refresh_failed = False
    account_weeks = list(getattr(prior, "claude_account_weeks", ()))
    if source_stats_conn is not None and (
            current_week is not None or account_weeks):
        reading_cfg = _tui_oauth_usage_cfg(raw_config)

        def refresh_reading(card) -> "tuple[Any, bool]":
            try:
                return refresh_current_week_reading(
                    card, source_stats_conn, now_utc,
                    oauth_usage_cfg=reading_cfg), False
            except sqlite3.Error as exc:
                _tui_capture_sync_failure(
                    source_stats_conn,
                    errors,
                    idle_failures,
                    leg="current-week-refresh",
                    database="stats_or_cache",
                    exc=exc,
                    stats_heal_attempted=stats_heal_attempted,
                )
                return card, True

        if current_week is not None:
            current_week, current_week_refresh_failed = refresh_reading(
                current_week)
        for index, child in enumerate(account_weeks):
            card = child.current_week
            if card is None:
                continue
            # Equal, not identical: a restored freeze decodes two objects.
            fresh = (current_week if card == prior.current_week
                     else refresh_reading(card)[0])
            if fresh is not card:
                account_weeks[index] = dataclasses.replace(
                    child, current_week=fresh)
    current_week_refreshed = current_week is not prior.current_week
    source_bundle = prior.source_bundle
    # #857: whether the bounded source adapter below scheduled the Codex pass.
    source_attempt: dict[str, bool] = {}
    # #888 S2 §5.1/§5.2: what this tick publishes as the retention outcome.
    # A tick that neither clocks nor runs the adapter keeps the prior's.
    prior_retained_failure = bool(getattr(prior, "retained_failure", False))
    idle_retention = (prior_retained_failure,
                      getattr(prior, "retained_providers", frozenset()))
    if source_bundle is not None:
        try:
            prior_claude = source_bundle.sources["claude"]
            prior_codex = source_bundle.sources["codex"]
            # #350 spec §3.3: once the Codex cycle decision deadline has passed
            # the idle clock is no longer entitled to speak for the cycle — its
            # public-history view cannot re-resolve it — so fall through to the
            # bounded source-adapter path, which rebuilds Codex authoritatively.
            #
            # #857: `codex_dependency` is this tick's Codex quota-dependency
            # identity; a Codex generation of any availability idles only
            # while it equals the identity that generation was built from, and
            # the settled cycle-unavailable one never across a failed or
            # contended Codex ingest.
            if (
                _tui_source_bundle_can_idle(
                    source_bundle,
                    codex_dependency=codex_dependency,
                    codex_ingest_degraded=(
                        codex_ingest_failed or codex_ingest_contended
                    ),
                    now_utc=now_utc,
                    codex_root_scope_changed=(
                        _tui_codex_root_scope_identity(
                            getattr(prior, "codex_root_scope", None))
                        != _tui_codex_root_scope_identity(codex_root_scope)),
                    retained_failure=bool(
                        getattr(prior, "retained_failure", False)),
                )
                and not codex_decision_deadline_passed(prior_codex, now_utc)
            ):
                # #1196 §6.3: a provider the build's decisions serve in
                # place (``frozen_sources``: failed or rebuilding) is never
                # re-clocked. `finish` replaces the clocked object anyway,
                # but the clock's rolling read would still run against a
                # store its publication does not describe.
                frozen = frozen_sources or {}
                claude = (prior_claude if "claude" in frozen
                          else _refresh_claude_source_clock(
                              prior_claude,
                              current_week=current_week,
                              now_utc=now_utc,
                              raw_config=raw_config,
                              refresh_current_week=(
                                  not current_week_refresh_failed),
                          ))
                codex = (prior_codex if "codex" in frozen
                         else refresh_codex_session_titles(
                             refresh_codex_source_clock(
                                 prior_codex, now_utc=now_utc)))
                # #888 S2: the idle clock re-verified both generations (it
                # never runs while the marker is set) and retains nothing.
                idle_retention = (prior_retained_failure, frozenset())
                if claude is not prior_claude or codex is not prior_codex:
                    antigravity = source_bundle.sources["antigravity"]
                    # #862 §5.10: a reclock rebuilds no provider, so the
                    # counts the providers were built at carry over.
                    source_bundle = dataclasses.replace(
                        source_bundle,
                        sources={
                            "claude": claude,
                            "codex": codex,
                            "antigravity": antigravity,
                            "all": compose_all_sources(
                                claude, codex, antigravity),
                        },
                    )
            elif source_stats_conn is not None:
                # A provider can become coherent without changing the global
                # data signature (notably after its post-projection certificate
                # is written). Re-run only the bounded source adapter while
                # preserving the already-idle legacy snapshot rows.
                source_snapshot = (
                    dataclasses.replace(prior, current_week=current_week)
                    if current_week_refreshed else prior
                )
                if source_snapshot.doctor_payload is None:
                    source_snapshot = dataclasses.replace(
                        source_snapshot,
                        doctor_payload={
                            "severity": "fail",
                            "counts": {"ok": 0, "warn": 0, "fail": 1},
                            "generated_at": now_utc.isoformat(),
                            "fingerprint": "source-projection",
                        },
                    )
                legacy_envelope = _cctally().snapshot_to_envelope(
                    source_snapshot,
                    now_utc=now_utc,
                    # #1018 twin review F4: the configured freshness
                    # thresholds, as the idle clock uses, so the Claude
                    # source copies never flip label between ticks.
                    oauth_usage_cfg=_tui_oauth_usage_cfg(raw_config),
                    display_tz_pref_override=display_tz_pref_override,
                    runtime_bind=runtime_bind,
                )
                source_bundle = _tui_build_source_bundle(
                    stats_conn=source_stats_conn,
                    now_utc=now_utc,
                    display_tz_name=source_display_tz_name,
                    codex_ingest_contended=codex_ingest_contended,
                    codex_ingest_failed=codex_ingest_failed,
                    claude_ingest_contended=claude_ingest_contended,
                    claude_ingest_failed=claude_ingest_failed,
                    claude_cost_usd=prior.daily_total_cost_usd,
                    claude_total_tokens=prior.daily_total_tokens,
                    claude_data=_tui_project_claude_source_data(legacy_envelope),
                    common_range_start=_tui_common_source_range_start(
                        prior.daily_panel,
                        now_utc=now_utc,
                        display_tz=source_display_tz,
                    ),
                    projects_envelope=prior.projects_envelope,
                    prior_bundle=source_bundle,
                    raw_config=raw_config,
                    attempt=source_attempt,
                    evidence_eligible_at=getattr(
                        prior, "evidence_eligible_at", None),
                    claude_input_identity=claude_input_identity,
                    codex_speed=codex_speed,
                    codex_root_scope=codex_root_scope,
                    codex_scope_evidence=codex_scope_evidence,
                    frozen_sources=frozen_sources,
                    # #1156 spec §5.5: the held panels miss the legs the
                    # prior frame's record names, so a Claude state built
                    # from them carries the same `:f` as the full build's.
                    claude_failed_legs=(
                        _tui_claude_projection_legs(prior.panel_retry.legs)
                        if getattr(prior, "panel_retry", None) is not None
                        else ()),
                    claude_read_failures=prior.panel_read_failures,
                    claude_block_anchors=prior.blocks_panel_anchors,
                )
                # #888 S2: a validated adapter clears the marker; one whose
                # post-validation fell back to the prior bundle carries it.
                idle_retention = _tui_source_attempt_retention(
                    source_attempt, tail_failed=False,
                    prior_retained_failure=prior_retained_failure)
        except _StatsSnapshotCorruption:
            raise
        except QuotaProjectionIncomplete as exc:
            # #496 S5b §4.7, same reason as the two handlers in
            # `_tui_build_snapshot_once`: the branch below classifies against
            # the connection that faulted and would report a stats-or-cache
            # fault, which is the wrong cause and the wrong remedy.
            errors.append(f"quota-projection: {exc}")
            refusal, refusal_source = _tui_stats_refusal_fields(exc)
            idle_failures.append(SyncFailureAttribution(
                leg="quota-projection",
                database="other" if refusal is None else "stats",
                corruption=False,
                refusal=refusal, refusal_source=refusal_source,
            ))
            # #857: a failed adapter that scheduled the Codex pass may have
            # consumed accounting that committed after the dispatch read
            # (`_tui_withdraw_codex_quota_dependency`).
            source_bundle = (
                _tui_withdraw_codex_quota_dependency(prior.source_bundle)
                if source_attempt.get("codex_pass") else prior.source_bundle
            )
            idle_retention = _tui_idle_failure_retention(
                source_attempt, prior_retained_failure)
        except Exception as exc:  # noqa: BLE001 — retain prior complete bundle
            # #496 S3 §8 (F16). This branch read stats through
            # `source_stats_conn` and swallowed the failure into a plain
            # string, so it built no `SyncFailureAttribution`, never raised
            # `_StatsSnapshotCorruption`, and never reached the heal — and
            # `_sync_failure_envelope`, finding no typed attribution, fell to
            # its raw-text matcher and told the user to run
            # `cctally cache-sync --rebuild` for a STATS fault. Classify it at
            # the catch site instead, against the connection that faulted.
            if source_stats_conn is not None:
                _tui_capture_sync_failure(
                    source_stats_conn,
                    errors,
                    idle_failures,
                    leg="source-clock-refresh",
                    database="stats_or_cache",
                    exc=exc,
                    stats_heal_attempted=stats_heal_attempted,
                )
            else:
                errors.append(f"source-clock-refresh: {exc}")
            # #857: as in the handler above. A failure escalated as stats
            # corruption raised out of `_tui_capture_sync_failure` before this
            # line and never reaches it; the retained generation's accounting
            # provenance token refuses it on the heal's retry instead
            # (`_tui_codex_accounting_provenance_current`).
            source_bundle = (
                _tui_withdraw_codex_quota_dependency(prior.source_bundle)
                if source_attempt.get("codex_pass") else prior.source_bundle
            )
            idle_retention = _tui_idle_failure_retention(
                source_attempt, prior_retained_failure)
    # #1108 V3: the scope the kept or rebuilt bundle's Codex was built under,
    # never the scope this adapter attempted when it kept the prior bundle.
    if source_bundle is not None:
        codex_root_scope = _tui_published_codex_root_scope(
            source_bundle,
            source_attempt.get("codex_root_scope_applied", codex_root_scope))
    # #1156 spec §5.4: an idle copy of a frame with an outstanding record
    # still serves its incomplete panels, so it carries exactly one entry
    # naming them after this tick's own, rebuilt from the record (the
    # prior's lists are discarded, so copies of copies never stack). The
    # error keeps the prior stamp below.
    prior_retry = getattr(prior, "panel_retry", None)
    if prior_retry is not None:
        carried_text, carried_failure = _tui_panel_retry_carried(prior_retry)
        errors.append(carried_text)
        idle_failures.append(carried_failure)
    # #575: a repaired alert time changes nothing that ends an idle spell. A
    # tick that failed names its failure instead, so it keeps the prior's.
    alert_diagnostics = getattr(prior, "alert_diagnostics", ())
    if source_stats_conn is not None and not idle_failures:
        try:
            alert_diagnostics = unreadable_alert_times(source_stats_conn)
        except sqlite3.Error as exc:
            _tui_capture_sync_failure(
                source_stats_conn, errors, idle_failures, leg="alerts",
                database="stats", exc=exc,
                stats_heal_attempted=stats_heal_attempted)
    return dataclasses.replace(
        prior,
        current_week=current_week,
        claude_account_weeks=tuple(account_weeks),
        alert_diagnostics=alert_diagnostics,
        generated_at=now_utc,
        # #583 S2 §6.1: `last_sync_at` means "last SUCCESSFUL validation". A
        # clean idle tick IS one — it re-verified through four independent
        # gates that nothing changed, so the reused rows are genuinely
        # current. A tick that recorded an error retains the prior stamp
        # rather than reporting itself as a fresh success.
        last_sync_at=(time.monotonic() if not errors
                      else getattr(prior, "last_sync_at", None)),
        last_sync_error=("; ".join(errors) if errors else None),
        sync_failures=tuple(idle_failures),
        doctor_payload=doctor_payload,
        envelope_precompute=envelope_precompute,
        source_bundle=source_bundle,
        # #278 §1.4.1: an idle snapshot means the data-version signature is
        # unchanged (data stable) → force the hydration latch clear even if
        # ``prior`` was a hydrating seed/partial.
        hydrating=False,
        codex_root_scope=codex_root_scope,
        retained_failure=idle_retention[0],
        retained_providers=idle_retention[1],
    )


def _tui_empty_snapshot(
        now_utc: dt.datetime,
        pending: "_TuiStoreRefusalPending | None" = None) -> DataSnapshot:
    """First-paint placeholder with no data loaded yet, stating why when the
    first build was refused (``pending``)."""
    return DataSnapshot(
        current_week=None, forecast=None, trend=[], sessions=[],
        last_sync_at=None,
        last_sync_error="; ".join(pending.errors) if pending else None,
        sync_failures=pending.failures if pending else (),
        generated_at=now_utc,
        percent_milestones=[], weekly_history=[],
        weekly_periods=[], monthly_periods=[],
        blocks_panel=[], daily_panel=[],
    )


def _tui_first_snapshot(
        now_utc: dt.datetime, display_tz_pref_override) -> DataSnapshot:
    """The terminal UI's first frame: a build with no ingest, or the empty
    placeholder, which says why when stats.db was refused (#1199 §4.3)."""
    try:
        return _tui_build_snapshot(
            now_utc=now_utc, skip_sync=True,
            display_tz_pref_override=display_tz_pref_override,
        )
    except _TuiStoreRefusalPending as pending:
        return _tui_empty_snapshot(now_utc, pending)
    except _cctally().StatsDbMaintenanceError as exc:
        return _tui_empty_snapshot(now_utc, _tui_stats_read_pending(exc))
    except Exception:  # noqa: BLE001 — the first frame never blocks the UI
        return _tui_empty_snapshot(now_utc)


def _tui_record_advice(snap: DataSnapshot, advice: str) -> str:
    """``advice`` to start recording usage, or "" beside a failed sync or
    read (#1199): the usage may be recorded and only unread."""
    return "" if snap.last_sync_error else advice


def _stats_open_failure_is_corruption(exc: BaseException) -> bool:
    """Keep epoch deferral distinct from heal deferral and read failures."""
    c = _cctally()
    if isinstance(exc, c.StatsRebuildDeferred):
        return isinstance(exc, c.StatsHealDeferred)
    return True


def _tui_stats_retry_degraded_snapshot(
    *,
    now_utc: dt.datetime,
    exc: BaseException,
    precompute_envelope: bool,
    runtime_bind: "str | None",
) -> DataSnapshot:
    """Return a stable typed frame when the one fresh retry cannot open.

    Two cases share this helper and must stay distinguishable (#932 §4.1): a
    heal that DEFERRED (``exc`` is a `StatsRebuildDeferred`) builds the same
    explicit deferral frame the thrown path builds — hydrating, the hydrating
    source bundle, and the doctor placeholder plus the rebuild-worker
    aggregate, never the full doctor gather, which opens the index the
    detached heal owns. An exhausted corruption retry keeps the terminal frame
    (full doctor, ``hydrating=False``, ``deferred`` false).
    """

    deferral = isinstance(exc, _cctally().StatsRebuildDeferred)
    errors = [f"stats-open: {exc}"]
    doctor_payload = None
    envelope_precompute = None
    if precompute_envelope:
        try:
            envelope_precompute = _tui_precompute_envelope_config(load_config())
        except Exception as precompute_exc:  # noqa: BLE001
            errors.append(f"envelope-precompute: {precompute_exc}")
        if deferral:
            doctor_payload = _deferred_doctor_placeholder(now_utc)
            doctor_payload["rebuild_worker"] = _tui_rebuild_worker_value(now_utc)
        else:
            try:
                doctor_payload = _tui_precompute_doctor_payload(
                    now_utc, runtime_bind)
            except Exception as doctor_exc:  # noqa: BLE001
                errors.append(f"doctor-precompute: {doctor_exc}")
    replacements = {
        # #583 S2 §6.1: this produced no successful snapshot, and it builds
        # from the empty snapshot, so there is no earlier success to preserve.
        "last_sync_at": None,
        "last_sync_error": "; ".join(errors),
        "sync_failures": (
            _tui_deferral_attribution(exc) if deferral
            else SyncFailureAttribution(
                leg="stats-open",
                database="stats",
                corruption=_stats_open_failure_is_corruption(exc),
            ),
        ),
        "doctor_payload": doctor_payload,
        "envelope_precompute": envelope_precompute,
        "hydrating": deferral,
    }
    # #1179: a running or pending worker makes this frame loading; otherwise
    # nothing was read and nothing is about to be.
    unread = (PANEL_READ_IDS if not deferral
              or getattr(exc, "outcome", None) == "failed" else ())
    replacements["panel_read_failures"] = unread
    if deferral:
        replacements["source_bundle"] = _tui_hydrating_source_bundle(unread)
    return dataclasses.replace(_tui_empty_snapshot(now_utc), **replacements)


def _tui_is_hydrating_source_bundle(bundle) -> bool:
    """True iff ``bundle`` is the bootstrap shape `_tui_hydrating_source_bundle`
    builds: both PROVIDER states' ``data_version`` starts ``hydrating:``.

    The ``all`` state is a composition of them (`compose_all_sources`), with a
    hashed version of its own, so it is not part of the test.
    """
    if bundle is None:
        return False
    try:
        states = [bundle.sources[name] for name in ("claude", "codex")]
    except Exception:  # noqa: BLE001 — an unexpected shape is not bootstrap
        return False
    return all(
        str(getattr(state, "data_version", "")).startswith("hydrating:")
        for state in states
    )


def _tui_unbuilt_frame_reads(frame, unread) -> dict:
    """``dataclasses.replace`` fields stating that ``unread`` could not be read
    (none: they are loading) on a frame no build completed (#1179 §5.3): the
    bootstrap frame, or the one a crash or a corrupt store left without a
    bundle. Empty for any other frame, whose rows and failed reads are its own
    build's."""
    bundle = getattr(frame, "source_bundle", None)
    if not (_tui_is_hydrating_source_bundle(bundle) or (
            bundle is None and tuple(getattr(
                frame, "panel_read_failures", ())) == PANEL_READ_IDS)):
        return {}
    return {"panel_read_failures": unread,
            "source_bundle": _tui_hydrating_source_bundle(unread)}


class TuiKeyReader:
    """Context manager for raw-mode stdin reads.

    Non-TTY input degrades gracefully — read() always returns None.
    """

    _ESC_MAP = {
        "[A": "up",    "[B": "down",
        "[C": "right", "[D": "left",
        "[5~": "pgup", "[6~": "pgdn",
        "[H":  "home", "[F":  "end",
    }

    def __init__(self) -> None:
        self._fd = None
        self._saved = None

    def __enter__(self):
        try:
            import termios, tty
        except ImportError:
            return self  # non-posix: degrade to null reader
        if not sys.stdin.isatty():
            return self
        try:
            self._fd = sys.stdin.fileno()
            self._saved = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)
        except Exception:
            # Degrade gracefully on any setup error.
            self._fd = None
            self._saved = None
        return self

    def __exit__(self, *exc):
        if self._fd is not None and self._saved is not None:
            try:
                import termios
                termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved)
            except Exception:
                pass

    # SS3 arrows (ESC O X) — sent by terminals in DECCKM "application" mode.
    _SS3_MAP = {
        b"A": "up",    b"B": "down",
        b"C": "right", b"D": "left",
        b"H": "home",  b"F": "end",
    }

    def read(self, timeout: float) -> str | None:
        """Blocking read up to `timeout` seconds. Returns a key name or char.

        Reads via os.read on the raw fd rather than sys.stdin.read, because
        the TextIOWrapper on sys.stdin buffers ahead: sys.stdin.read(1) pulls
        an ESC sequence like b"\\x1b[B" into Python's buffer as a block, and
        the follow-up select() on the fd then sees nothing and times out —
        causing the reader to mis-return "esc" and the handler to quit.
        """
        import select
        if not sys.stdin.isatty() or self._fd is None:
            return None
        fd = self._fd
        try:
            r, _, _ = select.select([fd], [], [], max(0.0, timeout))
            if not r:
                return None
            b = os.read(fd, 1)
        except Exception:
            return None
        if not b:
            return None
        if b == b"\x1b":  # ESC; possibly start of CSI or SS3 sequence
            # 50ms grace to distinguish lone ESC from an arrow sequence.
            try:
                r2, _, _ = select.select([fd], [], [], 0.05)
                if not r2:
                    return "esc"
                rest = os.read(fd, 1)
            except Exception:
                return "esc"
            if rest == b"O":
                # SS3 (application keypad): ESC O X
                try:
                    r3, _, _ = select.select([fd], [], [], 0.05)
                    if not r3:
                        return "esc"
                    ch = os.read(fd, 1)
                except Exception:
                    return "esc"
                return self._SS3_MAP.get(ch, None)
            if rest != b"[":
                return "esc"
            seq = b"["
            # Read until terminator (letter, ~, or 4-char cap).
            for _ in range(4):
                try:
                    r3, _, _ = select.select([fd], [], [], 0.05)
                    if not r3:
                        break
                    ch = os.read(fd, 1)
                except Exception:
                    break
                if not ch:
                    break
                seq += ch
                if ch == b"~" or (b"A" <= ch <= b"Z") or (b"a" <= ch <= b"z"):
                    break
            return self._ESC_MAP.get(seq.decode("ascii", errors="replace"), None)
        if b == b"\t":
            return "tab"
        if b == b"\n" or b == b"\r":
            return "enter"
        if b == b"\x7f" or b == b"\x08":
            return "backspace"
        if b == b"\x03":
            return "ctrl-c"
        try:
            return b.decode("utf-8", errors="replace")
        except Exception:
            return None


def _tui_handle_key(
    key: str,
    runtime: RuntimeState,
    snapshot_ref: "_SnapshotRef",
) -> tuple[bool, bool]:
    """Mutate `runtime` in place. Returns (should_redraw, should_quit).

    `snapshot_ref` is the shared-state holder; key handler may request a
    force sync via snapshot_ref.request_sync().
    """
    import time
    # Dismiss toast on any key.
    if runtime.toast is not None:
        runtime.toast = None

    # v2: modal state — captures most keys (spec §2.3 Modal column).
    # Placed first so Esc dismisses the modal instead of falling
    # through to the dashboard's default Esc-quits. modal_kind and
    # input_mode are mutually exclusive (modal openers gate on
    # input_mode is None; input openers gate on modal_kind is None),
    # so this branch never collides with input-mode dispatch.
    if runtime.modal_kind is not None:
        if key == "esc":
            runtime.modal_kind = None
            runtime.modal_scroll = 0
            return True, False
        if key in ("q", "ctrl-c"):
            return False, True   # quit always works
        if key in ("up", "k"):
            runtime.modal_scroll = max(0, runtime.modal_scroll - 1)
            return True, False
        if key in ("down", "j"):
            runtime.modal_scroll = runtime.modal_scroll + 1
            return True, False
        if key == "pgup":
            runtime.modal_scroll = max(0, runtime.modal_scroll - 10)
            return True, False
        if key == "pgdn":
            runtime.modal_scroll = runtime.modal_scroll + 10
            return True, False
        # All other dashboard-layer keys (Tab, s, f, /, v, r, ?, Enter, 1-4)
        # are silently swallowed per spec §2.4.
        return True, False

    # In input mode, only ctrl-c quits; esc/q are handled by the input
    # mode dispatch (esc cancels, q is just a printable character to append).
    if runtime.input_mode is not None and key == "ctrl-c":
        return False, True
    if runtime.input_mode is None and key in ("q", "ctrl-c", "esc"):
        # Esc only quits when no help overlay is showing.
        if key == "esc" and runtime.show_help:
            runtime.show_help = False
            return True, False
        return False, True
    if runtime.input_mode is None and key == "?":
        runtime.show_help = not runtime.show_help
        return True, False
    if runtime.input_mode is None and key == "v":
        runtime.variant = ("expressive" if runtime.variant == "conventional"
                           else "conventional")
        return True, False
    if runtime.input_mode is None and key == "r":
        snapshot_ref.request_sync()
        runtime.toast = ("syncing…", time.monotonic() + 1.0)
        return True, False
    if runtime.input_mode is None and key == "tab":
        runtime.focus_index = (runtime.focus_index + 1) % 4
        return True, False
    # Scroll (targets sessions when focused; in variant B, always sessions).
    is_sessions_focus = (runtime.variant == "expressive"
                         or runtime.focus_index == 3)
    if runtime.input_mode is None and is_sessions_focus:
        # v2: n / N — navigate confirmed search matches (spec §3.3).
        if (key in ("n", "N")
                and runtime.search_term is not None
                and runtime.search_matches
                and runtime.modal_kind is None):
            if key == "n":
                runtime.search_index = (runtime.search_index + 1) % len(runtime.search_matches)
            else:
                runtime.search_index = (runtime.search_index - 1) % len(runtime.search_matches)
            runtime.session_scroll = runtime.search_matches[runtime.search_index]
            return True, False
        if key in ("up", "k"):
            runtime.session_scroll = max(0, runtime.session_scroll - 1)
            return True, False
        if key in ("down", "j"):
            runtime.session_scroll = runtime.session_scroll + 1
            return True, False
        if key == "pgup":
            runtime.session_scroll = max(0, runtime.session_scroll - 10)
            return True, False
        if key == "pgdn":
            runtime.session_scroll = runtime.session_scroll + 10
            return True, False
    # v2: sessions sort cycle (spec §3.1). Sessions-scoped regardless of focus.
    if key == "s" and runtime.input_mode is None and runtime.modal_kind is None:
        runtime.sort_key = _tui_next_sort_key(runtime.sort_key)
        # Spec §3.3: search clears when sort changes — match indices were
        # computed against the previous ordering and would jump to wrong rows.
        runtime.search_term = None
        runtime.search_matches = []
        runtime.search_index = 0
        return True, False

    # v2: filter — open input mode (spec §3.2). Sessions-scoped regardless of focus.
    if key == "f" and runtime.input_mode is None and runtime.modal_kind is None:
        runtime.input_mode = "filter"
        # Edit-existing semantics: pre-load the buffer with current filter.
        runtime.input_buffer = runtime.filter_term or ""
        runtime.show_help = False  # mirror Enter/1-4: state change closes help
        return True, False

    # v2: filter input mode key dispatch (spec §2.3 + §3.2).
    if runtime.input_mode == "filter":
        if key == "esc":
            runtime.input_mode = None
            runtime.input_buffer = ""
            return True, False
        if key == "enter":
            buf = runtime.input_buffer.strip()
            runtime.filter_term = buf if buf else None
            runtime.input_mode = None
            runtime.input_buffer = ""
            # Reset session_scroll to top so user lands on first match.
            runtime.session_scroll = 0
            # Spec §3.3: search clears when filter changes — narrowing
            # invalidates the match index list.
            runtime.search_term = None
            runtime.search_matches = []
            runtime.search_index = 0
            return True, False
        if key == "backspace":
            runtime.input_buffer = runtime.input_buffer[:-1]
            return True, False
        # Printable: append. Multi-layer defense per memory:
        # clip on append (max 200), only printable, ignore unrecognised.
        if isinstance(key, str) and len(key) == 1 and key.isprintable():
            if len(runtime.input_buffer) < 200:
                runtime.input_buffer += key
            return True, False
        # All other keys swallowed silently in input mode.
        return True, False

    # v2: search — open input mode (spec §3.3).
    if key == "/" and runtime.input_mode is None and runtime.modal_kind is None:
        runtime.input_mode = "search"
        runtime.input_buffer = ""  # always start fresh per spec §3.3
        # Stale search_index from a prior query would make the first
        # post-confirm n/N wrap past the first matches of the new query.
        runtime.search_index = 0
        runtime.show_help = False  # mirror Enter/1-4: state change closes help
        return True, False

    # v2: search input mode key dispatch.
    if runtime.input_mode == "search":
        if key == "esc":
            runtime.input_mode = None
            runtime.input_buffer = ""
            # Cancel restores selection: clear matches/highlights.
            runtime.search_term = None
            runtime.search_matches = []
            runtime.search_index = 0
            return True, False
        if key == "enter":
            buf = runtime.input_buffer
            runtime.search_term = buf if buf else None
            runtime.input_mode = None
            runtime.input_buffer = ""
            # Match list will be populated by the renderer (it knows the
            # current post-filter+sort list). For now, scroll stays where
            # the live jump put it.
            return True, False
        if key == "backspace":
            runtime.input_buffer = runtime.input_buffer[:-1]
            return True, False
        if isinstance(key, str) and len(key) == 1 and key.isprintable():
            if len(runtime.input_buffer) < 200:
                runtime.input_buffer += key
            return True, False
        return True, False

    # v2: Enter — open detail modal (spec §2.3 + §4.2).
    # Both variants: focus_index maps to modal kind.
    if key == "enter" and runtime.input_mode is None and runtime.modal_kind is None:
        target_kind = ("current_week", "forecast", "trend", "session")[runtime.focus_index]
        runtime.modal_kind = target_kind
        runtime.modal_scroll = 0
        runtime.modal_snap_pending = True  # trend/current_week: snap to bottom on first render
        runtime.show_help = False  # mutually exclusive (spec §4.2)
        return True, False

    # v2: 1-4 universal modal shortcuts (spec §1, Q6a).
    if (key in ("1", "2", "3", "4")
            and runtime.input_mode is None
            and runtime.modal_kind is None):
        target_kind = ("current_week", "forecast", "trend", "session")[int(key) - 1]
        runtime.modal_kind = target_kind
        runtime.modal_scroll = 0
        runtime.modal_snap_pending = True
        runtime.show_help = False
        return True, False

    return False, False


class _TuiSyncThread:
    """Daemon thread that periodically rebuilds the DataSnapshot.

    Honors --no-sync by never syncing (only reading the current DB state).
    Force-refresh via `snapshot_ref.request_sync()` — thread interrupts its
    sleep and rebuilds immediately.

    When ``now_utc`` is provided (propagated from cmd_tui when --as-of is
    set), every rebuild pins the snapshot clock to that value so live mode
    mirrors --render-once determinism. When None, rebuilds use wall clock.
    """

    def __init__(
        self,
        snapshot_ref: _SnapshotRef,
        interval: float,
        *,
        skip_sync: bool,
        now_utc: dt.datetime | None = None,
        display_tz_pref_override: "str | None" = None,
    ) -> None:
        import threading
        self._ref = snapshot_ref
        self._interval = interval
        self._skip_sync = skip_sync
        self._now_utc = now_utc
        self._display_tz_pref_override = display_tz_pref_override
        self._stop = threading.Event()
        #: Why the data folder may not be used any more (#1001 §4.4).
        self.data_dir_lost: "str | None" = None
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="tui-sync")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Signal the thread to exit and wait up to `interval + 0.5s`
        for it to finish. Because the thread is daemon=True, a failed
        join will not block process exit."""
        self._stop.set()
        self._end_wait()
        self._thread.join(timeout=self._interval + 0.5)

    def _end_wait(self) -> None:
        """End the thread's current wait after a stop. This thread polls its
        stop flag; the dashboard's subclass waits on an event (#1218)."""

    def _run(self) -> None:
        # #787 / #861 spec 5.1, 5.12: an owner thread establishes `process`
        # at its target (a new thread has no authority). Each rebuild is its
        # own operation: the refresh at `process`, the snapshot build
        # narrowed to `query`, the post-query heal outside it.
        with _cctally_core.establish_authority("process"):
            self._run_owned()

    def _run_owned(self) -> None:
        import time
        while not self._stop.is_set():
            try:
                with _cctally_core.operation_boundary("snapshot-build"):
                    self._rebuild_once()
            except _lib_data_dir.DataDirLost as exc:
                self.data_dir_lost = str(exc)    # The main loop ends the TUI.
                return
            except _cctally_core.QueryAuthorityViolation:
                # Spec 5.2: an owner thread logs a violation, skips that
                # publication (snapshot publication refuses on the latch) and
                # continues; the terminal keeps its last frame.
                _lib_log.get_logger("tui").error(
                    "tui sync rebuild refused by store authority",
                    exc_info=True)
            # #862 T9: the read-model projector runs inside the build,
            # after its ingest and before its reads
            # (`_tui_build_snapshot_once`), never after the build.
            # Wait up to interval, or until forced.
            for _ in range(int(max(1, self._interval * 10))):
                if self._stop.is_set():
                    return
                if self._ref.take_sync_request():
                    break
                time.sleep(0.1)

    def _rebuild_once(self) -> None:
        # #1001 §4.4: a cycle never starts on a folder that took the place of
        # the one this process was admitted to.
        _lib_data_dir.require_admitted()
        # #787 / #861 spec 5.11: a frame a completed build produced with
        # every store read succeeding (`_tui_frame_is_coherent`) is the last
        # coherent one, kept while the owner resolves a store.
        prev = self._ref.get()
        try:
            # Route through cctally so test monkeypatches on
            # ``_tui_build_snapshot`` propagate into the sync thread
            # (cf. _make_run_sync_now_locked above).
            with _tui_keeping_last_coherent(_tui_frame_is_coherent(prev)):
                snap = sys.modules["cctally"]._tui_build_snapshot(
                    now_utc=self._now_utc, skip_sync=self._skip_sync,
                    display_tz_pref_override=self._display_tz_pref_override,
                )
            self._ref.set(snap)
        except _TuiStoreRefusalPending as pending:
            self._ref.set(_tui_last_coherent_frame(
                prev, pending, now_utc=dt.datetime.now(dt.timezone.utc)))
        except (Exception, _cctally().StatsRebuildDeferred) as exc:
            # Don't crash the thread on unexpected errors — surface in UI.
            # #932 §4.5: a stats deferral is a `BaseException`, and one
            # raised by a later rebuild used to end this thread, leaving
            # the TUI on its last frame forever; it is carried like any
            # other error and the next interval retries.
            # Carry every additive view-model scalar through verbatim so
            # the prior frame's panel rows and their envelope totals stay
            # consistent. Bundle 1 / #56 / #57 / #59 each added envelope
            # scalars the React panels now trust over a client-side
            # ``rows.reduce``; without preserving them here, a sync crash
            # leaves populated rows next to a ``$0.00`` footer (the
            # dataclass defaults kick in for any field not explicitly
            # passed). The structural-equality invariant
            # ``total === sum(visible rows).cost_usd`` must survive a
            # crash recovery, not just the happy path.
            prev = self._ref.get()
            self._ref.set(DataSnapshot(
                current_week=prev.current_week,
                forecast=prev.forecast,
                trend=prev.trend,
                sessions=prev.sessions,
                last_sync_at=prev.last_sync_at,
                last_sync_error=(
                    f"stats-open: {exc}"
                    if isinstance(exc, _cctally().StatsRebuildDeferred)
                    else f"sync crashed: {exc}"),
                generated_at=dt.datetime.now(dt.timezone.utc),
                percent_milestones=prev.percent_milestones,
                # Carry the navigation index forward on a sync crash so the
                # hero modal's week chip stays usable (spec §3 idle-carry).
                week_index=prev.week_index,
                claude_account_weeks=getattr(prev, "claude_account_weeks", ()),
                weekly_history=prev.weekly_history,
                weekly_periods=prev.weekly_periods,
                monthly_periods=prev.monthly_periods,
                blocks_panel=prev.blocks_panel,
                blocks_panel_anchors=prev.blocks_panel_anchors,
                daily_panel=prev.daily_panel,
                daily_total_cost_usd=prev.daily_total_cost_usd,
                daily_total_tokens=prev.daily_total_tokens,
                monthly_total_cost_usd=prev.monthly_total_cost_usd,
                monthly_total_tokens=prev.monthly_total_tokens,
                weekly_total_cost_usd=prev.weekly_total_cost_usd,
                weekly_total_tokens=prev.weekly_total_tokens,
                blocks_total_cost_usd=prev.blocks_total_cost_usd,
                blocks_total_tokens=prev.blocks_total_tokens,
                trend_avg_dollars_per_pct=prev.trend_avg_dollars_per_pct,
                trend_history_median_dpp=prev.trend_history_median_dpp,
                forecast_view=prev.forecast_view,
                # #268 M4 (Codex F6): carry the precomputed doctor payload
                # + config/update-state forward so the envelope stays a
                # pure renderer (and the doctor chip stays populated)
                # across a transient sync crash, instead of dropping to the
                # dataclass defaults and re-forking `security` per client.
                doctor_payload=prev.doctor_payload,
                envelope_precompute=prev.envelope_precompute,
                source_bundle=prev.source_bundle,
                # #787 / #861 5.11: the carried panels are as coherent as
                # the frame they came from.
                store_leg_failed=getattr(prev, "store_leg_failed", False),
            ))


def _tui_panel_current_week(
    snap: DataSnapshot,
    runtime: RuntimeState,
    width: int,
    *,
    focused: bool,
) -> list[str]:
    """Return the list of pre-box body lines (color-tagged) for Variant A.

    Caller wraps in _tui_box_lines and color-tags + recolors the border.
    Width math is approximate here; the assembler strips tags before
    measuring.
    """
    cw = snap.current_week
    if cw is None:
        return [
            "",
            "  {dim}no current-week data yet{/}",
            _tui_record_advice(
                snap, "  {dim}run `record-usage` to start capturing{/}"),
            "",
        ]
    # The panel interior is width - 2. The design uses leftW-20 as bar width.
    bar_w = max(10, width - 20)
    used_cls = _tui_bar_color(cw.used_pct)
    bar_fill = _tui_bar_string(cw.used_pct, bar_w)

    five = cw.five_hour_pct or 0.0

    reset_delta = cw.week_end_at - snap.generated_at
    reset_days = max(0, reset_delta.days)
    reset_hrs = max(0, reset_delta.seconds // 3600)
    snap_age = int((snap.generated_at - cw.latest_snapshot_at).total_seconds())
    snap_age_m, snap_age_s = divmod(max(0, snap_age), 60)

    # Five-hour reset-in text (h, m precision)
    if cw.five_hour_resets_at:
        fr_delta = cw.five_hour_resets_at - snap.generated_at
        fr_hr = max(0, int(fr_delta.total_seconds()) // 3600)
        fr_mn = max(0, (int(fr_delta.total_seconds()) % 3600) // 60)
        fr_str = f"resets in {fr_hr}h {fr_mn:02d}m"
    else:
        fr_str = ""

    dpp_str = (
        f"${cw.dollars_per_percent:.2f}"
        if cw.dollars_per_percent is not None else "—"
    )
    # Spec §5.4 — credit badge next to the 5h percent. Source: same
    # ``cw.five_hour_block.credits`` channel that drives the dashboard
    # chip; only show when at least one credit is present for the
    # current block. Format: ``⚡ -Xpp`` (single) / ``⚡ -Xpp, -Ypp``
    # (stacked across distinct 10-min slots).
    fh_credit_badge = ""
    fhb = getattr(cw, "five_hour_block", None)
    if isinstance(fhb, dict):
        fh_credits = fhb.get("credits") or []
        if fh_credits:
            deltas = ", ".join(
                f"{float(c.get('delta_pp', 0.0)):+.0f}pp"
                for c in fh_credits
            )
            fh_credit_badge = f" {{bright}}⚡ {deltas}{{/}}"
    # The 5-hour row is " 5-hour " (8 cells) + bar + " NNN%" (5) + badge, and
    # it must fit the panel interior (width - 2). A bar of the Used row's width
    # leaves five cells, while the badge's wide ⚡ glyph alone costs two, so a
    # badge shortens the 5-hour bar instead of spilling into the next panel.
    # It also leaves one blank cell before the right border, as every other
    # row of the panel does.
    five_w = bar_w
    if fh_credit_badge:
        badge_cells = _tui_lines_to_text([fh_credit_badge]).cell_len
        five_w = max(10, min(bar_w, width - 2 - 13 - badge_cells - 1))
    five_bar = _tui_bar_string(five, five_w)
    lines = [
        "",
        f" Used   {{{used_cls}}}{bar_fill}{{/}} {{{used_cls}.b}}{cw.used_pct:>5.1f}%{{/}}",
        "",
        f" 5-hour {{bar.accent}}{five_bar}{{/}} {{bright}}{int(five):>3d}%{{/}}{fh_credit_badge}",
        f"        {{dim}}{fr_str}{{/}}" if fr_str else "",
        "",
        f" {{dim}}Spent{{/}}    {{bright}}${cw.spent_usd:.2f}{{/}}        "
        f"{{dim}}$/1%{{/}}  {{bright}}{dpp_str}{{/}}",
        f" {{dim}}Reset{{/}}    {{bright}}{format_display_dt(cw.week_end_at, runtime.display_tz, fmt='%b %d %H:%M', suffix=True)}{{/}}  "
        f"{{dim}}(in {reset_days}d {reset_hrs}h){{/}}",
        "",
        f" {{faint}}· last snapshot: {snap_age_m}m {snap_age_s:02d}s ago{{/}}",
    ]
    # Freshness chip (Task C6 / spec §3.4). Hidden when label is None or
    # 'fresh'; rendered dim for 'aging', warn (amber) for 'stale'. Mirrors
    # the dashboard CurrentWeekPanel chip in dashboard/web/src/panels/.
    # #1018 twin spec 5.4: the time names the confirming weekly reading the
    # label ages from, not the stored row (`last snapshot:` above keeps that).
    reading_at = getattr(cw, "latest_weekly_reading_at", None)
    if (cw.freshness_label and cw.freshness_label != "fresh"
            and isinstance(reading_at, dt.datetime)):
        captured_hms = format_display_dt(
            reading_at, runtime.display_tz,
            fmt="%H:%M:%S", suffix=False,
        )
        chip_style = "warn" if cw.freshness_label == "stale" else "dim"
        chip_age = cw.freshness_age if cw.freshness_age is not None else 0
        lines.append(
            f"  {{{chip_style}}}⏱ as of {captured_hms} · {chip_age}s ago{{/}}"
        )
    return lines


def _tui_panel_current_week_hero(
    snap: DataSnapshot,
    runtime: RuntimeState,
    width: int,
) -> list[str]:
    """Variant B hero meter for current week."""
    cw = snap.current_week
    if cw is None:
        return ["", "  {dim}no data yet{/}", ""]
    bar_w = max(10, width - 10)
    used_cls = _tui_bar_color(cw.used_pct)
    big_bar = _tui_bar_string(cw.used_pct, bar_w)
    five_bar = _tui_bar_string(cw.five_hour_pct or 0.0, bar_w)
    snap_age_min = int((snap.generated_at - cw.latest_snapshot_at).total_seconds()) // 60

    if cw.five_hour_resets_at:
        sec = int((cw.five_hour_resets_at - snap.generated_at).total_seconds())
        fr_hr = max(0, sec) // 3600
        fr_mn = (max(0, sec) % 3600) // 60
        reset_suffix = f"   {{dim}}resets {fr_hr}h {fr_mn:02d}m{{/}}"
    else:
        reset_suffix = ""

    # Spec §5.4 — credit badge in the hero variant. Same source as the
    # grid variant; append after the reset suffix so the badge follows
    # the "resets in" timer.
    fhb_hero = getattr(cw, "five_hour_block", None)
    if isinstance(fhb_hero, dict):
        fh_credits_hero = fhb_hero.get("credits") or []
        if fh_credits_hero:
            deltas_hero = ", ".join(
                f"{float(c.get('delta_pp', 0.0)):+.0f}pp"
                for c in fh_credits_hero
            )
            reset_suffix = f"{reset_suffix}  {{bright}}⚡ {deltas_hero}{{/}}"

    if snap.last_sync_error:
        health = "{warn}daemon error{/}"
    elif snap.last_sync_at is None:
        health = "{dim}sync paused{/}"
    else:
        health = "{dim}daemon healthy{/}"

    return [
        "",
        "  {dim}WEEK USAGE{/}",
        "",
        f"     {{{used_cls}.b}}{cw.used_pct:.1f}%{{/}}  {{dim}}of allowance used{{/}}",
        "",
        f"  {{{used_cls}}}{big_bar}{{/}}",
        f"  {{faint}}0%{' ' * (bar_w - 6)}100%{{/}}",
        "",
        f"  {{dim}}5-HOUR WINDOW{{/}}  {{bright}}{int(cw.five_hour_pct or 0)}%{{/}}{reset_suffix}",
        f"  {{bar.accent}}{five_bar}{{/}}",
        "",
        f"  {{dim}}snapshot {snap_age_min}m ago{{/}} · {health}",
        "",
    ]


_TUI_VERDICT_CLS = {
    "GOOD": "ok", "WARN": "warn", "OVER": "bad", "LOW CONF": "warn",
}
_TUI_VERDICT_SHORT = {
    "GOOD": "comfortable headroom",
    "WARN": "on track, no slack",
    "OVER": "throttle immediately",
    "LOW CONF": "not enough data",
}


def _tui_verdict_of(forecast) -> str:
    """Compute verdict name from a ForecastOutput. Matches design language."""
    if forecast is None or getattr(forecast.inputs, "confidence", "high") == "low":
        return "LOW CONF"
    high = forecast.final_percent_high
    if high is None:
        # A right-censored reading publishes no projection, and the meter is
        # at its cap by construction (#661 S2 spec section 3.2).
        return "OVER"
    if high >= 100:
        return "OVER"
    if high >= 90:
        return "WARN"
    return "GOOD"


#: How each withheld-projection cause reads in the TUI's short register.
#: The codes are members of the quota kernel's closed `EVIDENCE_CODES` union
#: and arrive on `ForecastOutput.projection_code`.
#: The SHORT register of spec section 8: every TUI slot that can carry a
#: withheld figure is width-fixed, so the sentence form would wrap outside the
#: panel border. The full sentences belong to the wide surfaces.
_TUI_PROJECTION_CAUSE: dict = {
    "right-censored": "meter at its cap — no upper bound",
    "no-local-history": "no usage observed this week",
}


def _tui_projection_cause(forecast) -> str:
    """The short token a withheld projection states, never a blank."""
    code = getattr(forecast, "projection_code", None)
    return _TUI_PROJECTION_CAUSE.get(code, "projection unavailable")


def _tui_projection_pair(forecast) -> "tuple[int | None, int | None]":
    """`(week_avg_pct, recent_24h_pct)` as whole percents, or `(None, None)`.

    The week-average value is the kernel's SELECTED projection rather than a
    re-derivation of it (#661 S2 spec section 3.3), so a calibrated basis
    reaches the screen as the model's number and a withheld one reaches it as
    nothing at all. The recent-24h value is the second method and stays
    derived from the corrected base; it collapses onto the first when there
    is no 24-hour-prior sample.
    """
    week_avg, recent = _forecast_projection_pcts(forecast)
    if week_avg is None:
        return None, None
    return int(round(week_avg)), int(round(recent if recent is not None
                                           else week_avg))


def _tui_panel_forecast(
    snap: DataSnapshot,
    runtime: RuntimeState,
    width: int,
) -> list[str]:
    """Variant A forecast panel body."""
    fc = snap.forecast
    if fc is None:
        return [
            "",
            "  {badge.warn} [ LOW CONF ] {/} {dim}no current-week data{/}",
            "",
            _tui_record_advice(snap, "  {dim}run record-usage first{/}"),
            "",
        ]
    verdict = _tui_verdict_of(fc)
    vcls = _TUI_VERDICT_CLS[verdict]
    vmsg = _TUI_VERDICT_SHORT[verdict]

    bar_w = max(6, width - 36)

    def bar_tagged(val: float) -> str:
        b = _tui_bar_string(min(val, 100), bar_w)
        cls = _tui_bar_color(val)
        return f"{{{cls}}}{b}{{/}}"

    # The kernel's SELECTED week-average projection, and the recent-24h
    # method beside it (#661 S2 spec section 3.3). Not final_low/final_high,
    # which are min/max aggregates and swap labels when the recent-24h rate
    # is lower than the week average.
    wa, rc = _tui_projection_pair(fc)
    # Budget table row values
    b100 = next((r for r in fc.budgets if r.target_percent == 100), None)
    b90 = next((r for r in fc.budgets if r.target_percent == 90), None)
    b100_str = f"${b100.dollars_per_day:.2f}/day" if b100 and b100.dollars_per_day is not None else "—"
    b90_str  = f"${b90.dollars_per_day:.2f}/day"  if b90  and b90.dollars_per_day  is not None else "—"
    conf = "low" if verdict == "LOW CONF" else "high"

    if wa is None:
        # #661 S2 spec section 3.2: no projection is fabricated from a meter
        # that supplies no point estimate. The two bars are replaced by the
        # typed cause, not by a zero.
        projection_lines = [
            f" {{dim}}Projection{{/}}                {{warn}}withheld{{/}}",
            f" {{faint}}{_tui_projection_cause(fc)}{{/}}",
        ]
    else:
        projection_lines = [
            f" {{dim}}Projection by week-avg{{/}}    {bar_tagged(wa)} {{bright}}{wa:>3d}%{{/}}",
            f" {{dim}}Projection by recent 24h{{/}}  {bar_tagged(rc)} {{bright}}{rc:>3d}%{{/}}",
        ]

    return [
        "",
        f"  {{badge.{vcls}}} [ {verdict} ] {{/}} {{dim}}{vmsg}{{/}}",
        "",
    ] + projection_lines + [
        "",
        f" {{dim}}Budget to stay ≤100%{{/}}   {{bright}}{b100_str}{{/}}",
        f" {{dim}}Budget to stay  ≤90%{{/}}   {{bright}}{b90_str}{{/}}",
        "",
        f" {{faint}}confidence: {conf} · based on 7-day rate{{/}}",
    ]


def _tui_panel_trend(
    snap: DataSnapshot,
    runtime: RuntimeState,
    width: int,
    *,
    compact: bool = False,
) -> list[str]:
    """Variant A trend panel: 8-row table + inline sparkline row.

    When ``compact=True``, the leading blank, the pre-sparkline blank, and
    the trailing blank are skipped (3 rows recovered) so callers with tight
    vertical budgets can use the panel without the default padding.
    """
    rows = snap.trend
    if not rows:
        return ["", "  {dim}no trend data yet{/}", ""]
    lines: list[str] = []
    if not compact:
        lines.append("")
    lines.append(" {dim.b}Week      Used%    $/1%    Δ{/}")
    lines.append(" {faint}────────── ───── ──────── ──────{/}")
    for r in rows:
        marker = "{accent}▶{/}" if r.is_current else " "
        if r.used_pct is None:
            used_cls = "dim"
            used_fmt = "   — "  # 6 cols, matches "{:>5.1f}%" width
        else:
            used_cls = _tui_bar_color(r.used_pct)
            used_fmt = f"{r.used_pct:>5.1f}%"
        rate_str = (
            f"${r.dollars_per_percent:.2f}"
            if r.dollars_per_percent is not None else "   —"
        )
        if r.delta_dpp is None:
            delta_str = "  —  "
            delta_cls = "dim"
        else:
            sign = "+" if r.delta_dpp >= 0 else ""
            delta_str = f"{sign}{r.delta_dpp:.2f}"
            delta_cls = ("dim" if abs(r.delta_dpp) < 0.02
                         else ("warn" if r.delta_dpp > 0 else "ok"))
        lines.append(
            f" {marker} {{bright}}{r.week_label:<9}{{/}}  "
            f"{{{used_cls}}}{used_fmt}{{/}}   "
            f"{{bright}}{rate_str:<6}{{/}}  {{{delta_cls}}}{delta_str:<5}{{/}}"
        )
    # Sparkline row
    if not compact:
        lines.append("")
    heights = [r.spark_height for r in rows]
    spark = _tui_sparkline_inline(heights)
    lines.append(f"   {{dim}}spark $/1%{{/}}   {{accent.b}}{spark}{{/}}")
    if not compact:
        lines.append("")
    return lines


def _tui_session_model_cls(model: str) -> str:
    """Map primary model name to a color class for the Model column."""
    m = (model or "").lower()
    if m.startswith("opus"):
        return "magenta"
    if m.startswith("haiku"):
        return "blue"
    return "bright"


def _tui_format_started(
    ts: dt.datetime,
    now: dt.datetime,
    tz: "ZoneInfo | None",
) -> str:
    """Today -> 'HH:MM:SS', else 'Mon DD HH:MM'.

    F4 fix: takes a resolved ``ZoneInfo | None`` (as carried on
    ``RuntimeState.display_tz``) instead of the legacy "utc" / "local"
    string token. Previously, an explicit IANA zone like
    ``America/New_York`` reached this helper as a string, took the else
    branch, and rendered the raw UTC clock — so session rows displayed
    UTC even when reset/session-detail fields used the resolved zone.
    """
    # internal fallback: host-local intentional — picks the calendar bucket;
    # the actual rendered string flows through `format_display_dt`.
    disp = ts.astimezone(tz) if tz is not None else ts.astimezone()
    today = now.astimezone(disp.tzinfo).date()
    if disp.date() == today:
        return format_display_dt(ts, tz, fmt="%H:%M:%S", suffix=False)
    return format_display_dt(ts, tz, fmt="%b %d %H:%M", suffix=False)


def _tui_format_dur(minutes: float) -> str:
    """Human-friendly duration: '42m' or '3h 07m'."""
    if minutes < 60:
        return f"{int(minutes)}m"
    h = int(minutes // 60)
    m = int(minutes % 60)
    return f"{h}h {m:02d}m"


# v2 sort: cycle order + direction (spec §3.1).
_TUI_SORT_KEYS = ("last-activity", "cost", "duration", "model", "project")
_TUI_SORT_ASC = frozenset({"model", "project"})  # ascending; rest descending


def _tui_sort_sessions(sessions: list[TuiSessionRow], key: str) -> list[TuiSessionRow]:
    """Return a new list sorted per spec §3.1.

    Default key 'last-activity' is pass-through — preserves the order
    `_aggregate_claude_sessions` already produces (last_activity desc).
    Other keys: hard-coded direction by type (numeric/recency desc;
    text asc) with a stable secondary on last-activity desc.
    """
    if not sessions:
        return []
    if key == "last-activity":
        return list(sessions)  # already sorted by aggregator — pass-through
    if key == "cost":
        primary = lambda s: -s.cost_usd
    elif key == "duration":
        primary = lambda s: -s.duration_minutes
    elif key == "model":
        primary = lambda s: s.model_primary.lower()
    elif key == "project":
        primary = lambda s: s.project_label.lower()
    else:
        return list(sessions)
    return sorted(sessions, key=lambda s: (primary(s), -s.started_at.timestamp()))


def _tui_next_sort_key(current: str) -> str:
    """Cycle to the next key. Wraps."""
    try:
        idx = _TUI_SORT_KEYS.index(current)
    except ValueError:
        return _TUI_SORT_KEYS[0]
    return _TUI_SORT_KEYS[(idx + 1) % len(_TUI_SORT_KEYS)]


def _tui_apply_session_filter(sessions, active_filter):
    """Narrow sessions by a filter substring (project_label|model_primary).
    Returns `sessions` unchanged when `active_filter` is None/empty. Mirrors
    the filter logic in `_tui_panel_sessions` so live match counts in the
    input prompt reflect the post-filter navigable list."""
    if not active_filter:
        return sessions
    af_lower = active_filter.lower()
    return [
        s for s in sessions
        if af_lower in s.project_label.lower()
        or af_lower in s.model_primary.lower()
    ]


def _tui_sessions_title(runtime: RuntimeState, *, narrow: bool) -> str:
    """Build the Sessions panel title with sort indicator and filter chip.

    Spec §3.1 (sort indicator) + §3.2 (filter chip). Narrow bucket
    abbreviates the sort key and chip per spec §5.1.

    Returns a tagged string (uses {name}…{/} markup); the caller passes
    it straight to `_tui_tagged_box_lines(title=…)` which materializes
    the tags via `_tui_colortag` downstream.
    """
    arrow = "↑" if runtime.sort_key in _TUI_SORT_ASC else "↓"
    if narrow:
        sort_part = f"{{dim}} · {runtime.sort_key}{arrow}{{/}}"
    else:
        sort_part = f"{{dim}} · sort: {runtime.sort_key} {arrow}{{/}}"
    chip_part = ""
    if runtime.filter_term is not None:
        if narrow:
            shown = _tui_escape_tags(runtime.filter_term[:8])
            chip_part = f" {{chip}} ▼{shown} {{/}}"
        else:
            shown = _tui_escape_tags(runtime.filter_term)
            chip_part = f" {{chip}} filter: {shown} {{/}}"
    return f"{{focused.b}}Recent Sessions{{/}}{sort_part}{chip_part}"


def _tui_panel_sessions(
    snap: DataSnapshot,
    runtime: RuntimeState,
    width: int,
    *,
    rows_visible: int,
    show_project_col: bool,
) -> list[str]:
    """Variant A + B sessions panel body.

    Caller drives layout:
    - Variant A (right half of the 2x2) passes rightW as `width` and
      `show_project_col=False` or True depending on space.
    - Variant B (full-width) passes the terminal width as `width` and
      typically `show_project_col=True`.
    """
    sessions = _tui_sort_sessions(snap.sessions, runtime.sort_key)

    # v2: apply filter (spec §3.2). Use input_buffer as the live preview when
    # in filter input mode (incremental narrowing); otherwise use the
    # committed filter_term.
    active_filter: str | None
    if runtime.input_mode == "filter":
        active_filter = runtime.input_buffer or None
    else:
        active_filter = runtime.filter_term
    if active_filter:
        af_lower = active_filter.lower()
        sessions = [
            s for s in sessions
            if af_lower in s.project_label.lower()
            or af_lower in s.model_primary.lower()
        ]

    # Spec §3.2 empty-narrow result.
    if active_filter and not sessions:
        empty_lines: list[str] = [
            "",
            "",
            f"  {{dim}}no sessions match \"{_tui_escape_tags(active_filter)}\"  · f to edit{{/}}",
            "",
        ]
        # Pad to expected rows_visible (header+ruler+rows+trailing chrome).
        while len(empty_lines) < rows_visible + 5:
            empty_lines.append("")
        empty_lines.append("")
        empty_lines.append(
            f" {{dim}}↑↓ scroll · 0 of {len(snap.sessions)} match · 0 below{{/}}"
        )
        return empty_lines

    # v2: compute search matches (spec §3.3). Active term is input_buffer
    # while typing, search_term once confirmed, None otherwise.
    if runtime.input_mode == "search":
        active_search = runtime.input_buffer or None
        auto_jump = True  # live-type: reset scroll to first match each tick
    else:
        active_search = runtime.search_term
        auto_jump = False  # confirmed: preserve scroll (lets n/N work)
    match_indices: list[int] = []
    if active_search:
        as_lower = active_search.lower()
        for i, s in enumerate(sessions):
            haystack = (
                s.project_label.lower() + "|"
                + s.model_primary.lower() + "|"
                + _tui_format_started(s.started_at, snap.generated_at, runtime.display_tz).lower()
            )
            if as_lower in haystack:
                match_indices.append(i)
        # Live jump only while typing — n/N drives scroll after confirm.
        if match_indices and auto_jump:
            runtime.session_scroll = match_indices[0]
        # Persist for n/N when in confirmed state.
        runtime.search_matches = match_indices
        if runtime.search_index >= len(match_indices):
            runtime.search_index = 0

    def _hl(text: str, term: str | None) -> str:
        if not term:
            return text
        # Search and slice on UNESCAPED text (so positions are correct), but
        # emit ESCAPED segments so any user-source `{` `}` chars survive
        # the colortag pipeline literally.
        idx = text.lower().find(term.lower())
        if idx < 0:
            return text
        before = _tui_escape_tags(text[:idx])
        match  = _tui_escape_tags(text[idx:idx + len(term)])
        after  = _tui_escape_tags(text[idx + len(term):])
        return before + "{match}" + match + "{/}" + after

    interior = width - 2

    # Column widths derived from the design's 120-col and 100-col tables.
    # Cost column is 8 at the wide bucket so $1000+ session values don't
    # overflow (e.g., "$1234.56" is 8 chars). Medium/narrow buckets keep 7/6
    # — the layouts are already tight and four-digit costs are uncommon.
    if interior >= 70:
        c_start, c_dur, c_model, c_cost = 14, 6, 11, 8
    elif interior >= 55:
        c_start, c_dur, c_model, c_cost = 12, 6, 10, 7
    else:
        c_start, c_dur, c_model, c_cost = 8, 5, 10, 6
        show_project_col = False

    fixed = 8 + c_start + c_dur + c_model + c_cost
    last_avail = interior - fixed
    if show_project_col and last_avail >= 10:
        c_last = last_avail
        last_title = "Project"
        use_project = True
    else:
        c_last = min(5, max(0, last_avail))
        last_title = "Cache"
        use_project = False

    def _truncpad(s: str, n: int) -> str:
        if n <= 0:
            return ""
        if len(s) > n:
            return s[: n - 1] + "…"
        return s + " " * (n - len(s))

    lines: list[str] = [""]
    # Header row
    lines.append(
        f"   {{dim.b}}"
        f"{_truncpad('Started', c_start)} "
        f"{_truncpad('Dur', c_dur)} "
        f"{_truncpad('Model', c_model)} "
        f"{('Cost').rjust(c_cost)} "
        f"{_truncpad(last_title, c_last)}"
        f"{{/}}"
    )
    # Ruler
    lines.append(
        f"   {{faint}}"
        f"{'─' * c_start} {'─' * c_dur} {'─' * c_model} "
        f"{'─' * c_cost} {'─' * c_last}"
        f"{{/}}"
    )

    # Clamp scroll. Cap at len-1 (not len - rows_visible) so any session —
    # including search matches landing in the last rows_visible-1 positions —
    # can become the topmost-visible row. Spec §3.3 (Live jump) requires the
    # matched row to reach topmost; with the tighter clamp, selection (=
    # topmost per the "is_selected = i == 0" convention) would diverge from
    # the highlighted match and Enter would open the wrong session detail.
    # The existing padding loop below fills blank rows when the slice is short.
    max_scroll = max(0, len(sessions) - 1)
    scroll = min(runtime.session_scroll, max_scroll)
    runtime.session_scroll = scroll  # write clamped back

    visible = sessions[scroll: scroll + rows_visible]
    for i, s in enumerate(visible):
        is_selected = (i == 0)  # topmost = selected (design convention)
        start_s = _truncpad(_tui_format_started(s.started_at, snap.generated_at, runtime.display_tz), c_start)
        dur_s   = _truncpad(_tui_format_dur(s.duration_minutes), c_dur)
        model_s = _truncpad(s.model_primary, c_model)
        cost_s  = f"${s.cost_usd:.2f}".rjust(c_cost)
        if use_project:
            last_s = _truncpad(s.project_label, c_last)
        else:
            last_s = (f"{int(s.cache_hit_pct)}%" if s.cache_hit_pct is not None else "—").rjust(c_last)
        model_cls = _tui_session_model_cls(s.model_primary)
        cache_cls = "ok" if (s.cache_hit_pct or 0) >= 70 else ("warn" if (s.cache_hit_pct or 0) >= 50 else "dim")

        # v2: search highlight (spec §3.3). Wraps matched substring in
        # {match} tags; nests safely inside the row's outer style.
        model_h = _hl(model_s, active_search)
        last_h = _hl(last_s, active_search) if use_project else last_s
        start_h = _hl(start_s, active_search)

        if is_selected:
            body = (
                f"▸ {start_h} {dur_s} {model_h} {cost_s} {last_h}"
            )
            lines.append(f" {{focused.b}}{body}{{/}}")
        elif use_project:
            lines.append(
                f"   {{bright}}{start_h}{{/}} {{dim}}{dur_s}{{/}} "
                f"{{{model_cls}}}{model_h}{{/}} {{bright}}{cost_s}{{/}} "
                f"{{dim}}{last_h}{{/}}"
            )
        else:
            lines.append(
                f"   {{bright}}{start_h}{{/}} {{dim}}{dur_s}{{/}} "
                f"{{{model_cls}}}{model_h}{{/}} {{bright}}{cost_s}{{/}} "
                f"{{{cache_cls}}}{last_s}{{/}}"
            )
    # Pad to rows_visible
    while len(lines) - 3 < rows_visible:
        lines.append("")

    below = max(0, len(sessions) - scroll - rows_visible)
    lines.append("")
    lines.append(f" {{dim}}↑↓ scroll · {below} below{{/}}")
    return lines


def _tui_header_strip_a(
    snap: DataSnapshot, runtime: RuntimeState, width: int,
) -> list[str]:
    """Variant A header strip: top rule + summary line + bottom rule.

    Appends a one-line error banner below the bottom rule when
    snap.last_sync_error is set.
    """
    import time
    cw = snap.current_week
    fc = snap.forecast
    verdict = _tui_verdict_of(fc) if fc else "LOW CONF"
    vcls = _TUI_VERDICT_CLS[verdict]
    sync_age = 0
    if snap.last_sync_at is not None:
        sync_age = int(time.monotonic() - snap.last_sync_at)
    sync_txt = f"synced {sync_age}s ago" if snap.last_sync_at is not None else "synced —"
    err = snap.last_sync_error
    # Preview channel (CCTALLY_CHANNEL=preview): a marker-gated PREVIEW segment
    # so a preview-channel TUI (running against a real-data snapshot) is
    # unmistakable next to the live prod one. Reuses the existing `{warn}` style
    # token, so no `_TUI_VALID_STYLE_NAMES` change is needed. Empty when the
    # marker is unset → the TUI goldens stay byte-identical.
    preview_prefix = ""
    if _cctally_core.is_preview_channel():
        preview_prefix = "{warn}PREVIEW{/} {faint}│{/} "
    if cw is None:
        advice = _tui_record_advice(snap, " — run record-usage first")
        hdr = preview_prefix + (
            f"{{bright.b}}Week — {{/}} {{faint}}│{{/}} "
            f"{{dim}}no data yet{advice}{{/}}"
        )
    else:
        used_cls = _tui_bar_color(cw.used_pct)
        dpp_str = (
            f"${cw.dollars_per_percent:.2f}"
            if cw.dollars_per_percent is not None else "—"
        )
        fcst_pct = "—"
        if fc:
            # Use the measure that drives the verdict (_tui_verdict_of keys
            # on final_percent_high). Using low here would display e.g.
            # "Fcst 74% WARN" where the WARN comes from a >=90% high
            # projection, understating risk in the most glanceable line.
            fcst_pct = ("\u2014" if fc.final_percent_high is None
                        else f"{int(round(fc.final_percent_high))}%")
        hdr = preview_prefix + (
            f"{{bright.b}}Week {format_display_dt(cw.week_start_at, runtime.display_tz, fmt='%b %d', suffix=False)}–{format_display_dt(cw.week_end_at, runtime.display_tz, fmt='%b %d', suffix=False)}{{/}} "
            f"{{faint}}│{{/}} Used {{{used_cls}.b}}{cw.used_pct:.1f}%{{/}} "
            f"{{dim}}(5h {int(cw.five_hour_pct or 0)}%){{/}} {{faint}}│{{/}} "
            f"$/1% {{bright}}{dpp_str}{{/}} {{faint}}│{{/}} "
            f"Fcst {{{vcls}.b}}{fcst_pct}{{/}} {{{vcls}.b}}{verdict}{{/}} {{faint}}│{{/}} "
            f"{{dim.pulse}}● {sync_txt}{{/}}"
        )
    # Top/bottom rules framing the header.
    return [
        "{faint}" + ("═" * width) + "{/}",
        " " + hdr,
        "{faint}" + ("═" * width) + "{/}",
        *(["{warn}⚠ sync failed: " + _tui_escape_tags(err) + "{/}"]
          if err else []),
    ]


def _tui_footer_keys(width: int) -> list[str]:
    """Variant A footer: top rule + keys legend."""
    return [
        "{faint}" + ("═" * width) + "{/}",
        (" {bright}Tab{/} {dim}focus{/}  "
         "{bright}↑↓{/} {dim}scroll{/}  "
         "{bright}r{/} {dim}refresh{/}  "
         "{bright}s{/} {dim}sort{/}  "
         "{bright}f{/} {dim}filter{/}  "
         "{bright}/{/} {dim}search{/}  "
         "{bright}Enter{/} {dim}open{/}  "
         "{bright}v{/} {dim}variant{/}  "
         "{bright}?{/} {dim}help{/}  "
         "{bright}q{/} {dim}quit{/}"),
    ]


def _tui_render_input_prompt(
    runtime: RuntimeState, width: int, *, match_count: int | None = None,
) -> list[str]:
    """Render the bottom-row input prompt. Replaces the keys-legend row
    while runtime.input_mode is set. Spec §3.2 (filter), §3.3 (search).
    """
    buf = runtime.input_buffer
    # Truncate displayed buffer if it would overflow.
    max_buf = max(10, width - 60)
    shown = buf if len(buf) <= max_buf else buf[-max_buf:]
    # Escape user input so a stray `{` or `}` doesn't get parsed as a
    # style tag by _tui_colortag (would crash the live render loop).
    shown = _tui_escape_tags(shown)
    if runtime.input_mode == "filter":
        prefix = "filter (project|model)"
        contract = "enter apply · esc cancel"
    else:  # 'search'
        prefix = "search"
        contract = "enter confirm · esc cancel · n/N next/prev"
    match_suffix = ""
    if match_count is not None:
        cls = "bad" if match_count == 0 else "dim"
        match_suffix = f" {{{cls}}}· {match_count} matches{{/}}"
    body = (f" {{prompt}}{prefix}:{{/}} {{bright}}{shown}{{/}}{{caret}} {{/}}"
            f"{match_suffix}     {{faint}}{contract}{{/}}")
    return [
        "{faint}" + ("═" * width) + "{/}",
        body,
    ]


# Tag matcher used to strip color tags for plain-text width math. Matches
# both opening tags ({name} or {name.mod}) and closing tags ({/}).
_TUI_TAG_RE = re.compile(r"\{(?:/|[a-zA-Z.]+)\}")


def _tui_strip_tags(s: str) -> str:
    """Return ``s`` with all color-tag markup removed (for width math)."""
    return _TUI_TAG_RE.sub("", s)


def _tui_tagged_box_lines(
    *,
    width: int,
    body_tagged: list[str],
    title: str | None,
    pin: str | None,
    border_style: str = "faint",
) -> list[str]:
    """Return a list of tagged strings forming a double-line box.

    Body lines may contain color tags. Width math strips tags before padding
    so that color markup does not inflate the visible length. ``border_style``
    is a theme style name applied to all border glyphs.

    When a body line's plain length exceeds the interior width it is truncated
    with ``{/}`` appended as a safety net — callers should size their content
    to avoid this branch.

    Lengths are terminal CELLS, not characters: a wide glyph such as the
    5-hour credit badge's ``⚡`` is one character but two cells, and padding
    by characters pushed that row's right border one cell out of the box
    (#825/#832, UI-QA of fix round K16c).
    """
    from rich.cells import cell_len, set_cell_size
    H, V = _TUI_BOX["h"], _TUI_BOX["v"]
    TL, TR, BL, BR = _TUI_BOX["tl"], _TUI_BOX["tr"], _TUI_BOX["bl"], _TUI_BOX["br"]
    interior = width - 2

    def _wrap_border(s: str) -> str:
        return f"{{{border_style}}}{s}{{/}}"

    def _top() -> str:
        if title is None and pin is None:
            return _wrap_border(TL + H * interior + TR)
        t_seg = f" {title} " if title else ""
        p_seg = f" {pin} " if pin else ""
        if title and pin:
            fill = width - 4 - cell_len(_tui_strip_tags(t_seg)) - cell_len(_tui_strip_tags(p_seg))
            if fill >= 1:
                return (_wrap_border(TL + H) + t_seg
                        + _wrap_border(H * fill) + p_seg + _wrap_border(H + TR))
        if title:
            fill = width - 3 - cell_len(_tui_strip_tags(t_seg))
            if fill >= 1:
                return _wrap_border(TL + H) + t_seg + _wrap_border(H * fill + TR)
        return _wrap_border(TL + H * interior + TR)

    lines: list[str] = [_top()]
    for line in body_tagged:
        plain = _tui_strip_tags(line)
        if cell_len(plain) > interior:
            # On overflow, drop color markup entirely — partial-tag truncation
            # would produce malformed tokens that crash _tui_colortag. Plain-
            # text is always safe, and callers are expected to size content
            # to fit (this branch is a safety net only).
            line = set_cell_size(plain, max(0, interior - 1)) + "…"
            plain = line
        pad = interior - cell_len(plain)
        lines.append(_wrap_border(V) + line + " " * pad + _wrap_border(V))
    lines.append(_wrap_border(BL + H * interior + BR))
    return lines


def _tui_lines_to_text(lines: list[str]):
    """Join a list of tagged strings into a single rich.text.Text blob.

    Each line is passed through ``_tui_colortag`` to materialize the style
    tags; adjacent lines are separated by a literal ``"\\n"``.
    """
    from rich.text import Text
    out = Text()
    for i, l in enumerate(lines):
        if i:
            out.append("\n")
        out.append(_tui_colortag(l))
    return out


def _tui_render_variant_a(
    snap: DataSnapshot, runtime: RuntimeState,
    width: int, height: int, bucket: str,
    *, overlay_panel: Panel | None = None,
) -> Layout:
    """Return a ``rich.layout.Layout`` for the whole Variant A frame.

    Assembles the 2x2 grid (Current Week | Forecast / Trend | Sessions)
    with header and footer strips.

    The returned Layout has real sub-regions:
      root (split_column):
        - header     (size = len(header_lines))
        - warn?      (size = 1, only when bucket == "narrow")
        - top_row    (split_row current_week + forecast)
        - sep        (size = 1)
        - bottom_row (split_row trend + sessions)
        - footer     (size = len(footer_lines))

    When ``overlay_panel`` is provided, the body regions (top_row/sep/bottom_row)
    are replaced with a single centered Align(overlay_panel) so the help
    overlay or v2 detail modal appears in the dashboard's body area.
    Header and footer remain visible. This is the body-region-swap overlay
    composition (Fallback A).
    """
    from rich.layout import Layout
    from rich.align import Align

    left_w = width // 2
    right_w = width - left_w

    header = _tui_header_strip_a(snap, runtime, width)
    if runtime.input_mode is not None:
        match_count = None
        if runtime.input_mode == "filter":
            match_count = sum(
                1 for s in snap.sessions
                if (runtime.input_buffer.lower() in s.project_label.lower()
                    or runtime.input_buffer.lower() in s.model_primary.lower())
            ) if runtime.input_buffer else None
        elif runtime.input_mode == "search":
            if runtime.input_buffer:
                needle = runtime.input_buffer.lower()
                # Count against the post-filter list: confirmed search matches
                # are computed against the already-filtered sessions in
                # _tui_panel_sessions, so the live count must use the same set
                # or the prompt overstates what n/N can reach.
                pool = _tui_apply_session_filter(snap.sessions, runtime.filter_term)
                count = 0
                for s in pool:
                    hay = (
                        s.project_label.lower() + "|"
                        + s.model_primary.lower() + "|"
                        + _tui_format_started(s.started_at, snap.generated_at, runtime.display_tz).lower()
                    )
                    if needle in hay:
                        count += 1
                match_count = count
            else:
                match_count = None
        footer = _tui_render_input_prompt(runtime, width, match_count=match_count)
    else:
        footer = _tui_footer_keys(width)

    warn_line = (
        "{warn}⚠ narrow terminal — some columns hidden{/}"
        if bucket == "narrow" else None
    )

    # Compute the body region (between header and footer).
    # When a narrow-warning line is present it occupies one extra row that
    # would otherwise belong to the body, matching the legacy behavior of
    # inserting the warn line at frame-row index 3.
    warn_rows = 1 if warn_line is not None else 0
    body_height = max(
        10,
        height - len(header) - warn_rows - len(footer) - 1,
    )
    top_h = body_height // 2
    bot_h = body_height - top_h

    # TOP: current week (left) | forecast (right)
    cw_body = _tui_panel_current_week(
        snap, runtime, left_w, focused=runtime.focus_index == 0
    )
    fc_body = _tui_panel_forecast(snap, runtime, right_w)
    cw_box = _tui_tagged_box_lines(
        width=left_w, body_tagged=cw_body,
        title="{accent.b}Current Week{/}", pin="{dim}[1]{/}",
        border_style=("focused" if runtime.focus_index == 0 else "faint"),
    )
    fc_box = _tui_tagged_box_lines(
        width=right_w, body_tagged=fc_body,
        title="{accent.b}Forecast{/}", pin="{dim}[2]{/}",
        border_style=("focused" if runtime.focus_index == 1 else "faint"),
    )
    # Pad shorter box with blank interior rows up to the taller one.
    maxlen = max(len(cw_box), len(fc_box))

    def _pad_box(lines: list[str], w: int, style: str) -> list[str]:
        while len(lines) < maxlen:
            lines.insert(-1, f"{{{style}}}║{{/}}{' ' * (w - 2)}{{{style}}}║{{/}}")
        return lines

    cw_box = _pad_box(cw_box, left_w, "focused" if runtime.focus_index == 0 else "faint")
    fc_box = _pad_box(fc_box, right_w, "focused" if runtime.focus_index == 1 else "faint")

    # BOTTOM: trend (left) | sessions (right). Use compact trend when the
    # cell height is tight (saves 3 rows of padding).
    trend_compact = (bot_h - 2) < 14
    trend_body = _tui_panel_trend(snap, runtime, left_w, compact=trend_compact)
    # Sessions chrome: 1 leading blank + 1 header + 1 ruler + 1 trailing blank
    # + 1 scroll footer = 5 rows around the data rows. Interior = bot_h - 2.
    rows_visible = max(3, bot_h - 2 - 5)
    show_proj = bucket == "wide"
    sess_body = _tui_panel_sessions(
        snap, runtime, right_w,
        rows_visible=rows_visible,
        show_project_col=show_proj,
    )
    trend_box = _tui_tagged_box_lines(
        width=left_w, body_tagged=trend_body,
        title="{accent.b}$/1% Trend{/} {dim}· 8 weeks{/}", pin="{dim}[3]{/}",
        border_style=("focused" if runtime.focus_index == 2 else "faint"),
    )
    sess_box = _tui_tagged_box_lines(
        width=right_w, body_tagged=sess_body,
        # Variant A puts Sessions in a half-pane; compact bucket needs narrow form
        # to keep the `focus` pin visible alongside the sort indicator. When a
        # filter chip is active, use narrow form even at the wide bucket because
        # the chip pushes the wide form past the half-pane width.
        title=_tui_sessions_title(
            runtime,
            narrow=(bucket in ("narrow", "compact") or runtime.filter_term is not None),
        ),
        pin=("{focused}focus{/}" if runtime.focus_index == 3 else "{dim}[4]{/}"),
        border_style=("focused" if runtime.focus_index == 3 else "faint"),
    )
    maxlen2 = max(len(trend_box), len(sess_box))

    def _pad_box2(lines: list[str], w: int, style: str) -> list[str]:
        while len(lines) < maxlen2:
            lines.insert(-1, f"{{{style}}}║{{/}}{' ' * (w - 2)}{{{style}}}║{{/}}")
        return lines

    trend_box = _pad_box2(trend_box, left_w, "focused" if runtime.focus_index == 2 else "faint")
    sess_box = _pad_box2(sess_box, right_w, "focused" if runtime.focus_index == 3 else "faint")

    # Build per-region Text blobs. Each row band renders as a single Text
    # so intra-band line breaks are not padded to the full width by
    # Layout's line-pad; only the region-tail gets padded.
    header_text = _tui_lines_to_text(header)
    footer_text = _tui_lines_to_text(footer)
    cw_text = _tui_lines_to_text(cw_box)
    fc_text = _tui_lines_to_text(fc_box)
    trend_text = _tui_lines_to_text(trend_box)
    sess_text = _tui_lines_to_text(sess_box)

    root = Layout()
    regions: list[Layout] = [Layout(name="header", size=len(header))]
    if warn_line is not None:
        regions.append(Layout(name="warn", size=1))

    if overlay_panel is not None:
        # Fallback A: collapse the body bands into a single region containing
        # a vertically-centered overlay Panel. Preserve header + footer.
        body_rows = maxlen + 1 + maxlen2
        regions.append(Layout(name="body", size=body_rows))
        regions.append(Layout(name="footer", size=len(footer)))
        root.split_column(*regions)
        root["header"].update(header_text)
        if warn_line is not None:
            root["warn"].update(_tui_lines_to_text([warn_line]))
        root["body"].update(Align.center(overlay_panel, vertical="middle"))
        root["footer"].update(footer_text)
        root._tui_natural_height = sum(r.size or 0 for r in regions)
        return root

    regions.extend([
        Layout(name="top", size=maxlen),
        Layout(name="sep", size=1),
        Layout(name="bot", size=maxlen2),
        Layout(name="footer", size=len(footer)),
    ])
    root.split_column(*regions)

    root["header"].update(header_text)
    if warn_line is not None:
        root["warn"].update(_tui_lines_to_text([warn_line]))

    root["top"].split_row(
        Layout(name="cw", size=left_w),
        Layout(name="fc", size=right_w),
    )
    root["top"]["cw"].update(cw_text)
    root["top"]["fc"].update(fc_text)

    # The separator is intentionally a single blank row. The leading rich
    # Text of a single empty string becomes a zero-column line; Layout pads
    # it to the full width (that padding is the trailing-whitespace drift
    # accepted by the scoped-relaxation protocol).
    root["sep"].update(_tui_lines_to_text([""]))

    root["bot"].split_row(
        Layout(name="trend", size=left_w),
        Layout(name="sess", size=right_w),
    )
    root["bot"]["trend"].update(trend_text)
    root["bot"]["sess"].update(sess_text)
    root["footer"].update(footer_text)
    # Stash the natural (content-filling) height so ``_tui_render_once``
    # can recover the pre-refactor row count without padding to the full
    # terminal. Live mode ignores this attribute — it lets Layout fill the
    # actual terminal height, which is the desired TUI behavior.
    root._tui_natural_height = sum(r.size or 0 for r in regions)
    return root


def _tui_render_variant_b(
    snap: DataSnapshot, runtime: RuntimeState,
    width: int, height: int, bucket: str,
    *, overlay_panel: Panel | None = None,
) -> Layout:
    """Return a ``rich.layout.Layout`` for the whole Variant B frame.

    Structure: ribbon -> subheader -> hero row (big meter + promoted
    sparkline) -> forecast-budget strip -> full-width sessions -> footer.

    Vertical bands as Layout regions:
      ribbon (size=1), sub (size=1), rule (size=1),
      warn? (size=1, narrow only), blank1 (size=1),
      hero_row (split_row hero + trend, size=len(hero_box)),
      blank2 (size=1), fc_strip (size=len(fc_strip_box)),
      blank3 (size=1),
      sessions (size=len(sess_box)), footer (size=len(footer_lines))

    When ``overlay_panel`` is provided, the body bands collapse into one
    ``body`` region filled with a centered Align(overlay_panel) so the
    help overlay or v2 detail modal appears in the dashboard's body area
    (Fallback A overlay). Ribbon / subheader / rule / footer remain visible.
    """
    from rich.layout import Layout
    from rich.align import Align

    # --- Ribbon ---------------------------------------------------------
    verdict = _tui_verdict_of(snap.forecast) if snap.forecast else "LOW CONF"
    vcls = _TUI_VERDICT_CLS[verdict]
    # _TUI_VERDICT_CLS always maps to ok/warn/bad after the SSoT fix, so vcls
    # is guaranteed to be a valid badge class here.
    wa = rc = None
    if snap.forecast:
        # The kernel's selected projection and the second method beside it,
        # through the one decomposition (#661 S2 spec section 3.3).
        wa, rc = _tui_projection_pair(snap.forecast)
    vmsg = _TUI_VERDICT_SHORT[verdict]
    if wa is None:
        ribbon_text = (f"  [ {verdict} ]   {vmsg}   ·   "
                       f"projection withheld")
    else:
        ribbon_text = f"  [ {verdict} ]   {vmsg}   ·   week-avg {wa}%   ·   recent-24h {rc}%"
    ribbon_pad = max(0, width - len(ribbon_text))
    ribbon = f"{{badge.{vcls}}}{ribbon_text}{' ' * ribbon_pad}{{/}}"

    # --- Subheader ------------------------------------------------------
    cw = snap.current_week
    if cw:
        import time as _t
        sync_age = 0
        if snap.last_sync_at is not None:
            sync_age = int(_t.monotonic() - snap.last_sync_at)
        sync_txt = f"synced {sync_age}s ago" if snap.last_sync_at is not None else "synced —"
        # Pre-compute interpolated fragments so nothing inside the f-string
        # uses a nested conditional format spec (which Python rejects).
        dpp_str = (
            f"${cw.dollars_per_percent:.2f}"
            if cw.dollars_per_percent is not None else "—"
        )
        reset_delta = cw.week_end_at - snap.generated_at
        reset_secs = max(0, int(reset_delta.total_seconds()))
        reset_days = reset_secs // 86400
        reset_hrs = (reset_secs % 86400) // 3600
        sub = (
            f" {{bright.b}}Week {format_display_dt(cw.week_start_at, runtime.display_tz, fmt='%b %d', suffix=False)}–"
            f"{format_display_dt(cw.week_end_at, runtime.display_tz, fmt='%b %d', suffix=False)}{{/}}   "
            f"{{dim}}${cw.spent_usd:.2f} spent · $/1% {dpp_str} · "
            f"resets in {reset_days}d {reset_hrs}h{{/}}"
            f"   ·   {{dim.pulse}}● {sync_txt}{{/}}"
        )
    elif snap.last_sync_error:
        sub = (" {warn}⚠ sync failed: "
               + _tui_escape_tags(snap.last_sync_error) + "{/}")
    else:
        sub = " {dim}no current-week data yet{/}"

    hero_left_w = 55 if bucket != "wide" else int(width * 0.56)
    hero_right_w = width - hero_left_w

    hero_body = _tui_panel_current_week_hero(snap, runtime, hero_left_w)

    # Big sparkline on the right (promoted trend view).
    heights = [r.spark_height for r in snap.trend] or [1]
    big = _tui_sparkline_big(heights).split("\n")
    cur_rate = (snap.trend[-1].dollars_per_percent if snap.trend else None)
    cur_delta = (snap.trend[-1].delta_dpp if snap.trend else None)
    rate_str = f"${cur_rate:.2f}" if cur_rate is not None else "—"
    if cur_delta is None:
        delta_str = "—"
    else:
        sign = "+" if cur_delta >= 0 else ""
        delta_str = f"{sign}{cur_delta:.2f}"

    trend_title_text = "this week" if bucket != "wide" else "$/1% OVER 8 WEEKS"
    trend_body = [
        "",
        f"  {{dim}}{trend_title_text}{{/}}  "
        f"{{bright.b}}{rate_str}{{/}}  {{ok}}{delta_str}{{/}}",
        "",
        f"  {{accent}}{big[0] if len(big) > 0 else ''}{{/}}",
        f"  {{accent}}{big[1] if len(big) > 1 else ''}{{/}}",
        f"  {{accent}}{big[2] if len(big) > 2 else ''}{{/}}",
        f"  {{faint}}{'─' * min(hero_right_w - 4, 24)}{{/}}",
        "",
    ]

    hero_box = _tui_tagged_box_lines(
        width=hero_left_w, body_tagged=hero_body,
        title="{accent.b}Current Week{/}",
        pin=("{focused}focus{/}" if runtime.focus_index == 0 else "{dim}[1]{/}"),
        border_style=("focused" if runtime.focus_index == 0 else "faint"),
    )
    trend_box = _tui_tagged_box_lines(
        width=hero_right_w, body_tagged=trend_body,
        title="{accent.b}$/1% Trend{/} {dim}· 8 weeks{/}",
        pin=("{focused}focus{/}" if runtime.focus_index == 2 else "{dim}[3]{/}"),
        border_style=("focused" if runtime.focus_index == 2 else "faint"),
    )
    m = max(len(hero_box), len(trend_box))

    def _pad(lines: list[str], w: int, style: str) -> list[str]:
        while len(lines) < m:
            lines.insert(-1, f"{{{style}}}║{{/}}{' ' * (w - 2)}{{{style}}}║{{/}}")
        return lines

    hero_box = _pad(hero_box, hero_left_w, "focused" if runtime.focus_index == 0 else "faint")
    trend_box = _pad(trend_box, hero_right_w, "focused" if runtime.focus_index == 2 else "faint")

    # --- Forecast & Budget strip ----------------------------------------
    if snap.forecast:
        b100 = next((r for r in snap.forecast.budgets if r.target_percent == 100), None)
        b90 = next((r for r in snap.forecast.budgets if r.target_percent == 90), None)
        b100_s = (
            f"${b100.dollars_per_day:.2f}/d"
            if b100 and b100.dollars_per_day is not None else "—"
        )
        b90_s = (
            f"${b90.dollars_per_day:.2f}/d"
            if b90 and b90.dollars_per_day is not None else "—"
        )
        reset_str = (
            format_display_dt(cw.week_end_at, runtime.display_tz, fmt="%b %d %H:%M", suffix=True)
            if cw else "—"
        )
        if wa is None:
            # #661 S2 spec section 3.2: the strip states the withholding and
            # its cause rather than colouring a bar from a meter that supplies
            # no point estimate.
            projection_fragment = (
                f"  {{dim}}projection{{/}} {{warn.b}}withheld{{/}}  "
                f"{{faint}}{_tui_projection_cause(snap.forecast)}{{/}}  ")
        else:
            projection_fragment = (
                f"  {{dim}}wk-avg{{/}} {{{_tui_bar_color(wa)}.b}}{wa}%{{/}}  "
                f"{{dim}}24h{{/}} {{{_tui_bar_color(rc)}.b}}{rc}%{{/}}  ")
        fcstrip_body = [
            "",
            (projection_fragment
             + f"{{faint}}│{{/}}  "
             f"{{dim}}≤100%{{/}} {{bright.b}}{b100_s}{{/}}  "
             f"{{dim}}≤90%{{/}} {{bright.b}}{b90_s}{{/}}  "
             f"{{faint}}│{{/}}  "
             f"{{dim}}reset{{/}} {{bright}}{reset_str}{{/}}"),
            "",
        ]
    else:
        fcstrip_body = ["", "  {dim}forecast unavailable{/}", ""]
    fc_strip_box = _tui_tagged_box_lines(
        width=width, body_tagged=fcstrip_body,
        title="{accent.b}Forecast & Budget{/}",
        pin=("{focused}focus{/}" if runtime.focus_index == 1 else "{dim}[2]{/}"),
        border_style=("focused" if runtime.focus_index == 1 else "faint"),
    )

    # --- Sessions (full-width, always focused in B) --------------------
    # Chrome around the sessions panel:
    #   ribbon(1) + sub(1) + rule(1) + 1 blank
    #   + hero_box lines
    #   + 1 blank after hero
    #   + fc_strip_box lines
    #   + 1 blank after fc strip
    #   + 2 lines for the sessions box borders (top + bottom)
    #   + 5 sessions-panel chrome lines (leading blank + header + ruler
    #     + trailing blank + "↑↓ scroll · N below")
    #   + footer_lines(2)
    if runtime.input_mode is not None:
        match_count = None
        if runtime.input_mode == "filter":
            match_count = sum(
                1 for s in snap.sessions
                if (runtime.input_buffer.lower() in s.project_label.lower()
                    or runtime.input_buffer.lower() in s.model_primary.lower())
            ) if runtime.input_buffer else None
        elif runtime.input_mode == "search":
            if runtime.input_buffer:
                needle = runtime.input_buffer.lower()
                # See _tui_render_variant_a: count must match the navigable
                # post-filter set used by _tui_panel_sessions.
                pool = _tui_apply_session_filter(snap.sessions, runtime.filter_term)
                count = 0
                for s in pool:
                    hay = (
                        s.project_label.lower() + "|"
                        + s.model_primary.lower() + "|"
                        + _tui_format_started(s.started_at, snap.generated_at, runtime.display_tz).lower()
                    )
                    if needle in hay:
                        count += 1
                match_count = count
            else:
                match_count = None
        footer_lines = _tui_render_input_prompt(runtime, width, match_count=match_count)
    else:
        footer_lines = _tui_footer_keys(width)
    sessions_chrome = 5       # "" + header + ruler + "" + "↑↓ scroll · N below"
    box_borders = 2           # sessions box top + bottom
    non_session_rows = (
        4                      # ribbon + sub + rule + blank
        + len(hero_box)
        + 1                    # blank after hero
        + len(fc_strip_box)
        + 1                    # blank after fc strip
        + box_borders
        + sessions_chrome
        + len(footer_lines)
    )
    rows_visible = max(3, height - non_session_rows)
    sess_body = _tui_panel_sessions(
        snap, runtime, width,
        rows_visible=rows_visible,
        show_project_col=(bucket == "wide"),
    )
    sess_box = _tui_tagged_box_lines(
        width=width, body_tagged=sess_body,
        title=_tui_sessions_title(runtime, narrow=(bucket == "narrow")),
        pin=("{focused}focus{/}" if runtime.focus_index == 3 else "{dim}[4]{/}"),
        border_style=("focused" if runtime.focus_index == 3 else "faint"),
    )

    # --- Assemble -------------------------------------------------------
    rule_line = "{faint}" + ("═" * width) + "{/}"
    warn_line = (
        "{warn}⚠ narrow terminal — some columns hidden{/}"
        if bucket == "narrow" else None
    )

    hero_text = _tui_lines_to_text(hero_box)
    trend_text = _tui_lines_to_text(trend_box)
    fc_strip_text = _tui_lines_to_text(fc_strip_box)
    sess_text = _tui_lines_to_text(sess_box)
    footer_text = _tui_lines_to_text(footer_lines)

    root = Layout()
    regions: list[Layout] = [
        Layout(name="ribbon", size=1),
        Layout(name="sub", size=1),
        Layout(name="rule", size=1),
    ]
    if warn_line is not None:
        regions.append(Layout(name="warn", size=1))

    if overlay_panel is not None:
        # Fallback A: collapse the body bands into one ``body`` region
        # holding a centered overlay Panel. Ribbon/sub/rule/footer remain.
        body_rows = (
            1                 # blank after rule
            + len(hero_box)
            + 1               # blank after hero
            + len(fc_strip_box)
            + 1               # blank after fc strip
            + len(sess_box)
        )
        regions.append(Layout(name="body", size=body_rows))
        regions.append(Layout(name="footer", size=len(footer_lines)))
        root.split_column(*regions)
        root["ribbon"].update(_tui_lines_to_text([ribbon]))
        root["sub"].update(_tui_lines_to_text([sub]))
        root["rule"].update(_tui_lines_to_text([rule_line]))
        if warn_line is not None:
            root["warn"].update(_tui_lines_to_text([warn_line]))
        root["body"].update(Align.center(overlay_panel, vertical="middle"))
        root["footer"].update(footer_text)
        root._tui_natural_height = sum(r.size or 0 for r in regions)
        return root

    regions.extend([
        Layout(name="blank1", size=1),
        Layout(name="hero_row", size=len(hero_box)),
        Layout(name="blank2", size=1),
        Layout(name="fc_strip", size=len(fc_strip_box)),
        Layout(name="blank3", size=1),
        Layout(name="sessions", size=len(sess_box)),
        Layout(name="footer", size=len(footer_lines)),
    ])
    root.split_column(*regions)

    root["ribbon"].update(_tui_lines_to_text([ribbon]))
    root["sub"].update(_tui_lines_to_text([sub]))
    root["rule"].update(_tui_lines_to_text([rule_line]))
    if warn_line is not None:
        root["warn"].update(_tui_lines_to_text([warn_line]))

    root["blank1"].update(_tui_lines_to_text([""]))
    root["hero_row"].split_row(
        Layout(name="hero", size=hero_left_w),
        Layout(name="trend", size=hero_right_w),
    )
    root["hero_row"]["hero"].update(hero_text)
    root["hero_row"]["trend"].update(trend_text)
    root["blank2"].update(_tui_lines_to_text([""]))
    root["fc_strip"].update(fc_strip_text)
    root["blank3"].update(_tui_lines_to_text([""]))
    root["sessions"].update(sess_text)
    root["footer"].update(footer_text)
    root._tui_natural_height = sum(r.size or 0 for r in regions)
    return root


_TUI_HELP_LINES = [
    "",
    "  {accent.b}Dashboard{/}",
    "",
    "    {bright}q{/} {dim}·{/} {fg}quit{/}",
    "    {bright}r{/} {dim}·{/} {fg}force refresh{/}",
    "    {bright}v{/} {dim}·{/} {fg}toggle variant (conventional/expressive){/}",
    "    {bright}Tab{/} {dim}·{/} {fg}cycle focus across panels{/}",
    "    {bright}↑↓ / j k{/} {dim}·{/} {fg}scroll sessions or modal{/}",
    "    {bright}PgUp/PgDn{/} {dim}·{/} {fg}page scroll{/}",
    "",
    "  {accent.b}Sessions panel{/}",
    "    {bright}s{/} {dim}·{/} {fg}cycle sort key{/}",
    "    {bright}f{/} {dim}·{/} {fg}filter (project|model substring){/}",
    "    {bright}/{/} {dim}·{/} {fg}search (highlight + jump){/}",
    "    {bright}n / N{/} {dim}·{/} {fg}next/prev search match{/}",
    "",
    "  {accent.b}Detail modals{/}",
    "    {bright}Enter{/} {dim}·{/} {fg}open detail of focused panel{/}",
    "    {bright}1 2 3 4{/} {dim}·{/} {fg}open Current/Forecast/Trend/Sessions detail{/}",
    "    {bright}Esc{/} {dim}·{/} {fg}close modal · cancel input · close help{/}",
    "",
    "  {bright}?{/} {dim}·{/} {fg}toggle help{/}",
    "",
]


def _tui_render_help(width: int, height: int) -> Panel:
    """Return a ``rich.panel.Panel`` for the help overlay.

    The Panel lists the keybindings; the caller is responsible for
    centering it via ``rich.align.Align.center`` and composing it over
    the variant Layout (see the body-region-swap overlay in
    ``_tui_render_variant_a`` / ``_tui_render_variant_b``).

    ``height`` is accepted for API symmetry but not currently used —
    the Panel auto-sizes to its content.
    """
    from rich import box as _rich_box
    from rich.panel import Panel as _Panel

    # Build body Text from _TUI_HELP_LINES verbatim (tags unchanged).
    body = _tui_lines_to_text(_TUI_HELP_LINES)
    panel_w = min(max(width - 4, 20), 60)
    return _Panel(
        body,
        box=_rich_box.DOUBLE,
        title=_tui_colortag("{accent.b}Help{/}"),
        subtitle=_tui_colortag("{dim}? to close{/}"),
        border_style="accent",
        width=panel_w,
    )


def _tui_modal_max_width(width: int) -> int:
    """Per-bucket modal width (spec §5.1)."""
    bucket = _tui_width_bucket(width)
    if bucket == "wide":
        return min(width - 4, 90)
    if bucket == "compact":
        return min(width - 4, 70)
    # narrow
    return max(60, width - 2)


def _tui_render_modal(
    snap: DataSnapshot,
    runtime: RuntimeState,
    width: int,
    height: int,
) -> Panel:
    """Render the active detail modal as a centered Panel.

    Dispatches on runtime.modal_kind to a per-kind content builder.
    Per-kind builders return list[str] (color-tagged lines); this
    function slices them by runtime.modal_scroll, wraps in a Panel
    with the shared chrome, and returns it for body-region-swap
    composition.

    Spec §4.1 (chrome) + §4.6 (per-kind content).
    """
    from rich import box as _rich_box
    from rich.panel import Panel as _Panel

    kind = runtime.modal_kind or "current_week"
    if kind == "current_week":
        title, content_lines = _tui_modal_current_week(snap, runtime, width)
    elif kind == "forecast":
        title, content_lines = _tui_modal_forecast(snap, runtime, width)
    elif kind == "trend":
        title, content_lines = _tui_modal_trend(snap, runtime, width)
    elif kind == "session":
        title, content_lines = _tui_modal_session(snap, runtime, width)
    else:
        title = "Modal"
        content_lines = ["", "  {dim}placeholder{/}", ""]

    panel_w = _tui_modal_max_width(width)
    panel_h = min(height - 4, 30)
    viewport = max(5, panel_h - 4)  # subtract title + subtitle + padding

    total = len(content_lines)
    scroll = max(0, min(runtime.modal_scroll, max(0, total - viewport)))
    runtime.modal_scroll = scroll  # write back the clamp
    visible = content_lines[scroll : scroll + viewport]
    # Pad to viewport so the panel height is stable across scrolls.
    while len(visible) < viewport:
        visible.append("")

    body = _tui_lines_to_text(visible)
    subtitle = "{dim}Esc back{/}"
    if total > viewport:
        subtitle = f"{{dim}}Esc back · {scroll + 1}-{scroll + viewport}/{total} ↓{{/}}"

    return _Panel(
        body,
        box=_rich_box.DOUBLE,
        title=_tui_colortag(title),
        subtitle=_tui_colortag(subtitle),
        border_style="accent",
        width=panel_w,
    )


# ---- per-kind modal content builders (spec §4.6) ----
def _tui_modal_current_week(snap, runtime, width):
    """Per-percent milestones for the current week (spec §4.6.1)."""
    cw = snap.current_week
    milestones = snap.percent_milestones
    if cw is None:
        return ("{accent.b}Current Week · per-percent{/}",
                ["", "  {dim}No current week"
                 + _tui_record_advice(snap, " — run record-usage") + "{/}",
                 ""])
    if not milestones:
        return ("{accent.b}Current Week · per-percent{/}",
                ["", "  {dim}No milestones yet"
                 + _tui_record_advice(snap, " — keep recording usage.")
                 + "{/}", ""])
    # #620 S1 D5/A5: `TuiCurrentWeek.dollars_per_percent` is `None` when no
    # usage has been observed. `or 0.0` printed `avg $/1% $0.00`, which is a
    # measured-looking answer to a question nothing measured. Every other TUI
    # site already renders that absence as an em dash; this one did not.
    avg_dpp_str = (
        f"${cw.dollars_per_percent:.2f}"
        if cw.dollars_per_percent is not None else "—"
    )
    cumul = cw.spent_usd
    header = [
        "",
        f"  {{dim}}Week{{/}} {{b}}{format_display_dt(cw.week_start_at, runtime.display_tz, fmt='%b %d', suffix=False)} – {format_display_dt(cw.week_end_at, runtime.display_tz, fmt='%b %d', suffix=False)}{{/}}   "
        f"{{dim}}milestones reached{{/}} {{warn.b}}{len(milestones)}{{/}}",
        f"  {{dim}}avg $/1%{{/}} {{b}}{avg_dpp_str}{{/}}     {{dim}}cumulative{{/}} {{b}}${cumul:.2f}{{/}}",
        "",
    ]
    bucket = _tui_width_bucket(width)
    show_5h = bucket != "narrow"
    if show_5h:
        header.append("   {dim.b}  %  Crossed at             Cumul    Marginal   5-hr{/}")
        header.append("   {faint}─── ────────────────────── ──────── ────────── ──────{/}")
    else:
        header.append("   {dim.b}  %  Crossed at             Cumul    Marginal{/}")
        header.append("   {faint}─── ────────────────────── ──────── ──────────{/}")
    rows = []
    for ms in milestones:
        ts_str = format_display_dt(
            ms.crossed_at, runtime.display_tz,
            fmt="%b %d %H:%M:%S", suffix=True,
        )
        cumul_str = _fmt_usd_accounting(ms.cumulative_cost_usd, 2).ljust(8)
        marg_str = (_fmt_usd_accounting(ms.marginal_cost_usd, 2)
                    if ms.marginal_cost_usd is not None else "—").ljust(10)
        line = f"   {{b}}{ms.percent:>3}{{/}} {{bright}}{ts_str:<22}{{/}} {{b}}{cumul_str}{{/}} {{b}}{marg_str}{{/}}"
        if show_5h:
            five_str = (f"{int(ms.five_hour_pct_at_crossing)}%"
                        if ms.five_hour_pct_at_crossing is not None else "—")
            line += f" {{dim}}{five_str:<5}{{/}}"
        rows.append(line)
        # #961: on its own line, because the compact modal has no room for it
        # beside the figure. `getattr`: the modal is also driven by duck-typed
        # rows that predate the field.
        if show_5h and getattr(ms, "five_hour_retired", False):
            effective = ms.effective_five_hour_pct_at_crossing
            note = "retired reading" + (
                "" if effective is None else f" · {effective:.0f}% effective")
            rows.append(f"{{dim}}{note:>56}{{/}}")
    if runtime.modal_snap_pending:
        if len(rows) > 10:
            runtime.modal_scroll = len(rows) + len(header) - 10
        runtime.modal_snap_pending = False
    return ("{accent.b}Current Week · per-percent{/}", header + rows)

def _tui_modal_forecast(snap, runtime, width):
    """Forecast --explain content (spec §4.6.2)."""
    fc = snap.forecast
    if fc is None or getattr(fc, "inputs", None) is None:
        return ("{accent.b}Forecast · explain{/}",
                ["", "  {dim}Forecast unavailable — current week is empty.{/}", ""])
    inp = fc.inputs
    verdict = _tui_verdict_of(fc)
    vcls = _TUI_VERDICT_CLS[verdict]
    # Hero label band right-pads to 15 chars so value columns align:
    # "Now" + 12, "Week elapsed" + 3, "Used now" + 7, "Used 24h ago" + 3.
    lines = [
        "",
        f"  {{dim}}Now{{/}}            {{b}}{format_display_dt(inp.now_utc, runtime.display_tz, fmt='%Y-%m-%d %H:%M', suffix=True)}{{/}}",
        f"  {{dim}}Week elapsed{{/}}   {{b}}{inp.elapsed_hours:.1f}h / 168h{{/}}  "
        f"{{dim}}({(inp.elapsed_hours / 168 * 100):.1f}%){{/}}",
        f"  {{dim}}Used now{{/}}       {{warn.b}}{inp.p_now:.1f}%{{/}}",
    ]
    if inp.p_24h_ago is not None:
        lines.append(f"  {{dim}}Used 24h ago{{/}}   {{dim}}{inp.p_24h_ago:.1f}%{{/}}")
    else:
        lines.append("  {dim}Used 24h ago{/}   {dim}—  (insufficient history){/}")
    lines.append("")
    # The hero band above prints the DISPLAYED readings, which is what every
    # other surface shows. The two rate lines below divide the CEILING-
    # CORRECTED midpoints of those readings, so the operands differ from the
    # numbers three lines up by half a point each. Saying so is the whole
    # point of an explain modal (#661 S2).
    lines.append("  {dim.b}Two rate paths{/}   "
                 "{faint}(operands are ceiling-corrected){/}")
    # `getattr`, because the modal is also driven by duck-typed inputs stubs
    # that predate the corrected pair; those fall back to the raw reading.
    _p_corrected = getattr(inp, "p_now_corrected", None)
    _p24_corrected = getattr(inp, "p_24h_ago_corrected", None)
    _rate_num = projection_base(inp)
    _censored = bool(getattr(fc, "right_censored", False))
    if fc.r_avg is None:
        lines.append("  {dim}  r_avg     unavailable — "
                     + _tui_projection_cause(fc) + "{/}")
    else:
        lines.append(f"  {{dim}}  r_avg     {_rate_num:.1f} / {inp.elapsed_hours:.1f}      = {{/}}{{b}}{fc.r_avg:.4f} %/h{{/}}")
    if (fc.r_recent is not None and _p24_corrected is not None
            and _p_corrected is not None):
        lines.append(f"  {{dim}}  r_recent  ({_p_corrected:.1f}-{_p24_corrected:.1f}) / {inp.t_24h_actual_hours:.1f}  = {{/}}{{b}}{fc.r_recent:.4f} %/h{{/}}")
    elif _censored:
        # The cause is the CENSORING, not a missing sample: this shape can
        # carry a 24-hour-prior reading and still have no rate, because the
        # current reading has no point estimate to subtract from.
        lines.append("  {dim}  r_recent  unavailable — "
                     + _tui_projection_cause(fc) + "{/}")
    else:
        lines.append("  {dim}  r_recent  unavailable — no 24h-prior sample{/}")
    lines.append("")
    lines.append(f"  {{dim.b}}Project to week end ({inp.remaining_hours:.1f}h remaining){{/}}")
    _wa_sel = getattr(fc, "week_avg_projection_pct", None)
    if _wa_sel is None:
        lines.append("  {dim}  projection     = withheld — "
                     + _tui_projection_cause(fc) + "{/}")
    elif fc.r_recent is not None and fc.final_percent_high is not None:
        base = _rate_num
        rc = base + fc.r_recent * inp.remaining_hours
        lines.append(f"  {{dim}}  by week-avg    = {{/}}{{warn}}{_wa_sel:.1f}%{{/}}")
        lines.append(f"  {{dim}}  by recent-24h  = {{/}}{{ok}}{rc:.1f}%{{/}}")
        lines.append(f"  {{dim}}  high           = {{/}}{{{vcls}.b}}{fc.final_percent_high:.1f}%{{/}}     {{dim}}verdict:{{/}} {{{vcls}.b}}{verdict}{{/}}")
    else:
        lines.append(f"  {{dim}}  projection     = {{/}}{{{vcls}.b}}{_wa_sel:.1f}%{{/}}     {{dim}}verdict:{{/}} {{{vcls}.b}}{verdict}{{/}}")
    lines.append("")
    lines.append(f"  {{dim.b}}Daily $ budgets ({inp.remaining_days:.3f} days remaining){{/}}")
    if not fc.budgets:
        # The censored branch of `_compute_forecast` publishes NO budget rows
        # at all, because every one of them is priced off headroom the meter
        # cannot bound. The loop below then emitted nothing and the section
        # rendered as a bare header with no rows and no cause — beside a
        # projection line that states its own. A heading over silence reads
        # as a rendering fault, not as a withholding.
        lines.append("  {dim}  —  withheld — " + _tui_projection_cause(fc)
                     + "{/}")
    for b in fc.budgets:
        if b.dollars_per_day is not None:
            lines.append(f"  {{dim}}  ≤{b.target_percent}%   {{/}}{{b}}${b.dollars_per_day:.2f}/day{{/}}")
        elif b.pct_headroom is None:
            lines.append(f"  {{dim}}  ≤{b.target_percent}%   {{/}}{{dim}}—  (already past){{/}}")
        else:
            # #620 S1 D5: `dollars_per_day` is also None when the $/1% rate
            # itself is withheld, and there the target has NOT been passed —
            # there is headroom and no rate to price it with. Naming the
            # wrong cause is the defect this session removes.
            lines.append(f"  {{dim}}  ≤{b.target_percent}%   {{/}}{{dim}}—  (no rate observed){{/}}")
    lines.append("")
    confidence = inp.confidence
    lines.append(f"  {{dim}}confidence: {confidence} · based on 7-day rate{{/}}")
    return ("{accent.b}Forecast · explain{/}", lines)

def _tui_modal_trend(snap, runtime, width):
    """Weekly history for the Trend modal (spec §4.6.3)."""
    history = snap.weekly_history
    if not history:
        return ("{accent.b}Trend · weekly history{/}",
                ["", "  {dim}No weekly history available yet.{/}", ""])
    bucket = _tui_width_bucket(width)
    show_age = bucket != "narrow"
    # Header
    valid = [h for h in history if h.dollars_per_percent is not None]
    avg_dpp = stable_sum(h.dollars_per_percent for h in valid) / len(valid) if valid else 0.0
    if len(valid) >= 2:
        first_dpp = valid[0].dollars_per_percent
        last_dpp = valid[-1].dollars_per_percent
        trend_pct = ((last_dpp - first_dpp) / first_dpp * 100) if first_dpp else 0.0
    else:
        trend_pct = 0.0
    trend_sign = "+" if trend_pct >= 0 else ""
    trend_cls = "warn" if abs(trend_pct) >= 5 else "ok"
    lines = [
        "",
        f"  {{dim}}Last{{/}} {{b}}{len(history)} weeks{{/}}     "
        f"{{dim}}avg $/1%{{/}} {{b}}${avg_dpp:.2f}{{/}}     "
        f"{{dim}}trend{{/}} {{{trend_cls}}}{trend_sign}{trend_pct:.0f}%{{/}}",
        "",
    ]
    if show_age:
        lines.append("   {dim.b}  Week starting    Used%    Cost     $/1%      Δ{/}")
        lines.append("   {faint}─────────────────  ──────  ────────  ──────  ──────{/}")
    else:
        lines.append("   {dim.b}  Week     Used%    Cost     $/1%{/}")
        lines.append("   {faint}─────────  ──────  ────────  ──────{/}")
    n = len(history)
    for i, h in enumerate(history):
        ago = n - 1 - i
        marker = "▶" if h.is_current else " "
        if h.used_pct is None:
            used_cell = "—"
            used_cls = "dim"
        else:
            used_cell = f"{h.used_pct:.1f}%"
            used_cls = "ok" if h.used_pct < 70 else ("warn" if h.used_pct < 90 else "bad")
        dpp_cell = f"${h.dollars_per_percent:.2f}" if h.dollars_per_percent is not None else "—"
        delta_cell = ""
        if h.delta_dpp is not None:
            sign = "+" if h.delta_dpp >= 0 else ""
            cls = "ok" if h.delta_dpp >= 0 else "dim"
            delta_cell = f"{{{cls}}}{sign}{h.delta_dpp:.2f}{{/}}"
        else:
            delta_cell = "{dim}  —{/}"
        cost_cell = (f"${(h.dollars_per_percent or 0) * (h.used_pct or 0):.2f}"
                     if h.used_pct is not None and h.dollars_per_percent else "—")
        if show_age:
            label = f"{h.week_label} ({ago:>2}w ago)" if ago > 0 else f"{h.week_label} (now)"
            lines.append(
                f"   {{focused.b}}{marker}{{/}} {{b}}{label:<17}{{/}}  "
                f"{{{used_cls}}}{used_cell:>5}{{/}}  {{b}}{cost_cell:>7}{{/}}  "
                f"{{b}}{dpp_cell:>5}{{/}}   {delta_cell}"
            )
        else:
            lines.append(
                f"   {{focused.b}}{marker}{{/}} {{b}}{h.week_label:<7}{{/}}  "
                f"{{{used_cls}}}{used_cell:>5}{{/}}  {{b}}{cost_cell:>7}{{/}}  {{b}}{dpp_cell:>5}{{/}}"
            )
    lines.append("")
    # Default scroll: bottom (current week is most relevant).
    if runtime.modal_snap_pending:
        if len(lines) > 12:
            runtime.modal_scroll = len(lines) - 12
        runtime.modal_snap_pending = False
    return ("{accent.b}Trend · weekly history{/}", lines)

def _tui_modal_session(snap, runtime, width):
    """Session detail modal (spec §4.6.4).

    Looks up the topmost-visible session by index and queries
    _tui_build_session_detail on demand. Fixture goldens may inject
    a deterministic detail via runtime.session_detail_override.
    """
    sessions = _tui_sort_sessions(snap.sessions, runtime.sort_key)
    if runtime.filter_term:
        af_lower = runtime.filter_term.lower()
        sessions = [
            s for s in sessions
            if af_lower in s.project_label.lower()
            or af_lower in s.model_primary.lower()
        ]
    if not sessions:
        return ("{accent.b}Session · detail{/}",
                ["", "  {dim}No session selected.{/}", ""])
    idx = max(0, min(runtime.session_scroll, len(sessions) - 1))
    sel = sessions[idx]
    # Fixture-injection hook (dev-only, spec §5.5)
    detail = getattr(runtime, "session_detail_override", None)
    if detail is None:
        cache = runtime.session_detail_cache
        if (cache is not None
                and cache[0] == sel.session_id
                and cache[1] == snap.generated_at):
            detail = cache[2]
        else:
            detail = _tui_build_session_detail(sel.session_id, now_utc=snap.generated_at)
            runtime.session_detail_cache = (sel.session_id, snap.generated_at, detail)
    if detail is None:
        return ("{accent.b}Session · detail{/}",
                ["", "  {warn}Session no longer available · Esc to return{/}", ""])
    bucket = _tui_width_bucket(width)
    show_cwd = bucket != "narrow"
    show_full_id = bucket != "narrow"
    sid_display = detail.session_id if show_full_id else detail.session_id[:8]

    title = f"{{accent.b}}Session · {format_display_dt(detail.started_at, runtime.display_tz, fmt='%H:%M:%S', suffix=True)} ({_tui_escape_tags(detail.project_label)}){{/}}"
    lines = [
        "",
        f"  {{dim}}Session ID{{/}}     {{b}}{sid_display}{{/}}",
        f"  {{dim}}Started{{/}}        {{b}}{format_display_dt(detail.started_at, runtime.display_tz, fmt='%Y-%m-%d %H:%M:%S', suffix=True)}{{/}}",
        f"  {{dim}}Last activity{{/}}  {{b}}{format_display_dt(detail.last_activity_at, runtime.display_tz, fmt='%Y-%m-%d %H:%M:%S', suffix=True)}{{/}}",
        f"  {{dim}}Duration{{/}}       {{b}}{_tui_format_dur(detail.duration_minutes)}{{/}}",
        f"  {{dim}}Project{{/}}        {{b}}{_tui_escape_tags(detail.project_label)}{{/}}",
    ]
    if show_cwd:
        cwd_max = max(20, _tui_modal_max_width(width) - 18)
        cwd_shown = detail.project_path
        if len(cwd_shown) > cwd_max:
            cwd_shown = "…" + cwd_shown[-(cwd_max - 1):]
        lines.append(f"  {{dim}}  cwd{{/}}          {{dim}}{_tui_escape_tags(cwd_shown)}{{/}}")
    src_count = len(detail.source_paths)
    src_note = "1 (no resumes across files)" if src_count == 1 else f"{src_count} (resumed across files)"
    lines.append(f"  {{dim}}Source files{{/}}   {{b}}{src_note}{{/}}")
    lines.append("")
    lines.append("  {dim.b}Models{/}")
    for model_name, role in detail.models:
        padded = f"{model_name:<16}"
        lines.append(f"  {{dim}}  {{/}}{{b}}{_tui_escape_tags(padded)}{{/}}{{dim}}{role}{{/}}")
    lines.append("")
    lines.append("  {dim.b}Tokens{/}")
    lines.append(f"  {{dim}}  Input        {{/}} {{b}}{detail.input_tokens:>10,}{{/}}")
    lines.append(f"  {{dim}}  Cache create {{/}} {{b}}{detail.cache_creation_tokens:>10,}{{/}}")
    cache_pct_str = (f"   {{ok}}{int(detail.cache_hit_pct)}% cache hit{{/}}"
                     if detail.cache_hit_pct is not None else "")
    lines.append(f"  {{dim}}  Cache read   {{/}} {{b}}{detail.cache_read_tokens:>10,}{{/}}{cache_pct_str}")
    lines.append(f"  {{dim}}  Output       {{/}} {{b}}{detail.output_tokens:>10,}{{/}}")
    lines.append("")
    lines.append("  {dim.b}Cost{/}")
    for model_name, cost in detail.cost_per_model:
        padded = f"{model_name:<13}"
        lines.append(f"  {{dim}}  {_tui_escape_tags(padded)}{{/}} {{b}}${cost:.2f}{{/}}")
    lines.append("  {faint}  ─────────────────────{/}")
    lines.append(f"  {{dim}}  Total         {{/}} {{b}}${detail.cost_total_usd:.2f}{{/}}")
    return (title, lines)


def _tui_render_toast(msg: str, width: int):
    """Render a one-line deferred-feature toast as a rich.text.Text.

    The toast surfaces the message in a warn-badge style. `width` is
    accepted for symmetry with the other renderers but is not used for
    padding — the toast sits inline wherever the caller places it.
    """
    content = f"  {msg}  "
    padded = f" {{badge.warn}}{content}{{/}} "
    return _tui_colortag(padded)


def _tui_sync_interval_type(s: str) -> float:
    """argparse type validator for --sync-interval: float >= 1.0."""
    try:
        v = float(s)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"--sync-interval must be a number (got {s!r})"
        )
    if v < 1.0:
        raise argparse.ArgumentTypeError(
            f"--sync-interval must be >= 1.0 seconds (got {v})"
        )
    return v


def _tui_refresh_interval_type(s: str) -> float:
    """argparse type validator for --refresh: float > 0.0.

    Non-positive values would make the keyboard-poll select() return
    immediately every iteration, busy-spinning the redraw loop.
    """
    try:
        v = float(s)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"--refresh must be a number (got {s!r})"
        )
    if v <= 0.0:
        raise argparse.ArgumentTypeError(
            f"--refresh must be > 0 seconds (got {v})"
        )
    return v


# ── #278 Theme A (A2): progressive first-run ingest fill ─────────────────────
# A first-run / long-gap dashboard sync walks many files and takes seconds to
# tens-of-seconds; before this it published exactly once at the end (empty →
# single jump). A2 wires the existing ``sync_cache(progress=…)`` seam to a
# THROTTLED partial republish so the heavy panels fill progressively. It is
# self-limiting to first-run: a warm returning user's sync finishes under T, so
# the throttle never fires and A2 is a pure no-op (exactly one publish). Not
# user-configurable (YAGNI).
_A2_PARTIAL_THROTTLE_S = 2.0  # T


class _A2ThrottleClock:
    """Completion-measured throttle for A2 partial republishes.

    ``should_fire(now)`` is True at most once per ``interval_s``, measured from
    the LAST fire's COMPLETION — call ``mark_done(now)`` after the partial build
    finishes so a slow partial self-spaces rather than stacking (spec §2.2).
    Seeded at the sync's START, so the first partial waits a full interval and a
    sub-T warm sync fires zero partials.
    """
    __slots__ = ("_interval", "_last")

    def __init__(self, interval_s: float, *, start: float):
        self._interval = interval_s
        self._last = start

    def should_fire(self, now: float) -> bool:
        return (now - self._last) >= self._interval

    def mark_done(self, now: float) -> None:
        self._last = now


def _make_a2_progress_cb(*, ref, hub, build_partial, throttle, monotonic,
                         perf=_perf):
    """Build the A2 throttled ``sync_cache`` progress callback (extracted so the
    throttle + isolation logic is unit-testable with injected deps).

    On proceed it builds a partial via ``build_partial()`` (a fresh, complete
    ``skip_sync=True`` snapshot over the current committed cache — NOT nested in
    another build) and stores the clean non-hydrating object on ``ref``, then
    publishes a ``hydrating=True`` COPY over the hub (§1.4.1 shared-object-leak:
    only the publish carries the latch, so the memo's retained object stays
    clean). The dispatch-memo write itself happens inside ``build_partial()`` /
    ``_tui_build_snapshot`` (its snapshot-cache reconcile step), NOT in this cb.

    #583 S1 §2.1: this used to return early whenever perf tracing was active,
    which meant arming the trace silently switched progressive fill off. The
    hazard that justified the suppression is real but narrower than a blanket
    skip — the partial build's unconditional ``_perf.reset_thread()`` rebinds
    ``_tls.stack`` while the enclosing ``sync_cache`` still holds its ``walk``
    phase, whose ``Phase._stack`` is the original list, so the outer phase
    would later close into a detached or fragmented root. Isolating the partial
    build's thread state addresses exactly that, and the publication now
    happens whether or not tracing is on.

    #787 / #861 revision 34 L2: A2 fills the FIRST build only. When the sync
    starts over a coherent frame (`_tui_dashboard_frame_is_coherent`), an
    ingest that runs past the throttle (behind a cache vacuum's exclusive
    hold, for example) builds and publishes nothing, so no client and no
    `/api/data` read reports a complete dashboard as hydrating; the tick's
    final publication replaces the held frame as before. Decided once, from
    the frame held when the callback is made: a first build's own partials
    are coherent frames, so a check per progress call would end the
    progressive fill after its first partial.
    """
    if _tui_dashboard_frame_is_coherent(ref.get()):
        return lambda _stats: None
    # #1199 §4.3: a partial that stats.db refused publishes nothing and is the
    # ingest's last: this runs under the cache writer's flock, and the next
    # one would wait for the same writer again.
    refused = False

    def cb(_stats) -> None:
        nonlocal refused
        if refused:
            return
        now = monotonic()
        if not throttle.should_fire(now):
            return
        # #1156 spec §5.4: `last_sync_at` means the last SUCCESSFUL
        # validation, and the build stamps it unconditionally. An erroring
        # partial (one with an outstanding panel-retry record carries an
        # error) keeps the stamp held before it was built, on the stored
        # frame as well as on the published copy.
        prior_sync_at = getattr(ref.get(), "last_sync_at", None)
        # #1196 spec §6.7: a progress build publishes a walk still in
        # flight, so the serving layer records it neither live nor installed.
        import _cctally_read_model_serving
        provisional = _cctally_read_model_serving.PROVISIONAL.set(True)
        try:
            with perf.isolated_thread_state():
                snap = build_partial()
        except (_TuiStoreRefusalPending,
                _cctally().StatsDbMaintenanceError):
            refused = True
            return
        finally:
            _cctally_read_model_serving.PROVISIONAL.reset(provisional)
        if snap.last_sync_error:
            snap = dataclasses.replace(snap, last_sync_at=prior_sync_at)
        # #583 S2 §6.2 publication point 3: publish what the reference now
        # HOLDS, not the local build. A request accepted while `build_partial`
        # ran is on the reference and absent from `snap`, so publishing `snap`
        # would erase its counter and the client would never settle.
        snap = ref.set(snap)
        hub.publish(dataclasses.replace(snap, hydrating=True))
        throttle.mark_done(monotonic())
    return cb


def _tui_codex_scope_owner_of(locked):
    """The read-scope owner a dashboard's locked rebuild body keeps beside its
    ingest frontier (#1108), created on first use."""
    owner = getattr(locked, "_codex_read_scope_owner", None)
    if owner is None:
        owner = _TuiCodexReadScopeOwner()
        locked._codex_read_scope_owner = owner
    return owner


@contextlib.contextmanager
def _tui_walk_report_scope(provider, collect, reports):
    """Collect a full walk's report into ``reports[provider]`` (#789 spec
    5.5) when ``collect``; otherwise a no-op."""
    if not collect:
        yield None
        return
    cache_mod = _cctally()._load_sibling("_cctally_cache")
    with cache_mod.collect_walk_report(provider) as report:
        reports[provider] = report
        yield report


def _tui_bulk_dispatch(conn, operation, **kwargs):
    """#1157 spec §3.2: route one sync call to a bulk child when the
    dashboard's coordinator is installed and the pass is bulk; None keeps it
    in-process (always, in the TUI, which installs no coordinator)."""
    bulk_pass = sys.modules.get("_lib_bulk_pass")
    if bulk_pass is None or bulk_pass.coordinator() is None:
        return None
    import _lib_bulk_operations
    return _lib_bulk_operations.dispatch(conn, operation, **kwargs)


def _tui_discovery_reason_code(reason):
    """A plan reason as a closed code (#789 spec 5.11): an exception's text
    carried in a fallback reason (it may name a path) becomes ``other``."""
    try:
        return _cctally()._load_sibling(
            "_cctally_dashboard").discovery_reason_code(reason)
    except Exception:  # noqa: BLE001
        return "other"


#: #1196 spec §6.1: the sync errors of a failed walk that raised nothing.
_TUI_ROUTED_WALK_FAILED = (
    "sync-codex-cache: the Codex walk failed in its bulk child")
_TUI_WALK_STOPPED = {
    "claude": "sync-cache: the Claude walk stopped before it completed",
    "codex": "sync-cache: the Codex walk stopped before it completed",
}


def _tui_walk_outcome(stats, routed=None) -> "tuple[str | None, str | None]":
    """One provider walk's terminal outcome (#1196 spec §6.1) as
    ``(outcome, sync error)``: ``failed`` for a routed failure or an aborted
    walk (``walk_aborted``); ``validated`` for returned statistics that are
    neither contended, handed off nor deferred (a budget-limited walk and
    ordinary per-file failures validate); otherwise None, which changes
    nothing (a whole-walk or mid-walk deferral, contention, a hand-off)."""
    if routed is not None and routed.failed:
        return "failed", _TUI_ROUTED_WALK_FAILED
    if (stats is None or (routed is not None and routed.handed_off)):
        return None, None
    if getattr(stats, "walk_aborted", False):
        return "failed", None
    if (getattr(stats, "lock_contended", False)
            or getattr(stats, "deferred_reason", None) is not None):
        return None, None
    return "validated", None


def _tui_is_cache_maintenance_refusal(exc: BaseException) -> bool:
    """Whether ``exc`` is cache.db's maintenance refusal (a repair holds its
    marker). No walk ran and nothing of one committed, so the attempt is
    neither a failed nor a validated walk (#1196 spec §6.1).

    A refusal raised from a corruption is not one: the walk hit the
    corruption, possibly after committing a batch, and the recovery that
    would have restarted it was refused, so the walk failed (#1196 review
    finding 1)."""
    cause = getattr(exc, "__cause__", None)
    if (isinstance(cause, sqlite3.DatabaseError)
            and _cctally()._is_sqlite_corruption_error(cause)):
        return False
    for candidate in (exc, cause):
        if (isinstance(candidate, _cctally_core.StoreUnavailable)
                and candidate.store == "cache"
                and candidate.reason == "maintenance"):
            return True
        if (isinstance(candidate, sqlite3.DatabaseError)
                and "cache.db maintenance is in progress" in str(candidate)
                and not _cctally()._is_sqlite_corruption_error(candidate)):
            return True
    return False


_TUI_CACHE_REPAIR = SyncFailureAttribution(
    leg="sync-cache", database="cache", corruption=False,
    refusal="maintenance", refusal_source="repair_marker")


def _tui_can_keep_repair_projects(key, built, now_utc, display_tz,
                                  display_tz_pref_override, raw_config):
    """R35-1: the Projects rows must still describe this period and zone."""
    return (built is not None and isinstance(key, tuple) and len(key) > 1
            and key[1] == _tui_render_key(display_tz_pref_override, raw_config)
            and not _snapshot_period_rolled_over(built, now_utc, display_tz))


def _tui_repair_bundle(snap, now_utc, raw_config):
    """Age the retained observation without validating any source domain."""
    import _cctally_dashboard_envelope
    bundle = snap.source_bundle
    if bundle is None:
        return None
    sources = dict(bundle.sources)
    freshness = _cctally_dashboard_envelope.current_week_freshness(
        getattr(snap.current_week, "latest_weekly_reading_at", None),
        now_utc=now_utc, oauth_usage_cfg=_tui_oauth_usage_cfg(raw_config))
    sources["claude"] = _tui_claude_with_current_week_freshness(
        sources["claude"], freshness)
    # Codex's cycle_freshness is a resolver verdict (#350). The retained
    # decision deadline includes unrelated windows and cannot replace it.
    return dataclasses.replace(bundle, sources={
        key: dataclasses.replace(state, freshness="stale", domain_freshness=None)
        for key, state in sources.items()
    })


def _tui_repair_frame(snap, now_utc, display_tz_pref_override):
    """#1101: advance the delivery clock, never the validation stamps."""
    raw_config = load_config()
    projects = snap.projects_envelope
    if projects is not None:
        # Compare against the original build, never a previous hold's
        # delivery clock. A different memo cannot certify these rows.
        key, built = _cctally()._load_sibling("_lib_snapshot_cache").dispatch_state()
        display_tz = _resolve_display_tz_obj(
            _apply_display_tz_override(raw_config, display_tz_pref_override))
        if (getattr(built, "projects_envelope", None) is not projects
                or not _tui_can_keep_repair_projects(
                    key, built, now_utc, display_tz,
                    display_tz_pref_override, raw_config)):
            projects = None
    return dataclasses.replace(
        snap, generated_at=now_utc, projects_envelope=projects,
        source_bundle=_tui_repair_bundle(snap, now_utc, raw_config))


def _tui_frame_releases(snap, provider: str) -> bool:
    """Whether ``snap``, the refresh's final build, read ``provider`` fresh
    (#1196 spec §6.1 two-phase release): a normally built frame, not a stats
    deferral, a hydrating frame or a fallback that kept a prior bundle (whose
    provider state is still the retained failed one, a placeholder or
    absent).

    #888 S2 §5.2: nor a provider the frame's source attempt served from the
    prior generation (`retained_providers`): a degradation, a throttled
    partial or a whole-bundle fallback that replaced the failed-walk warning
    with another still publishes the generation the walk never validated."""
    import _cctally_read_model_serving
    if getattr(snap, "hydrating", False) or _tui_snapshot_is_stats_deferral(
            snap):
        return False
    if provider in (getattr(snap, "retained_providers", None) or ()):
        return False
    bundle = getattr(snap, "source_bundle", None)
    if bundle is None or _tui_is_hydrating_source_bundle(bundle):
        return False
    sources = getattr(bundle, "sources", None)
    state = sources.get(provider) if isinstance(sources, Mapping) else None
    if state is None or (
            str(getattr(state, "data_version", "")).startswith("hydrating:")
            and getattr(state, "data", None) is None):
        return False
    failed = _cctally_read_model_serving.FAILED_WARNING.code
    return not any(getattr(w, "code", None) == failed
                   for w in getattr(state, "warnings", ()) or ())


def _make_run_sync_now_locked(*, ref, hub, pinned_now, display_tz_pref_override,
                              runtime_bind=None, discovery_role="holder"):
    """Return a closure that does the snapshot-rebuild + SSE-publish work.

    Caller MUST hold sync_lock around the call. The naming convention
    (``_locked`` suffix) is the contract; threading.Lock has no
    "is_held_by_current_thread" check, so we don't introspect.

    Splitting the locked body out of the public wrapper lets ``/api/sync``
    callers that already hold ``sync_lock`` (e.g. so they can refresh OAuth
    + rebuild snapshot atomically without releasing between steps) reuse
    this body without recursive-acquire / self-deadlock.

    ``runtime_bind`` (#268 M4) is the dashboard's actual bound host; this is a
    DASHBOARD-only factory, so every rebuild here precomputes the envelope's
    doctor / config / update-state onto the snapshot (``precompute_envelope=True``)
    — keeping ``snapshot_to_envelope`` a pure renderer across all SSE clients.

    #278 A2 (§2.1): the ``skip_sync=False`` path DECOUPLES the ingest from the
    build — it runs ``sync_cache`` STANDALONE (with a throttled progress cb),
    then builds the final snapshot with ``skip_sync=True``. Routing the ingest
    through ``_tui_build_snapshot`` instead would be unsafe: that function
    unconditionally ``_perf.reset_thread()``s (corrupting the trace §0 fixes),
    writes dispatch state, and mutates single-writer accelerator caches — so a
    re-entrant partial build from inside its ``sync`` phase would corrupt all
    three. The decoupled final build reads the same post-sync cache and computes
    the same post-sync dispatch signature, so it is byte-identical to today's
    ``_tui_build_snapshot(skip_sync=False)``. The ``skip_sync=True`` path (POST
    /api/settings) stays the single-build path.

    ``discovery_role`` (#789/#863 D12) is the role this owner's accounting
    syncs take through ``discovery_sync``: ``holder`` for a dashboard owner,
    or a callable returning ``holder`` or ``observer`` (the dashboard's lease
    state at each tick). While discovery is engaged (`_discovery_engaged`:
    whenever the mechanism is available, spec D11) the
    frontier plans covered or fallback (`discovery_plan`, spec 5.5/5.8),
    each result is completed before acknowledgement (`discovery_complete`)
    and the covered derived work runs (`discovery_derived_triggers`).
    Otherwise the plan, the syncs and the certificate are today's.

    The closure returns the ``DataSnapshot`` it published (#1196 spec §6.9):
    the reference's frame after the final, deferral or crash publication.

    #1196 spec §6.1: the ingesting tick classifies each provider's terminal
    outcome (failed, validated or neither), holds a failed provider at its
    pre-tick generation in the serving layer, and releases a held provider
    only after a validated walk's normally built frame (two-phase release).
    """
    import _cctally_read_model_serving

    def _build(skip_sync: bool):
        # Resolve _tui_build_snapshot via cctally's namespace so the eager
        # re-export AND ``monkeypatch.setitem(ns, "_tui_build_snapshot", spy)``
        # in tests propagate into this closure body (a bare-name lookup would
        # resolve in this sibling's __dict__ and miss the cctally-side patch).
        #
        # #583 S1 §1.3: one of the TWO builder-span sites. This wrapper is
        # dashboard-local, so `tui --render-once` and `cctally-snapshot-measure`
        # never reach it and take the span at `_tui_build_snapshot`'s standalone
        # boundary instead. The span subtracts any ingest nested inside it.
        tick = _tick_stats.current()
        # #1108 spec §3.2: the owner's retained read-scope evidence lives
        # beside the ingest frontier and is visible only to this lock's builds.
        scope_owner = _tui_codex_scope_owner_of(_locked)
        scope_token = _TUI_CODEX_SCOPE_OWNER.set(scope_owner)
        try:
            if tick is None:
                snapshot = sys.modules["cctally"]._tui_build_snapshot(
                    now_utc=pinned_now, skip_sync=skip_sync,
                    display_tz_pref_override=display_tz_pref_override,
                    precompute_envelope=True, runtime_bind=runtime_bind,
                )
            else:
                with tick.build_span():
                    snapshot = sys.modules["cctally"]._tui_build_snapshot(
                        now_utc=pinned_now, skip_sync=skip_sync,
                        display_tz_pref_override=display_tz_pref_override,
                        precompute_envelope=True, runtime_bind=runtime_bind,
                    )
        finally:
            _TUI_CODEX_SCOPE_OWNER.reset(scope_token)
        # #684: this is the complete dashboard publisher boundary. Schedule
        # snapshot-cache admission only after every builder has finished; a
        # source-local call can run before later builders mutate the estate and
        # then idle dispatch may never revisit that source to submit the dirty
        # generation.
        _cctally()._load_sibling(
            "_lib_snapshot_cache").enforce_snapshot_accelerator_bounds(
                data_version="dashboard-publisher")
        return snapshot

    def _publish_stats_deferral(tick, exc) -> None:
        """Publish the pending deferral frame for ``exc`` (#453, #932).

        The one construction both deferral entry points share: a thrown
        `StatsRebuildDeferred`, and a maintenance-busy open while a detached
        recovery holds maintenance over a held deferral frame. The prior frame
        is kept; only the rebuild-worker aggregate, the explicit attribution,
        the latch, the clock and the saved settings change.
        """
        prev = ref.get()
        # #997 D10: the doctor gather cannot run during the deferral, so
        # refresh only the rebuild-worker aggregate the chip leads with.
        # #932 G1: the pinned clock when there is one, as every pinned build
        # is stamped; a wall-clock stamp would be "newer" than every later
        # pinned frame, and the client's time-order guard would drop them all.
        deferred_now = pinned_now or dt.datetime.now(dt.timezone.utc)
        prev_doctor = getattr(prev, "doctor_payload", None)
        base_doctor = (prev_doctor if isinstance(prev_doctor, dict)
                       else _deferred_doctor_placeholder(deferred_now))
        doctor_payload = {
            **base_doctor,
            "rebuild_worker": _tui_rebuild_worker_value(
                deferred_now,
                fallback=base_doctor.get("rebuild_worker")),
        }
        pending = dataclasses.replace(
            prev,
            doctor_payload=doctor_payload,
            last_sync_error=f"stats-open: {exc}",
            # #932 §4.1: explicit, so a frozen dashboard's settle loop
            # knows this retry deferred again and keeps going.
            sync_failures=(_tui_deferral_attribution(exc),),
            generated_at=deferred_now,
            hydrating=True,
            **_tui_carried_frame_settings(prev, display_tz_pref_override),
        )
        # #1179: a frame a build completed keeps its rows and their own
        # failed reads; one that no build completed holds no rows, so whether
        # they are loading or unread follows the admission.
        pending = dataclasses.replace(pending, **_tui_unbuilt_frame_reads(
            prev, PANEL_READ_IDS
            if _tui_snapshot_rebuild_unadmitted(pending) else ()))
        pending = ref.set(pending)   # #583 S2 §6.2: publish what is held
        tick.mark_degraded()
        _tui_publish_final(tick, hub, pending, publication="degraded")
        return pending

    # #862 Task B: the CPU each provider's last sync of a mode spent, the
    # pacer's reservation for the next one (its flocked body cannot pause).
    ingest_costs: "dict[tuple[str, str], float]" = {}

    # #862 Task B (I8y): each provider's mode in the last tick, the
    # prediction the tick's admission before `sync_lock` books.
    last_modes: "dict[str, str]" = {}

    def _paced_ingest_reserve(provider: str, mode: str) -> None:
        # Inside `sync_lock` this is a consumption report against the
        # tick's admission (`_ingest_prediction`): it never waits. A mode not
        # measured yet in this process (the startup sync, the first
        # certificate walk) reports its cold cost, never nothing (I8z).
        _lib_cpu_pacer.reserve(ingest_costs.get(
            (provider, mode), _lib_cpu_pacer.cold_cost(mode)))

    def _paced_ingest_record(provider: str, mode: str, cpu: float) -> None:
        ingest_costs[(provider, mode)] = max(0.0, cpu)
        last_modes[provider] = mode

    def _ingest_prediction(skip_sync: bool) -> float:
        """The CPU this closure's next ingest is expected to spend under its
        writer flocks: each provider's last measured sync of the mode it ran
        last. A certificate walk (``full``) is scheduled, not predicted: it
        is predicted as ``targeted`` and its in-lock report re-sizes the
        booking when its plan says ``full``. Nothing for a no-ingest build
        (it paces itself)."""
        if skip_sync:
            return 0.0
        total = 0.0
        for provider in ("claude", "codex"):
            mode = last_modes.get(provider)
            if mode in (None, "full"):
                mode = "targeted"
            total += ingest_costs.get((provider, mode), 0.0)
        return total

    def _startup_publication() -> None:
        """#862 §1 F3.10 (Q12): the startup owner's first populated
        publication, before its first refresh ingests anything.

        The required schema open and the 054 owner phase come first: on a
        complete 053 store they apply 054, arm the feed and decide each
        provider's readiness, so the build's serving phase holds the rebuild
        tokens a live publication is recorded under (§5.6). Then one
        no-ingest build over the committed data: each provider's installable
        projection when the build's cut covers it, otherwise its bounded
        cache-only cold build (F1.3), with the cut, provider identity,
        readiness token and dependencies validated as every build validates
        them; a provider genuinely refilled is served its live or
        token-compatible persisted freeze, or is unavailable
        (``source_ingest_contended``). A coherent result is published, both
        providers, Claude's top-level panels and the recomposed
        ``sources.all``, through the normal publisher as its own tick; the
        full refresh, any clear or refill it performs and the first
        projector page all come after it, and it keeps its stamps until
        that refresh's validated publication replaces it. Its CPU is the
        refresh's (it runs inside the refresh's owner unit and lock).
        Anything else (a deferral, a refused or failed store read, an
        error) publishes nothing here: the refresh that follows publishes
        its outcome as it always has."""
        import _cctally_read_model_owner
        # #1101: a live marker prevents a coherent cache-only publication.
        # Leave the one cold transcript fallback to the refresh below.
        db = _cctally()._cctally_db
        marker = db._repair_marker_path(_cctally_core.CACHE_DB_PATH)
        try:
            if marker.exists() and db._repair_marker_is_live(marker)[0]:
                return
        except OSError:
            return  # The refresh owns admission and error reporting.
        _cctally_read_model_owner.owner_phase_step()
        _lib_cpu_pacer.pace()
        tick = _tick_stats.begin_tick()
        try:
            try:
                with _tui_keeping_last_coherent(False):
                    snap = _build(skip_sync=True)
            except (Exception, _cctally().StatsRebuildDeferred):
                return
            if (getattr(snap, "hydrating", False)
                    or not _tui_dashboard_frame_is_coherent(snap)
                    or _tui_snapshot_is_stats_deferral(snap)):
                return
            # #862 R3-E R8: a publishing error is handled as a build error
            # is: nothing of it stays held or published, and the first
            # refresh still runs now, in this tick (it escaped `_locked`
            # before, with the one-shot flag spent: a one-interval slip).
            held = ref.get()
            try:
                snap = ref.set(snap)   # #583 S2 §6.2: publish what is held
                _tui_publish_final(tick, hub, snap)
            except Exception as exc:  # noqa: BLE001 — the refresh follows
                if ref.get() is not held:
                    try:
                        ref.set(held)
                    except Exception:  # noqa: BLE001
                        pass
                _cctally_read_model_owner._diagnostic(
                    "startup-publication", "error", exc=exc)
                return
        finally:
            if not tick.finished:
                tick.mark_degraded()
                tick.finish(
                    published_ns=time.monotonic_ns(),
                    published_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                )

    def _locked(skip_sync: bool, separate_walks: bool = False):
        # #279 S5 F6.3 (gate P1-1): arm the snapshot-cache owner-thread tripwire
        # for whichever thread holds sync_lock for THIS rebuild — the periodic
        # sync thread, or a /api/sync / /api/settings request thread. Overwrite-
        # on-call, so ownership transfers to the current rebuilder; the guards in
        # _lib_snapshot_cache then catch a lock-bypassing foreign-thread mutation.
        _cctally()._load_sibling("_lib_snapshot_cache").mark_owner_thread()
        # #862 §1 F3.10 (Q12): the dashboard arms ``startup_publication`` (a
        # one-shot flag shared by its publishers); the first ingesting tick
        # over a frame that is not yet populated publishes the cache-only
        # build before it refreshes.
        startup = getattr(_locked, "startup_publication", None)
        if not skip_sync and startup and startup[0]:
            startup[0] = False
            if not _tui_dashboard_frame_is_coherent(ref.get()):
                _startup_publication()
        # #583 S1 §1.2: the tick opens here and closes after the final publish,
        # so the progressive, final, deferred and crash publication paths are
        # all inside it. The A1 pre-bind seed is deliberately outside, because
        # it bypasses `_tui_build_snapshot` and writes no dispatch state.
        tick = _tick_stats.begin_tick()
        # #932 F1: the frame held before this tick, which decides whether a
        # maintenance-busy failure below is a recovery still running.
        held = ref.get()
        try:
            if not skip_sync:
                # ── Decoupled ingest + build (§2.1) ─────────────────────────
                import time as _time
                sync_error = None
                sync_refusal = None
                # #583 S2 §6.1: the last SUCCESSFUL validation, read before
                # A2's partial republishes can overwrite the held snapshot.
                # Retain the complete pre-tick object itself. A2 progress
                # publications replace ``ref`` during the walk, so rereading
                # the reference after a dirty recovered family would retain a
                # partial snapshot rather than this last complete one.
                prior_snapshot = ref.get()
                prior_sync_at = prior_snapshot.last_sync_at
                start = _time.monotonic()
                throttle = _A2ThrottleClock(_A2_PARTIAL_THROTTLE_S, start=start)
                cb = _make_a2_progress_cb(
                    ref=ref, hub=hub,
                    build_partial=lambda: _build(skip_sync=True),
                    throttle=throttle, monotonic=_time.monotonic,
                )
                # The tick total and retained phase tree share this exact
                # boundary: store open, frontier validation and provider work
                # are all ingest.  Any synchronous A2 partial builds nest in
                # the span and are subtracted by TickContext.
                _ingest = tick.ingest_span()
                _ingest.__enter__()
                _perf.reset_thread()
                _p_ingest = _perf.phase("ingest")
                _p_ingest.__enter__()
                cache_mod = _cctally()._load_sibling("_cctally_cache")
                frontier_mod = _cctally()._load_sibling("_lib_ingest_frontier")
                app_dir = _cctally_core.APP_DIR
                frontier = getattr(_locked, "_ingest_frontier", None)
                if (
                    frontier is None
                    or frontier.app_dir != app_dir
                ):
                    frontier = frontier_mod.DashboardIngestFrontier(app_dir)
                    _locked._ingest_frontier = frontier

                claude_roots = tuple(
                    _cctally_core._resolve_claude_projects_dirs()
                )
                # #970: native-home recognition (sessions and archive
                # locations), the same roots the walk uses.
                codex_roots = frontier_mod.codex_frontier_roots(
                    _cctally()._codex_home_roots())
                claude_guards = (_cctally_core.CLAUDE_SETTINGS_PATH,)
                try:
                    codex_hooks_mod = _cctally()._load_sibling("_lib_codex_hooks")
                    hook_roots = codex_hooks_mod.codex_hook_roots(
                        _cctally()._codex_home_roots())
                    # config.toml joins the guard set (#719 §2.6a): a
                    # certificate seeded while the handler was enabled must not
                    # survive Codex flipping `enabled = false` under it.
                    codex_guards = codex_hooks_mod.codex_frontier_guard_paths(
                        hook_roots)
                except Exception:
                    codex_hooks_mod = None
                    hook_roots = ()
                    codex_guards = ()

                def _claude_hooks_trusted():
                    try:
                        setup_mod = _cctally()._load_sibling("_cctally_setup")
                        settings = setup_mod._load_claude_settings()
                        hooks = settings.get("hooks", {})
                        return all(
                            any(
                                frontier_mod.is_dashboard_activity_claude_hook_handler(
                                    handler)
                                for group in hooks.get(event, ())
                                if isinstance(group, dict)
                                for handler in group.get("hooks", ())
                            )
                            for event in _cctally().SETUP_HOOK_EVENTS
                        )
                    except Exception:
                        return False

                def _codex_hooks_trusted():
                    # Counting owned handlers proved nothing about whether
                    # Codex would run them (#719). Route through the one
                    # shared kernel, which is fail-closed on every state that
                    # is not `installed_enabled`.
                    if codex_hooks_mod is None:
                        return False
                    return codex_hooks_mod.codex_hook_roots_all_enabled(hook_roots)
                cache_conn = None
                doctor_dependency = None
                publish_prior = False
                accounting_recorded = False
                initial_cache_identity = None
                result_by_provider: dict = {}
                # #1196 spec §6.1: this attempt's running operation (``shared``
                # from the start of cache preparation, then ``claude``,
                # ``codex`` or ``finalize``), each provider's outcome
                # (``failed``, ``validated`` or None) and the sync error of a
                # failure that raised nothing. Reset per recovery attempt.
                attempt = {"active": "shared", "claude": None, "codex": None,
                           "errors": {}}

                def _record_outcome(provider, outcome, error=None):
                    attempt[provider] = outcome
                    if outcome == "failed" and provider not in attempt[
                            "errors"]:
                        attempt["errors"][provider] = (
                            error or _TUI_WALK_STOPPED[provider])

                def _caught_up_outcome(plan):
                    # A frontier certificate proves the store complete; a
                    # debt hold skips the walk without proving anything.
                    return (None if plan.reason == frontier_mod.DEBT_HOLD_REASON
                            else "validated")
                try:
                    # The standalone ingest tree is frozen before the final
                    # _build(skip_sync=True) resets the thread collector. A2
                    # partial builds remain isolated by their own perf state,
                    # so neither they nor the final snapshot can overwrite this
                    # provider attribution.
                    # Dashboard S4's physical identity includes both providers.
                    # They are one recovery plan because quarantine replaces
                    # the shared physical family: corruption in the second leg
                    # must restart the first leg too.
                    with _perf.phase("ingest.store_open"):
                        cache_conn = _cctally().open_cache_db()
                    cutoff = frontier.capture_cutoff()
                    initial_cache_stat = os.stat(_cctally_core.CACHE_DB_PATH)
                    initial_cache_identity = (
                        initial_cache_stat.st_dev,
                        initial_cache_stat.st_ino,
                    )
                    recovery_full = set()
                    plans = {}
                    effective_modes = {}
                    trusted_results = {}
                    result_by_provider = {}
                    committed = set()  # whose targeted pass is committed
                    # #789 spec 5.8: per provider, whether this tick plans
                    # through discovery, and a full walk's report.
                    engaged = {}
                    walk_reports = {}
                    role = (discovery_role() if callable(discovery_role)
                            else discovery_role)

                    def _effective_mode(provider, plan, active_conn):
                        if (
                            frontier_mod._database_identity(active_conn)
                            != initial_cache_identity
                        ):
                            recovery_full.add(provider)
                            return "full"
                        return plan.mode

                    def _plan(provider, active_conn, roots, guards):
                        cache_mod = _cctally()._load_sibling("_cctally_cache")
                        engaged[provider] = (
                            role in ("holder", "observer")
                            and cache_mod._discovery_engaged(
                                active_conn, provider))
                        with _perf.phase(f"ingest.{provider}"):
                            with _perf.phase("frontier") as frontier_phase:
                                if engaged[provider]:
                                    plan = cache_mod.discovery_plan(
                                        frontier, provider, "accounting",
                                        active_conn, role=role,
                                        fallback=lambda: frontier.plan_provider(
                                            provider, active_conn,
                                            roots=roots, guard_paths=guards))
                                else:
                                    plan = frontier.plan_provider(
                                        provider, active_conn, roots=roots,
                                        guard_paths=guards,
                                    )
                                if provider == "codex":
                                    # #789 spec 5.8: a fallback plan
                                    # discards the read-scope memo.
                                    scope_owner = _tui_codex_scope_owner_of(
                                        _locked)
                                    scope_owner.codex_covered = bool(
                                        engaged[provider]
                                        and getattr(plan.discovery,
                                                    "covered", False))
                                    if not scope_owner.codex_covered:
                                        # #789 fix round 1: and the Doctor
                                        # census's listing, at once (the
                                        # census runs once per memo period,
                                        # so it may not see this plan).
                                        scope_owner.codex_census_memo = None
                                # #862 M1 D1: the plan's reason, and for an
                                # unseeded plan why the last seed failed,
                                # so a full plan on an idle tick is a
                                # measured cause. Bounded tokens only: an
                                # exception's text (it may name a path)
                                # is cut to its type.
                                seed_failure = str(
                                    (getattr(frontier, "last_seed_failure",
                                             None) or {}).get(provider)
                                    or "").split(":", 1)[0]
                                frontier_phase.set_meta(
                                    result=plan.mode,
                                    targets=len(plan.paths),
                                    # #789 spec 5.11: a closed reason code,
                                    # never an exception's text.
                                    reason=_tui_discovery_reason_code(
                                        plan.reason),
                                    **({"seed_failure": seed_failure}
                                       if plan.reason == "unseeded"
                                       and seed_failure else {}),
                                )
                        plans[provider] = plan
                        if plan.reason == "certificate_expired":
                            # #862 Task B: the tick that owes the walk may
                            # pause past its budget once, for both
                            # providers and the build that follows; the
                            # grant itself never sleeps.
                            _lib_cpu_pacer.extend_walk_unit()
                        mode = _effective_mode(provider, plan, active_conn)
                        effective_modes[provider] = mode
                        if mode == "full":
                            trusted_results[provider] = (
                                _claude_hooks_trusted()
                                if provider == "claude"
                                else _codex_hooks_trusted()
                            )
                        else:
                            trusted_results[provider] = True
                        return plan, mode

                    def _claude_operation(active_conn):
                        nonlocal publish_prior
                        # This is the first leg of every recovery attempt.  A
                        # failed later leg restarts the whole family here, so no
                        # plan/result from the abandoned inode may leak into the
                        # replacement's certification decision.
                        publish_prior = False
                        recovery_full.clear()
                        plans.clear()
                        effective_modes.clear()
                        trusted_results.clear()
                        result_by_provider.clear()
                        committed.clear()
                        # #1196 spec §6.1 (Codex Q2e): only the terminal
                        # attempt's outcomes count.
                        attempt.update(active="claude", claude=None,
                                       codex=None, errors={})
                        plan, mode = _plan(
                            "claude", active_conn, claude_roots,
                            claude_guards,
                        )
                        if mode == "caught_up":
                            result_by_provider["claude"] = None
                            _record_outcome("claude", _caught_up_outcome(plan))
                            return None
                        # #862 Task B: the sync holds the cache writer flocks
                        # throughout, where the pacer may not sleep, so its
                        # expected CPU is reserved before it.
                        _paced_ingest_reserve("claude", mode)
                        cpu0 = _time.thread_time()
                        with _perf.phase("ingest.claude"), \
                                _tui_walk_report_scope(
                                    "claude", engaged.get("claude")
                                    and mode == "full", walk_reports):
                            result = _discovery_sync(
                                active_conn, "claude", "accounting",
                                role=role,
                                sync_fn=lambda conn, **kw: sync_cache(
                                    conn, **kw),
                                progress=cb,
                                only_paths=(
                                    set(plan.paths)
                                    if mode == "targeted" else None
                                ),
                            ).stats
                        _record_outcome("claude", *_tui_walk_outcome(result))
                        _paced_ingest_record("claude", mode,
                                             _time.thread_time() - cpu0)
                        result_by_provider["claude"] = result
                        return result

                    def _codex_operation(active_conn):
                        attempt["active"] = "codex"
                        plan, mode = _plan(
                            "codex", active_conn, codex_roots,
                            codex_guards,
                        )
                        if mode == "caught_up":
                            result_by_provider["codex"] = None
                            _record_outcome("codex", _caught_up_outcome(plan))
                            # #862 §1 F2.4(d): a caught-up tick skips the
                            # walk that asks for Codex maintenance, so the
                            # requests (dropped while the first build ran,
                            # or throttled) are re-derived here from durable
                            # state: a debt-only store's prune debt (the
                            # hold, reason ``debt_hold``), and a quota
                            # settlement an earlier drain declined for a
                            # transient reason (FIX14 item 1, M-FULL5
                            # finding B: on a dashboard with no Codex
                            # activity no hook settles it). Both ask through
                            # `request_codex_prune_drain_in_order`: the
                            # inventory bootstrap and no drain while the
                            # identity inventory is pending, so the drain's
                            # settlement does not decline
                            # ``inventory_pending``; the drain once it is
                            # ready (or when the read fails). The drain's
                            # spawn throttle bounds the requests. Bounded
                            # too: the hold lasts at most
                            # FRONTIER_DEBT_HOLD_SECONDS after its last full
                            # walk, and that walk requests the drain from
                            # the durable debt.
                            cache_mod = _cctally()._load_sibling(
                                "_cctally_cache")
                            if (plan.reason == frontier_mod.DEBT_HOLD_REASON
                                    or cache_mod
                                    .codex_quota_settlement_owed()):
                                cache_mod.request_codex_prune_drain_in_order(
                                    active_conn)
                            return None
                        result, routed = _codex_pass(
                            active_conn, mode,
                            set(plan.paths) if mode == "targeted" else None)
                        _record_outcome("codex",
                                        *_tui_walk_outcome(result, routed))
                        result_by_provider["codex"] = result
                        return result

                    def _codex_pass(active_conn, mode, only_paths):
                        _paced_ingest_reserve("codex", mode)
                        cpu0 = _time.thread_time()
                        with _perf.phase("ingest.codex"), \
                                _tui_walk_report_scope(
                                    "codex", engaged.get("codex")
                                    and mode == "full",
                                    walk_reports) as walk_report:
                            # #1157 spec §3.2: a bulk walk runs in an exiting
                            # child this thread waits for (or, on an HTTP
                            # request thread, is handed to the owner).
                            routed = _tui_bulk_dispatch(
                                active_conn, "codex-accounting",
                                only_paths=only_paths, args={"role": role},
                                report=walk_report)
                            if routed is not None:
                                result = routed.stats
                            else:
                                result = _discovery_sync(
                                    active_conn, "codex", "accounting",
                                    role=role,
                                    sync_fn=lambda conn, **kw:
                                        sync_codex_cache(conn, **kw),
                                    only_paths=only_paths,
                                ).stats
                        if routed is None:
                            _paced_ingest_record("codex", mode,
                                                 _time.thread_time() - cpu0)
                            # #1157 spec §3.2: an in-process walk's
                            # decode-error skips feed the bulk predicate's
                            # memo, as a child's reply does.
                            import _lib_bulk_predicate
                            _lib_bulk_predicate.remember_decode_errors(result)
                        elif not (routed.handed_off or routed.failed):
                            # The child's actual CPU (`wait4`).
                            _paced_ingest_record("codex", mode, routed.cpu_s)
                        return result, routed

                    def _separate_codex_walk(active_conn):
                        # #1218: this tick's own pass is committed, so what it
                        # owed is not behind this walk. A walk that fails is a
                        # failed Codex walk, as the one it stands in for.
                        if "codex" not in committed:
                            return None
                        plan = frontier.separated_walk_plan(
                            plans["codex"], active_conn)
                        if plan is None:
                            return None
                        attempt["active"] = "codex"
                        with _perf.phase("ingest.codex"), \
                                _perf.phase("frontier") as frontier_phase:
                            frontier_phase.set_meta(
                                result=plan.mode, targets=0,
                                reason=_tui_discovery_reason_code(plan.reason))
                            walk_cutoff = frontier.capture_cutoff()
                            trusted = _codex_hooks_trusted()
                        result, routed = _codex_pass(
                            active_conn, plan.mode, None)
                        outcome, error = _tui_walk_outcome(result, routed)
                        if outcome == "failed":
                            _record_outcome("codex", outcome, error)
                        if frontier_mod.provider_sync_certifiable(
                                plan.mode, result):
                            frontier.seed_provider(
                                "codex", active_conn, roots=codex_roots,
                                guard_paths=codex_guards, trusted=trusted,
                                cutoff=walk_cutoff)
                        # The build resolves its read scope from the tick's
                        # latest walk, as after an expiry walk (#1108).
                        result_by_provider["codex"] = result
                        return result

                    def _finalize_frontier(active_conn):
                        nonlocal publish_prior, accounting_recorded
                        # #1196 spec §6.1 (Codex Q2d): a finalization failure
                        # fails neither provider; each walk keeps its outcome.
                        attempt["active"] = "finalize"
                        # #939 D5: this tick's accounting census and residual,
                        # computed while each provider's mode, plan and result
                        # are known, and reported once the frontier is final.
                        census = {}
                        residuals = {}
                        for provider in ("claude", "codex"):
                            mode = effective_modes[provider]
                            stats = result_by_provider.get(provider)
                            census[provider] = (
                                frontier_mod.accounting_census_complete(
                                    mode, stats,
                                    expected_paths=len(plans[provider].paths)))
                            residuals[provider] = (
                                None if mode == "caught_up"
                                else frontier_mod.accounting_residual(stats))
                        cache_mod = _cctally()._load_sibling("_cctally_cache")
                        for provider, roots, guards in (
                            ("claude", claude_roots, claude_guards),
                            ("codex", codex_roots, codex_guards),
                        ):
                            plan = plans[provider]
                            mode = effective_modes[provider]
                            stats = result_by_provider.get(provider)
                            covered_plan = bool(
                                engaged.get(provider)
                                and getattr(plan.discovery, "covered", False))
                            if (engaged.get(provider)
                                    and provider not in recovery_full):
                                # #789 spec 5.5: completion before
                                # acknowledgement, which also arms the
                                # escalation of an uncertifiable covered
                                # result (F11).
                                cache_mod.discovery_complete(
                                    frontier, provider, "accounting",
                                    active_conn, plan, stats,
                                    walk_report=walk_reports.get(provider))
                                cache_mod.discovery_derived_triggers(
                                    "accounting", provider, plan)
                            certifiable = (
                                frontier_mod.provider_sync_certifiable(
                                    mode, stats)
                            )
                            if not certifiable:
                                if provider in recovery_full:
                                    publish_prior = True
                                continue
                            if covered_plan and mode != "full":
                                # A covered plan's certificate is its ack.
                                continue
                            if mode == "full":
                                seeded = frontier.seed_provider(
                                    provider, active_conn, roots=roots,
                                    guard_paths=guards,
                                    trusted=trusted_results[provider],
                                    cutoff=cutoff,
                                )
                                if provider in recovery_full and not seeded:
                                    publish_prior = True
                            else:
                                frontier.commit_provider(
                                    plan, active_conn, roots=roots,
                                    guard_paths=guards,
                                    trusted=trusted_results[provider],
                                    cutoff=cutoff,
                                )
                                if mode == "targeted":
                                    committed.add(provider)
                        _lib_write_io.observe_accounting_tick(
                            ended_ns=_time.monotonic_ns(),
                            census_complete=all(census.values()),
                            residuals=residuals)
                        accounting_recorded = True
                        return None

                    def _shared_on_corruption(operation):
                        # #1196 review findings 1-2: cache.db is one physical
                        # family, so a corruption in any leg invalidates every
                        # leg's result (a recovery restarts the plan from its
                        # first leg, which resets ``attempt``). A recovery
                        # that is refused, or whose re-open fails, therefore
                        # fails both providers.
                        def run(active_conn):
                            try:
                                return operation(active_conn)
                            except sqlite3.DatabaseError as exc:
                                if _cctally()._is_sqlite_corruption_error(exc):
                                    attempt["active"] = "shared"
                                raise
                        return run

                    operations = tuple(
                        _shared_on_corruption(operation) for operation in (
                            _claude_operation,
                            _codex_operation,
                            _finalize_frontier,
                        ) + ((_separate_codex_walk,)
                             if separate_walks else ()))
                    operation_origins = [
                        "dashboard.refresh.claude_sync",
                        "dashboard.refresh.codex_sync",
                        "dashboard.refresh.frontier_commit",
                    ]
                    if separate_walks:
                        operation_origins.append(
                            "dashboard.refresh.codex_separation")
                    _results, cache_conn = cache_mod._run_cache_plan_with_recovery(
                        cache_conn, operations, origins=operation_origins,
                    )
                    if publish_prior:
                        sync_error = (
                            "sync-cache: replacement cache ingest incomplete; "
                            "retaining the prior snapshot"
                        )
                except Exception as exc:  # noqa: BLE001 — surfaced on the snap
                    # A failed retry after cache-family recovery can escape
                    # before finalization marks ``publish_prior``. Detect the
                    # physical replacement directly and never build/publish
                    # from that only-partially-rehydrated family.
                    if initial_cache_identity is not None:
                        try:
                            current_stat = os.stat(_cctally_core.CACHE_DB_PATH)
                            current_identity = (
                                current_stat.st_dev, current_stat.st_ino,
                            )
                            publish_prior = (
                                publish_prior
                                or current_identity != initial_cache_identity
                            )
                        except OSError:
                            publish_prior = True
                    sync_error = f"sync-cache: {exc}"
                    # #1199 §4.4: the Codex ingest checks its quota projection
                    # against stats.db; its refusal is not cache.db's.
                    refusal, refusal_source = _tui_stats_refusal_fields(exc)
                    if refusal is not None:
                        sync_refusal = SyncFailureAttribution(
                            leg="sync-cache", database="stats",
                            corruption=False, refusal=refusal,
                            refusal_source=refusal_source)
                    elif cache_conn is None and isinstance(
                            exc, cache_mod._LiveCacheRepair):
                        # #1101: the owner proved a live marker before any
                        # walk. Reuse the pre-tick frame, including a cold
                        # repair's single fallback, without admitting that
                        # fallback as coherent for any other refusal.
                        sync_refusal = _TUI_CACHE_REPAIR
                        publish_prior = (
                            not prior_snapshot.hydrating
                            and (_tui_dashboard_frame_is_coherent(prior_snapshot)
                                 or _TUI_CACHE_REPAIR
                                 in prior_snapshot.sync_failures))
                    # #1196 spec §6.1 (Codex Q2): the running operation fails:
                    # ``shared`` (cache preparation) fails both providers,
                    # ``finalize`` neither. A maintenance refusal fails none.
                    for provider in ("claude", "codex"):
                        if (attempt["active"] in ("shared", provider)
                                and not _tui_is_cache_maintenance_refusal(
                                    exc)):
                            attempt[provider] = "failed"
                finally:
                    if cache_conn is not None:
                        if sync_error is None:
                            doctor_dependency = _tui_tick_doctor_dependency(
                                cache_conn)
                        cache_conn.close()
                    if not accounting_recorded:
                        # #939 D5: a tick that never finalized did not cover
                        # its census, so no conversation pass counts after it.
                        _lib_write_io.observe_accounting_tick(
                            ended_ns=_time.monotonic_ns(),
                            census_complete=False, residuals={})
                # #1146 S3 §6.2: the Claude and Codex operations are over,
                # whatever became of them, so the dashboard's Antigravity
                # worker may run one sync beside this rebuild. The number is
                # the one this tick gets in the ring; ticks do not overlap.
                granted = getattr(_locked, "on_ingested", None)
                if granted is not None:
                    granted(_tick_stats.snapshot().tick_seq + 1)
                # #1196 spec §6.1: a failure that raised nothing (a routed
                # child failure, an aborted walk) is a sync error too, set
                # before the projector gate so `owner_tick` is skipped and
                # `last_sync_at` is carried.
                failed_now = tuple(provider for provider in ("claude", "codex")
                                   if attempt[provider] == "failed")
                if sync_error is None and failed_now:
                    sync_error = attempt["errors"][failed_now[0]]
                # Registration: each failed provider is held at its
                # generation in the pre-tick frame (an existing entry stands).
                # A frame still loading (a first ingest's partial, kept
                # through a refused build, #1199) holds no complete one.
                for provider in failed_now:
                    _cctally_read_model_serving.note_walk_failed(
                        provider, prior_snapshot, sync_error=sync_error,
                        prior_sync_at=prior_sync_at,
                        coherent=(
                            _tui_dashboard_frame_is_coherent(prior_snapshot)
                            and not getattr(
                                prior_snapshot, "hydrating", False)))
                # Two-phase release, phase one: the validated providers held
                # by a standing entry are read fresh by the final build.
                release = frozenset(
                    provider for provider in ("claude", "codex")
                    if attempt[provider] == "validated"
                ) & _cctally_read_model_serving.failed_providers()
                _ingest.__exit__(None, None, None)
                _p_ingest.__exit__(None, None, None)
                _perf.stash_last_ingest(
                    _perf.current_root(),
                    generated_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                )
                # #583 S1 §2.2: the ONE place a pending trace-arm request is
                # consumed. After the cache connection closes and immediately
                # before the authoritative build, so a request landing
                # mid-ingest cannot split one ingest across two tracing states,
                # and A2 partial builds never consume it.
                _perf.apply_pending()
                # #862 T7: the read-model projector advances after the ingest
                # and before the build, at this owner thread's authority.
                # #862 T11: not in a tick that already surfaced a sync or
                # store error: its open would meet the same unreadable family
                # and start a second recovery in one tick (one per tick).
                import _cctally_read_model_owner
                # #862 Task B: every writer flock of the ingest is released
                # and its connection closed; the owner tick and the build
                # start from a paced level.
                _lib_cpu_pacer.pace()
                if sync_error is None:
                    _cctally_read_model_owner.owner_tick()
                    _lib_cpu_pacer.pace()
                # #1108 spec §3.2 step 3: this tick's Codex sync stats reach
                # the build below, which uses its whole-walk scope only when
                # that walk discovered every configured root recently enough.
                scope_owner = getattr(_locked, "_codex_read_scope_owner", None)
                if scope_owner is None:
                    scope_owner = _TuiCodexReadScopeOwner()
                    _locked._codex_read_scope_owner = scope_owner
                scope_owner.sync_stats = result_by_provider.get("codex")
                kept = False
                if publish_prior:
                    # #1196 spec §6.1 (Codex Q2g): the prior frame keeps its
                    # precedence and releases nothing. Its status does not
                    # stay (#1199): this tick failed for its own reason. A
                    # deferral does, as its rebuild may still be running.
                    snap = dataclasses.replace(
                        prior_snapshot, last_sync_error=None,
                        sync_failures=(
                            prior_snapshot.sync_failures
                            if _tui_snapshot_is_stats_deferral(prior_snapshot)
                            else ()),
                        **_tui_carried_frame_settings(
                            prior_snapshot, display_tz_pref_override))
                else:
                    # #1196 spec §6.1/§6.6: the release candidates are exempt
                    # from their entries for this build only (never while the
                    # reference's guard runs), and a tick that registered a
                    # failure builds without projecting.
                    exempt = _cctally_read_model_serving.RELEASE_EXEMPT.set(
                        release)
                    walk_failed = _TUI_WALK_FAILED_BUILD.set(bool(failed_now))
                    dependency = _TUI_TICK_DOCTOR_DEPENDENCY.set(
                        doctor_dependency if sync_error is None else None)
                    try:
                        with _tui_keeping_last_coherent(
                                _tui_dashboard_frame_is_coherent(
                                    prior_snapshot)):
                            snap = _build(skip_sync=True)  # hydrating=False
                    except _TuiStoreRefusalPending as pending:
                        # #787 / #861 spec 5.11: the owner resolves the store;
                        # keep the complete pre-tick frame, marked pending.
                        snap = _tui_last_coherent_frame(
                            _tui_frame_to_keep(prior_snapshot, ref.get()),
                            pending,
                            now_utc=(pinned_now
                                     or dt.datetime.now(dt.timezone.utc)))
                        kept = True
                    finally:
                        _TUI_TICK_DOCTOR_DEPENDENCY.reset(dependency)
                        _TUI_WALK_FAILED_BUILD.reset(walk_failed)
                        _cctally_read_model_serving.RELEASE_EXEMPT.reset(exempt)
                    # Phase two: an entry drops only after a normally built
                    # frame read its provider fresh, before `set_final`; on
                    # the kept frame, a deferral or a fallback it stands, and
                    # the guard restores the retained state.
                    if not kept:
                        for provider in sorted(release):
                            if _tui_frame_releases(snap, provider):
                                _cctally_read_model_serving.note_walk_validated(
                                    provider)
                if sync_refusal is _TUI_CACHE_REPAIR and not snap.hydrating:
                    kept = True
                    snap = _tui_repair_frame(
                        snap, pinned_now or dt.datetime.now(dt.timezone.utc),
                        display_tz_pref_override)
                if sync_error is not None:
                    # Thread the standalone sync error into last_sync_error, sync
                    # error FIRST (mirrors the internal path where the `sync`
                    # phase's error is errors[0]) so the surface is unchanged.
                    existing = snap.last_sync_error
                    merged = (sync_error if not existing
                              else f"{sync_error}; {existing}")
                    snap = dataclasses.replace(snap, last_sync_error=merged)
                    if sync_refusal is not None:
                        # The retained prior frame may carry it already.
                        snap = dataclasses.replace(snap, sync_failures=(
                            sync_refusal, *(
                                item for item in snap.sync_failures
                                if item != sync_refusal)))
                # #583 S2 §6.1: `last_sync_at` means "last SUCCESSFUL
                # validation", and `_tui_build_snapshot` stamps it
                # unconditionally. A build that recorded any failure carries
                # the prior successful value forward instead of reporting
                # itself as freshly synced.
                if snap.last_sync_error:
                    snap = dataclasses.replace(snap, last_sync_at=prior_sync_at)
                # #583 S2 §6.2 publication point 4: publish what the reference
                # holds, so a request accepted during the build is not erased.
                # `set_final` also clears `rebuilding` in the same acquisition,
                # so this ONE frame reports the rebuild finished; the loop's
                # trailing `mark_rebuilding(False)` then finds no transition and
                # publishes nothing. That is what keeps an automatic tick at two
                # frames instead of three, PLUS one per A2 progress publish that
                # cleared the throttle above — several on a cold first-run
                # ingest, none on a warm one.
                snap = ref.set_final(snap)
                if kept:
                    tick.mark_degraded()
                    _tui_publish_final(tick, hub, snap, publication="degraded")
                else:
                    _tui_publish_final(tick, hub, snap)
                return snap
            # ── skip_sync=True: single-build path (POST /api/settings) ──────
            _perf.apply_pending()   # §2.2: the no-ingest build's arm boundary
            kept = False
            try:
                with _tui_keeping_last_coherent(
                        _tui_dashboard_frame_is_coherent(held)):
                    snap = _tui_build_without_next_tick(
                        lambda: _build(skip_sync=True))
            except _TuiStoreRefusalPending as pending:
                # #787 / #861 spec 5.11, as on the ingesting path above.
                snap = _tui_last_coherent_frame(
                    held, pending,
                    now_utc=pinned_now or dt.datetime.now(dt.timezone.utc))
                kept = True
            # Mirror the startup override: suppress the monotonic sync stamp so
            # the envelope keeps emitting sync_age_s=None and the client keeps
            # rendering "sync paused" after the user hits r / clicks the sync
            # chip. #278 §1.4.1: force the hydration latch clear (default False
            # from _tui_build_snapshot, restated here since this is a replace()
            # clone site).
            #
            # #932 §4.2: except on an explicit stats deferral (a heal deferral
            # the builder RETURNED as a frame) or a data-less frame kept
            # through a refused stats read (#1199), whose latch must hold
            # until a build that can read stats.db replaces it.
            awaiting = _tui_snapshot_awaits_stats(snap)
            # #1179: a kept frame whose wait ends here will not be filled, so
            # its reads failed.
            unread = (_tui_unbuilt_frame_reads(snap, PANEL_READ_IDS)
                      if kept and snap.hydrating and not awaiting else {})
            snap = dataclasses.replace(
                snap, last_sync_at=None, hydrating=awaiting, **unread)
            # Terminal for this branch too, for the same reason: POST
            # /api/settings brackets its rebuild with the same flag pair.
            snap = ref.set_final(snap)
            if kept:
                tick.mark_degraded()
                _tui_publish_final(tick, hub, snap, publication="degraded")
            else:
                _tui_publish_final(tick, hub, snap)
            return snap
        except _cctally().StatsRebuildDeferred as exc:
            # #453: the first periodic tick runs before HTTP bind. Preserve the
            # initial hydrating/degraded frame while the dedicated replay owns
            # stats maintenance; a generic crash frame would clear the latch
            # before any client could observe it. The loop retries normally on
            # its next cadence and publishes a full frame after convergence.
            #
            # #496 S3: the two deferral classes must NOT flatten here. A wrong
            # EPOCH is a readable index (`corruption=False`); a deferred heal is
            # an index that could not be read, and reporting that as
            # non-corruption makes the envelope name the wrong fault.
            return _publish_stats_deferral(tick, exc)
        except Exception as exc:
            # #932 F1: a detached recovery holds maintenance EXCLUSIVE for its
            # whole rebuild, so a retry over a held deferral frame times out
            # with a plain maintenance-busy error. While that recovery runs it
            # is the same deferral, not a crash: a crash frame would end a
            # frozen dashboard's settle loop for good. Over any other held
            # frame, or with no recovery running, the crash path below is
            # unchanged.
            recovery = None
            if (isinstance(exc, _cctally().StatsDbMaintenanceError)
                    and _tui_snapshot_is_stats_deferral(held)):
                recovery = _cctally().active_stats_recovery_deferral()
            if recovery is not None:
                return _publish_stats_deferral(tick, recovery)
            prev = ref.get()
            # #932 §4.2: a crash after a deferral must not keep the hydrating
            # BOOTSTRAP bundle, or the cleared latch below still leaves the
            # client in loading skeletons forever. `None` serializes as
            # unavailable with a warning; a genuine prior bundle is kept.
            prev_bundle = getattr(prev, "source_bundle", None)
            # #1199 §4.6: maintenance is typed, with the lock as its only
            # proof, and does not end the wait of a data-less frame a refused
            # read left: that frame stays loading, and a frozen dashboard's
            # settle loop goes on.
            failures = ()
            awaiting = False
            if isinstance(exc, _cctally().StatsDbMaintenanceError):
                refusal, refusal_source = _tui_stats_refusal_fields(exc)
                failures = (SyncFailureAttribution(
                    leg="stats-open", database="stats", corruption=False,
                    refusal=refusal, refusal_source=refusal_source),)
                awaiting = (_tui_snapshot_awaits_stats(prev)
                            and not _tui_snapshot_is_stats_deferral(prev))
            bootstrap_ends = (
                _tui_is_hydrating_source_bundle(prev_bundle) and not awaiting)
            crashed = dataclasses.replace(
                prev,
                source_bundle=None if bootstrap_ends else prev_bundle,
                # #1179: no build completed this frame, so its empty panels
                # are unread; any other frame keeps its own rows' failures.
                panel_read_failures=(
                    PANEL_READ_IDS if bootstrap_ends
                    else getattr(prev, "panel_read_failures", ())),
                last_sync_error=f"sync crashed: {exc}",
                # The new crash supersedes the prior typed leg failures. Keeping
                # them would let a stale stats attribution win this unrelated
                # failure in the privacy-safe envelope classifier.
                sync_failures=failures,
                # #932 G1: the pinned clock when there is one (see
                # `_publish_stats_deferral`).
                generated_at=pinned_now or dt.datetime.now(dt.timezone.utc),
                # #278 §1.4.1: a crash-carry snapshot is stable (not mid-
                # assembly); clear the latch even if ``prev`` was a hydrating
                # seed/partial, so the client doesn't stay stuck in skeletons.
                hydrating=awaiting,
                **_tui_carried_frame_settings(prev, display_tz_pref_override),
            )
            crashed = ref.set(crashed)   # #583 S2 §6.2: publish what is held
            tick.mark_degraded()
            _tui_publish_final(tick, hub, crashed, publication="degraded")
            return crashed
        finally:
            # A tick always closes. Every publication path above finishes it,
            # and `finish` is idempotent, so this only catches an escape none
            # of them handled — a BaseException such as KeyboardInterrupt.
            if not tick.finished:
                tick.mark_degraded()
                tick.finish(
                    published_ns=time.monotonic_ns(),
                    published_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                )
    _locked._ingest_prediction = _ingest_prediction
    return _locked


def _make_run_sync_now(*, sync_lock, ref, hub, pinned_now,
                       display_tz_pref_override, runtime_bind=None,
                       discovery_role="holder"):
    """Return a closure that acquires sync_lock then runs the locked variant.

    Used by the periodic background thread and by anything else that needs
    full lifecycle (acquire-do-release) in one call. ``/api/sync`` paths
    that compose multiple lock-protected steps should use the locked variant
    directly instead of nesting ``with sync_lock:`` (re-entrant acquire on
    a non-recursive ``threading.Lock`` self-deadlocks).
    """
    locked = _make_run_sync_now_locked(
        ref=ref, hub=hub, pinned_now=pinned_now,
        display_tz_pref_override=display_tz_pref_override,
        runtime_bind=runtime_bind,
        discovery_role=discovery_role,
    )

    def _public(skip_sync: bool, separate_walks: bool = True):
        # ``separate_walks`` (#1218): the periodic refresh may add an early
        # Codex walk; a request that runs this wrapper may not.
        # #862 Task B (Codex Q2, I8y): the tick queues in the owner class
        # BEFORE it takes sync_lock, booking its expected ingest; holding the
        # lock is a store scope, where its reservations are consumption
        # reports against that booking and nothing waits.
        _lib_cpu_pacer.admit_owner(
            locked._ingest_prediction(skip_sync), "refresh")
        with sync_lock, _lib_cpu_pacer.store_scope():
            # #1196 spec §6.9: the frame the locked body published.
            return locked(skip_sync, separate_walks=separate_walks)
    # Dashboard diagnostics need the frontier retained by the periodic public
    # wrapper. The independently-created manual locked closure owns a different
    # frontier, so exposing this exact owner avoids reporting an idle zero.
    _public._locked_owner = locked
    return _public



def cmd_tui(args: argparse.Namespace) -> int:
    """Launch the live TUI dashboard. See docs/commands/tui.md.

    Live-path state machine:
      1. Resolve `now_utc` (honor --as-of).
      2. Build RuntimeState from args (honors NO_COLOR + --no-color).
      3. If --render-once: defer to `_tui_render_once` and return.
      4. Build theme, construct Console(theme, no_color=...).
      5. Refuse if terminal width < 80 columns.
      6. Build initial snapshot (skip_sync=True, non-blocking).
      7. Wrap in _SnapshotRef.
      8. Start _TuiSyncThread unless --no-sync.
      9. rich.live.Live with alternate screen, auto_refresh=False.
     10. TuiKeyReader (raw mode, cbreak).
     11. SIGINT → should_exit flag (no raising into Live).
         SIGWINCH → no-op (next tick picks up console.size).
     12. On every tick: read key → mutate runtime → live.update().
         On no key: natural tick redraw.
     13. Finally: stop sync thread.
    """
    try:
        import rich  # noqa: F401
    except ImportError:
        print(TUI_RICH_MISSING_MSG, file=sys.stderr)
        return 1

    # --- 1. Resolve now ----------------------------------------------------
    now_utc = _resolve_forecast_now(getattr(args, "as_of", None))

    # --- 2a. Resolve display tz via the unified --tz / config.display.tz.
    # RuntimeState.tz keeps the legacy token shape for any string-keyed
    # call sites; F4 moved _tui_format_started to consume display_tz
    # (ZoneInfo | None) directly so non-"local" values now localize
    # correctly instead of falling back to UTC. Normalize args.tz back to
    # a token shape: None -> "local"; Etc/UTC -> "utc"; explicit IANA ->
    # the verbatim IANA name.
    config = load_config()
    # Capture the raw `--tz` flag BEFORE resolution rewrites args.tz, so
    # `_tui_build_snapshot` can apply the same persisted-config override
    # that `cmd_dashboard` uses (parallel to lines 24927-24936). Without
    # this, panels that precompute labels at snapshot-build time (trend,
    # weekly-history) render the persisted `config.display.tz` instead of
    # honoring the explicit per-call `--tz` override.
    raw_tz_flag = getattr(args, "tz", None)
    if raw_tz_flag is not None and str(raw_tz_flag).strip() != "":
        try:
            display_tz_pref_override = normalize_display_tz_value(raw_tz_flag)
        except ValueError:
            display_tz_pref_override = None
    else:
        display_tz_pref_override = None
    tz_obj = resolve_display_tz(args, config)
    args._resolved_tz = tz_obj
    if tz_obj is None:
        args.tz = "local"
    elif tz_obj.key == "Etc/UTC":
        args.tz = "utc"
    else:
        args.tz = tz_obj.key
    # Stash the override on `args` so `_tui_render_once` (the dev path)
    # can pick it up uniformly without a separate kwarg.
    args._display_tz_pref_override = display_tz_pref_override

    # --- 2. Runtime state --------------------------------------------------
    runtime = RuntimeState.initial(args)

    # --- 3. Dev path: one-shot render -------------------------------------
    if getattr(args, "render_once", False):
        return _tui_render_once(args, runtime, now_utc=now_utc)

    # --- 3b. Require an interactive terminal ------------------------------
    # Live mode drives alt-screen via rich.live.Live(screen=True) and reads
    # keys from stdin in cbreak mode. Without a TTY on both ends, there is
    # no quit path short of SIGINT and Live's escape sequences are
    # meaningless. Refuse fast so cron/CI invocations fail instead of
    # wedging. `--render-once` (above) is the scriptable alternative.
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print(
            "tui: requires an interactive terminal "
            "(stdin and stdout must be TTYs). "
            "For scripted use, try `report`, `forecast`, or "
            "`tui --render-once --snapshot-module PATH`.",
            file=sys.stderr,
        )
        return 2

    # --- 4. Theme ----------------------------------------------------------
    # Drift guard moved to module scope (see _TUI_THEME_KEYS) and to
    # _tui_build_theme itself, so both axes fire at import time / theme
    # construction rather than on subcommand invocation.
    theme = _tui_build_theme()

    # --- 5. Console + width refuse ----------------------------------------
    from rich.console import Console
    from rich.live import Live
    console = Console(theme=theme, no_color=not runtime.color_enabled)
    width = console.size.width
    if _tui_width_bucket(width) == "refuse":
        print(
            f"tui: terminal too narrow, need >=80 cols (got {width})",
            file=sys.stderr,
        )
        return 1

    # --- 6. Initial snapshot ----------------------------------------------
    initial_snap = _tui_first_snapshot(now_utc, display_tz_pref_override)

    # --- 7. Shared ref -----------------------------------------------------
    ref = _SnapshotRef(initial_snap)

    # --- 11. Signal handlers ----------------------------------------------
    # Install signal handlers BEFORE sync.start() so a SIGINT during
    # thread startup is caught by our flag-setter rather than the default
    # handler (which would unwind past the finally block that calls
    # sync.stop(), leaking a daemon thread). See Task 26 review I3.
    import signal
    import time as _time
    should_exit = {"flag": False}

    def _on_sigint(_signum, _frame):
        should_exit["flag"] = True

    prev_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, _on_sigint)
    prev_sigwinch = None
    if hasattr(signal, "SIGWINCH"):
        # No-op — Live's next tick reads console.size fresh.
        prev_sigwinch = signal.getsignal(signal.SIGWINCH)
        signal.signal(signal.SIGWINCH, lambda *_: None)
    # SIGCONT (resume from Ctrl-Z): same idea — just let next tick redraw.
    prev_sigcont = None
    if hasattr(signal, "SIGCONT"):
        prev_sigcont = signal.getsignal(signal.SIGCONT)
        signal.signal(signal.SIGCONT, lambda *_: None)

    # --- 8. Sync thread ----------------------------------------------------
    # Always start the rebuild thread — even under --no-sync we need
    # periodic refreshes so countdowns, "synced Xs ago", and external DB
    # writes keep the dashboard live. The thread's own skip_sync flag
    # gates the JSONL ingest pass; the rebuild itself is always cheap
    # (SQLite SELECTs only, no JSONL scan when skip_sync=True).
    # Only pin the sync thread's clock when a clock override was actually
    # supplied — either via --as-of (CLI) or CCTALLY_AS_OF (env). Without
    # one of those, `now_utc` is just "now captured once at startup";
    # feeding that to the sync thread would freeze every subsequent
    # rebuild on that instant. Mirroring the same check that
    # _resolve_forecast_now() performed above keeps the hidden test hook
    # consistent across the first frame and every subsequent tick.
    pinned_now = now_utc if (
        getattr(args, "as_of", None) or os.environ.get("CCTALLY_AS_OF")
    ) else None
    sync = _TuiSyncThread(
        ref, float(args.sync_interval),
        skip_sync=bool(getattr(args, "no_sync", False)),
        now_utc=pinned_now,
        display_tz_pref_override=display_tz_pref_override,
    )
    sync.start()

    # --- 10. Render closure -----------------------------------------------
    from rich.console import Group
    def render():
        snap = ref.get()
        w = console.size.width
        h = console.size.height
        bucket = _tui_width_bucket(w)
        # Build the help Panel once per render so both variants can receive
        # it via the body-region-swap overlay path (Fallback A). When
        # show_help is False, help_panel stays None and the variants render
        # the normal 2x2 / hero layout.
        help_panel = _tui_render_help(w, h) if runtime.show_help else None
        modal_panel = (_tui_render_modal(snap, runtime, w, h)
                       if runtime.modal_kind else None)
        # v2: modal wins when both would show. Spec §4.7.
        overlay = modal_panel or help_panel
        if runtime.variant == "expressive":
            frame = _tui_render_variant_b(
                snap, runtime, w, h, bucket, overlay_panel=overlay,
            )
        else:
            frame = _tui_render_variant_a(
                snap, runtime, w, h, bucket, overlay_panel=overlay,
            )
        # Toast handling: expire when clock passes expiry; else stack below
        # the frame via ``rich.console.Group`` (the rich-native stacking
        # primitive required by constraint #4).
        if runtime.toast is not None:
            msg, expiry = runtime.toast
            if _time.monotonic() < expiry:
                toast_frame = _tui_render_toast(msg, w)
                return Group(frame, toast_frame)
            runtime.toast = None
        return frame

    # --- 12. Main loop ----------------------------------------------------
    reader = TuiKeyReader()
    try:
        with reader, Live(
            render(), console=console, screen=True,
            auto_refresh=False, transient=False,
        ) as live:
            while not should_exit["flag"] and not sync.data_dir_lost:
                key = reader.read(timeout=float(args.refresh))
                if key is not None:
                    redraw, quit_ = _tui_handle_key(key, runtime, ref)
                    if quit_:
                        break
                    if redraw:
                        live.update(render(), refresh=True)
                        continue
                # No key (or key with no redraw) — natural tick redraw.
                live.update(render(), refresh=True)
    finally:
        # --- 13. Teardown -------------------------------------------------
        if sync is not None:
            sync.stop()
        # Restore previous signal handlers.
        try:
            signal.signal(signal.SIGINT, prev_sigint)
        except Exception:
            pass
        if hasattr(signal, "SIGWINCH") and prev_sigwinch is not None:
            try:
                signal.signal(signal.SIGWINCH, prev_sigwinch)
            except Exception:
                pass
        if hasattr(signal, "SIGCONT") and prev_sigcont is not None:
            try:
                signal.signal(signal.SIGCONT, prev_sigcont)
            except Exception:
                pass
    if sync.data_dir_lost:
        raise _lib_data_dir.DataDirLost(sync.data_dir_lost)
    return 0


def _tui_render_once(
    args: argparse.Namespace,
    runtime: "RuntimeState",
    *,
    now_utc: dt.datetime | None = None,
) -> int:
    """Dev-only: render one frame and emit plain text to stdout.

    Used by fixture goldens (later Tasks 28-29). Honors:
      --snapshot-module (load SNAPSHOT from a Python module for deterministic data)
      --force-size WxH  (default 120x36 if unset / malformed)

    Does NOT check the width-refuse bucket — --render-once is a dev path
    expected to work at any size so authors can capture narrow-width goldens.
    Returns 0 on success, 2 on malformed --force-size.
    """
    now_utc = now_utc or _resolve_forecast_now(getattr(args, "as_of", None))

    # --- Parse --force-size -----------------------------------------------
    force_size = getattr(args, "force_size", None)
    w, h = 120, 36
    if force_size:
        parts = force_size.lower().split("x", 1)
        if len(parts) != 2:
            print(
                f"tui: --force-size must be WxH (got {force_size!r})",
                file=sys.stderr,
            )
            return 2
        try:
            w = int(parts[0])
            h = int(parts[1])
        except ValueError:
            print(
                f"tui: --force-size W/H must be integers (got {force_size!r})",
                file=sys.stderr,
            )
            return 2
        if w <= 0 or h <= 0:
            print(
                f"tui: --force-size W/H must be positive (got {force_size!r})",
                file=sys.stderr,
            )
            return 2

    # --- Load snapshot ----------------------------------------------------
    snapshot_module = getattr(args, "snapshot_module", None)
    snap: DataSnapshot
    if snapshot_module:
        try:
            import importlib
            import importlib.util
            if snapshot_module.endswith(".py") or "/" in snapshot_module:
                # Treat as file path.
                spec = importlib.util.spec_from_file_location(
                    "_tui_snapshot_fixture", snapshot_module
                )
                if spec is None or spec.loader is None:
                    raise ImportError(f"cannot load {snapshot_module}")
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
            else:
                mod = importlib.import_module(snapshot_module)
            snap = getattr(mod, "SNAPSHOT")
            # v2 dev-only: snapshot modules may export a dict of RuntimeState
            # field overrides. Lets fixture goldens exercise sort/filter/search/
            # modal states without adding CLI flags. Spec §5.5.
            overrides = getattr(mod, "RUNTIME_OVERRIDES", None)
            if isinstance(overrides, dict):
                _ALLOWED_OVERRIDES = {
                    "sort_key", "filter_term", "search_term",
                    "search_matches", "search_index",
                    "modal_kind", "modal_scroll", "modal_snap_pending",
                    "focus_index", "session_scroll",
                    "input_mode", "input_buffer",
                    "session_detail_override",
                }
                for k, v in overrides.items():
                    if k in _ALLOWED_OVERRIDES:
                        setattr(runtime, k, v)
        except FileNotFoundError as exc:
            print(f"tui: snapshot module not found: {exc}", file=sys.stderr)
            return 2
        except (ImportError, AttributeError) as exc:
            print(
                f"tui: failed to load snapshot from {snapshot_module!r}: {exc}",
                file=sys.stderr,
            )
            return 2
    else:
        snap = _tui_first_snapshot(
            now_utc, getattr(args, "_display_tz_pref_override", None))
        # #276 perf: flush the snapshot phase tree to stderr when tracing is on
        # (the rendered frame still goes to stdout only). No-op when off.
        if _perf.enabled():
            _perf.flush_stderr(_perf.current_root())

    # --- Render -----------------------------------------------------------
    # Drift guards run at module import + inside _tui_build_theme itself,
    # so the explicit inline check has been removed.
    theme = _tui_build_theme()
    import io
    from rich.console import Console
    # file=StringIO() so console.print() writes into the recording buffer only
    # (not twice to stdout). export_text() then emits the clean captured copy.
    console = Console(
        theme=theme,
        record=True,
        width=w,
        height=h,
        no_color=not runtime.color_enabled,
        force_terminal=True,
        file=io.StringIO(),
    )
    bucket = _tui_width_bucket(w)
    help_panel = _tui_render_help(w, h) if runtime.show_help else None
    modal_panel = (_tui_render_modal(snap, runtime, w, h)
                   if runtime.modal_kind else None)
    # v2: modal wins when both would show. Spec §4.7.
    overlay = modal_panel or help_panel
    if runtime.variant == "expressive":
        frame = _tui_render_variant_b(snap, runtime, w, h, bucket, overlay_panel=overlay)
    else:
        frame = _tui_render_variant_a(snap, runtime, w, h, bucket, overlay_panel=overlay)
    # Layout fills the requested render height with blank rows if the
    # natural content is shorter, and truncates if taller. Use the
    # ``_tui_natural_height`` stashed by the variant renderers so the
    # recorded frame matches the pre-refactor row count (only trailing
    # whitespace on individual lines is expected to drift; line count
    # stays identical). Live mode ignores this and renders at terminal
    # height, which is the desired TUI fill behavior.
    render_h = getattr(frame, "_tui_natural_height", h) or h
    console.print(frame, height=render_h)
    # Default behavior: plain text (matches existing fixture-golden
    # expectations). FORCE_COLOR=1 opts in to ANSI escapes — used by the
    # README screenshot pipeline so freeze can render the TUI as a
    # colored SVG. Goldens never set FORCE_COLOR, so this is byte-safe
    # for the existing harness.
    include_styles = os.environ.get("FORCE_COLOR") == "1"
    sys.stdout.write(console.export_text(styles=include_styles))
    return 0
