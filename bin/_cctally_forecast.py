"""Forecast + Budget + Report command family.

Holds `cmd_report`, `cmd_forecast`, `cmd_budget`, the forecast core cluster
(window resolvers, ForecastInputs/ForecastOutput/BudgetRow, _compute_forecast,
the forecast render helpers), and the 10 budget render/snapshot helpers.

Honest *name* imports are KERNEL-ONLY (_cctally_core) + stdlib. Every library
kernel + sibling helper this module needs (build_forecast_view, build_trend_view,
compute_budget_status, project_linear, _build_{forecast,report,budget}_snapshot,
_share_*, format_display_dt, resolve_display_tz, get_recent_weeks,
_reconcile_budget_on_config_write, ...) is reached via the call-time _cctally()
accessor so test monkeypatches through cctally's namespace are preserved (§2).

The budget WRITE-PATH cluster (insert_budget_milestone,
_reconcile_budget_milestones_on_set, _reconcile_budget_on_config_write) lives in
_cctally_milestones.py (re-exported on the cctally ns), and the WeekRef JOIN
cluster (get_recent_weeks, _apply_reset_events_to_weekrefs,
_get_canonical_boundary_for_date) lives in _cctally_weekrefs.py (re-exported on
the cctally ns); both are reached via c.

_iso_z is honest-imported from the canonical _lib_json_envelope (#279 S6 W4);
the former intra-module dt-only copy collapsed onto it, and bin/cctally binds
that single canonical (the old dashboard-then-forecast double-bind is gone).
_lib_diff_kernel + _cctally_five_hour reach it unchanged via the cctally ns.

Spec: docs/superpowers/specs/2026-05-31-extract-forecast-budget-cmd-design.md
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import json
import math
import os
import sqlite3
import sys
from dataclasses import dataclass, replace

from _cctally_core import (
    WEEKDAY_MAP, _command_as_of, _normalize_week_boundary_dt,
    compute_week_bounds, eprint, get_week_start_name, make_week_ref,
    now_utc_iso, open_db, parse_iso_datetime,
)
# Non-kernel _cctally_core re-exports used by the moved code. Verified NOT
# ns-patched (§5.A gate); honest-import permitted (the §8.1b gate allows any
# _cctally_core import; neither is in KERNEL_SYMBOLS or PROMOTED_GLOBALS, so the
# kernel-invariant tests are unaffected). _BudgetConfigError is an exception
# class — honest-import avoids the except-over-accessor foot-gun
# (gotcha_except_over_callable_shim_typeerrors).
from _cctally_core import (
    _BudgetConfigError, _get_budget_config,
    BUDGET_PERIODS as _CCTALLY_BUDGET_PERIODS,
)
# #836: the decorated Current Week's owner and cycle identity read the reset
# chokepoint and the held-column guard directly; neither is ns-patched.
from _cctally_core import (
    _canonicalize_optional_iso, _latest_reset_event_for_end,
    weekly_held_exclusion,
)

import importlib.util as _ilu


def _ensure_sibling_loaded(name: str) -> None:
    """Register a NON-eager-loaded ``_lib_*`` sibling in ``sys.modules``.

    ``_lib_forecast`` (#279 S4 F2) is a NEW consumer-only sibling —
    deliberately kept out of ``bin/cctally``'s eager-load block so
    ``bin/cctally`` stays byte-untouched (spec §2 re-export continuity).
    Under the ``SourceFileLoader`` harness path (``bin/`` absent from
    ``sys.path``) a bare ``from _lib_forecast import`` would miss, so this
    pre-registers the sibling ``__file__``-relative when it is not already
    importable (mirrors ``_cctally_cache._load_lib``). The honest import
    that follows is a ``sys.modules`` hit in every load context.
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
    ForecastInputs, BudgetRow, ForecastOutput, _compute_forecast,
    ForecastConfidenceAssessment, ForecastConfidenceCause,
    assess_forecast_confidence, corrected_percent_interval,
    corrected_percent_point, select_projection_basis, ProjectionBasis,
    SelectedProjection, dollars_per_percent_source_label,
)

# #279 S6 W4: the canonical None-safe UTC-Z serializer. forecast's former local
# _iso_z (dt-only, no None guard) collapses to this single definition; the union
# behavior is exactly the canonical (forecast gains a None guard it never
# exercises). doctor's _iso_z deliberately keeps its own divergent copy.
_ensure_sibling_loaded("_lib_json_envelope")
from _lib_json_envelope import _iso_z
from _lib_five_hour import latest_five_hour_reading

# #620 S1 D11: the one affordance shape every warning state renders.
_ensure_sibling_loaded("_lib_alert_scope")
import _lib_alert_scope
import _cctally_store_access as _store_access


def _cctally():
    """Resolve the current `cctally` module at call-time (§2)."""
    return sys.modules["cctally"]


# ``ForecastInputs`` / ``BudgetRow`` / ``ForecastOutput`` / ``_compute_forecast``
# now live in ``bin/_lib_forecast.py`` (#279 S4 F2); honest-imported at module
# top so the ``bin/cctally`` re-exports and this module's own callers resolve
# them unchanged.


def _resolve_forecast_now(as_of: str | None) -> dt.datetime:
    """Return `now` as a UTC-aware datetime, honoring --as-of for tests.

    When ``--as-of`` is omitted, delegates to ``_command_as_of()`` so the
    CCTALLY_AS_OF env var (the canonical testing hook shared with weekly,
    cache-report, codex-weekly, and project) is also honored. Wall-clock
    behavior is preserved when neither mechanism is set.
    """
    if as_of:
        return parse_iso_datetime(as_of, "--as-of").astimezone(dt.timezone.utc)
    return _command_as_of()


def _shape_week_samples(rows, *, include_held: bool,
                        include_account: bool = False,
                        include_journal_id: bool = False) -> list:
    """Turn snapshot rows into the sample tuples `_fetch_current_week_snapshots`
    returns. Both of that function's row-fetch legs go through here so the two
    cannot drift on the tuple width.

    `rows` are `(captured_at_utc, weekly_percent, five_hour_percent,
    weekly_observation_held[, account_key][, journal_id])`. The held flag is
    appended only for a held-inclusive read, the account only for an explicit
    identity read, and the row's `journal_id` (#1018 twin spec 5.3: the
    displayed row's originating observation) only when asked for, after
    every other field. Existing consumers keep the historical three- or
    four-field shape.
    """
    out = []
    for row in rows:
        sample = (
            parse_iso_datetime(row[0], "captured_at_utc"),
            float(row[1]),
            float(row[2]) if row[2] is not None else None,
        )
        if include_held:
            sample = sample + (int(row[3] or 0),)
        if include_account:
            sample = sample + (row[4],)
        if include_journal_id:
            sample = sample + (row[5 if include_account else 4],)
        out.append(sample)
    return out


def _week_rows_by_capture(cursor, *, by_id: bool) -> list:
    """One week's sample rows in capture order: ``captured_at_utc`` ascending,
    then ``id`` when ``by_id`` (the row's trailing column, which this strips).

    #901 Amendment 19 T1 (spec I1): the reader returns every row of the week
    anyway, so ordering them here costs no structure beyond its own result,
    where ``ORDER BY captured_at_utc`` sorted the whole week through a temp
    b-tree — and one subscription week is not a bound. ``list.sort`` is stable
    over the same scan SQLite's in-memory sorter consumed, so rows tied on one
    capture instant keep the order they had.
    """
    rows = cursor.fetchall()
    if by_id:
        rows.sort(key=lambda row: (row[0], row[-1]))
        return [row[:-1] for row in rows]
    rows.sort(key=lambda row: row[0])
    return rows


def _fetch_current_week_snapshots(conn: sqlite3.Connection, now_utc: dt.datetime,
                                  *, account_key: "str | None" = None,
                                  include_held: bool = False,
                                  include_account: bool = False,
                                  include_scope: bool = False,
                                  include_journal_id: bool = False):
    """Return (week_start_at, week_end_at, list[(captured_at, percent, five_hr)])
    for the subscription week containing `now_utc`, or None if no snapshot
    exists for the current week.

    ``account_key`` (#341, spec §6 rev-4 `*`-anchor): scopes the snapshot window
    to ONE account's `weekly_usage_snapshots` rows so a `*`-scoped
    subscription-week writer (vendor budget ladder / vendor-budget projected
    metric / project_budget) resolves "the current week" as the ACTIVE account's
    week rather than an account-blind latest. ``None`` (every non-account caller —
    forecast / weekly / TUI / the budget display) is the merged read, byte-
    identical to today; a <=1-real-account install's rows all default to
    `unattributed`, so scoping to `unattributed` returns the same window.

    Selection: the snapshot whose [week_start_at, week_end_at) contains
    now_utc; ties (none expected) broken by max(captured_at_utc).

    Includes a date-only fallback when no boundary-aware row matches —
    synthesizes a UTC window from week_start_date/week_end_date at local
    midnight so installs that only have legacy date-based rows for the active
    week still get a forecast.

    Same-week NULL-timestamp rows (week_start_at IS NULL AND week_start_date
    matches chosen) are folded in as well — upgrade-window mid-migration rows
    stay visible.

    Samples are filtered to `captured_at <= now_utc` so that `--as-of <past>`
    is deterministic (no leak of future snapshots into samples[-1] / p_now /
    snapshot_count / latest_snapshot_at).

    ``include_held`` (#769 S11, #824) selects the AXIS. A
    `weekly_observation_held` row carries the writing tick's capture time,
    source and five-hour reading while its weekly value and boundary are
    copied forward from the latest genuinely observed row, so:

      * ``False`` (the default, and every weekly caller) excludes those rows.
        This function IS the weekly sample series — the weekly projection, the
        weekly freshness stamp and `snapshot_count` are all derived from it —
        and a held row would contribute a repeat of an older reading under a
        newer instant, inflating the sample count and stamping stale weekly
        evidence as fresh.
      * ``True`` retains them and appends a fourth element, the held flag, to
        every sample. One query then serves both axes: a caller reading the
        five-hour axis takes the newest sample, a caller reading the weekly
        axis takes the newest sample whose flag is 0, and neither can mistake
        a carried-forward weekly value for an observed one.

    ``include_account`` appends the physical account key after the held flag
    for the multi-account Current Week card only. The default wire-independent
    sample shape and merged forecast/cost reads remain unchanged.

    ``include_scope`` (#825/#832 spec 4.7 revision 7) appends a fourth element,
    ``(week_start_date, week_start_at_texts)``: the week scope the samples were
    read under, in the form ``latest_five_hour_reading`` takes
    (``week_start_at_texts`` is ``None`` on the date-only fallback). A caller
    reading the five-hour axis selects its reading under exactly this scope
    rather than from the newest sample, which a retired replica or a
    weekly-only reading leaves without a five-hour value.

    ``include_journal_id`` (#1018 twin spec 5.3) appends each row's
    `journal_id` as the LAST sample field, after the held flag and the
    account, so the Current Week card can resolve its displayed row's
    originating observation. Every other caller keeps its tuple width, and
    the trailing SQL row id ordering is unchanged.
    """
    # #341: optional account scoping — same predicate on every leg so the whole
    # window resolution stays consistent (a real key or the `unattributed`
    # sentinel both match `account_key = ?`; `None` omits the predicate = merged).
    _acct_pred = "" if account_key is None else " AND account_key = ?"
    _acct_p: tuple = () if account_key is None else (account_key,)
    # Applied to the WINDOW-RESOLUTION legs as well as the row fetches, so
    # `include_held=True` is a pure superset of the default read rather than a
    # read that can also resolve a different week.
    _held_pred = "" if include_held else " AND weekly_observation_held = 0"
    # The TUI's multi-account card needs the physical owner of the sample it
    # actually displays. Keep the historical sample shape for every other read.
    _owner_column = ", account_key" if include_account else ""
    if include_journal_id:
        _owner_column += ", journal_id"
    _sample_order = " ASC, id ASC" if include_account else " ASC"
    candidates = conn.execute(
        "SELECT week_start_at, week_end_at, week_start_date, MAX(captured_at_utc) AS latest_cap "
        "FROM weekly_usage_snapshots "
        "WHERE week_start_at IS NOT NULL AND week_end_at IS NOT NULL"
        + _acct_pred + _held_pred +
        " GROUP BY week_start_at, week_end_at, week_start_date",
        _acct_p,
    ).fetchall()
    chosen = None
    chosen_cap = None
    for r in candidates:
        try:
            ws = parse_iso_datetime(r[0], "week_start_at")
            we = parse_iso_datetime(r[1], "week_end_at")
        except ValueError:
            continue
        if ws <= now_utc < we:
            cap = r[3]
            if chosen is None or (cap is not None and (chosen_cap is None or cap > chosen_cap)):
                chosen = r
                chosen_cap = cap
    if chosen is None:
        # Date-only fallback: find a week whose [week_start_date, week_end_date]
        # (inclusive) contains today's local date. Synthesize a UTC window from
        # those dates at local midnight.
        # internal fallback: host-local intentional
        today_local_str = now_utc.astimezone().date().isoformat()
        drow = conn.execute(
            "SELECT week_start_date, week_end_date "
            "FROM weekly_usage_snapshots "
            "WHERE week_start_date <= ? AND week_end_date >= ?"
            + _acct_pred + _held_pred +
            " GROUP BY week_start_date, week_end_date "
            "ORDER BY MAX(captured_at_utc) DESC LIMIT 1",
            (today_local_str, today_local_str) + _acct_p,
        ).fetchone()
        if drow is None:
            return None
        # internal fallback: host-local intentional
        local_tz = dt.datetime.now().astimezone().tzinfo
        ws_date = dt.date.fromisoformat(drow[0])
        we_date = dt.date.fromisoformat(drow[1])
        week_start_at = dt.datetime.combine(ws_date, dt.time(0, 0), local_tz).astimezone(dt.timezone.utc)
        week_end_at = dt.datetime.combine(we_date + dt.timedelta(days=1), dt.time(0, 0), local_tz).astimezone(dt.timezone.utc)
        # One date: `idx_usage_week_time` (week_start_date, captured_at_utc
        # DESC, id DESC) serves this order outright, with no sorter.
        rows = conn.execute(
            "SELECT captured_at_utc, weekly_percent, five_hour_percent, "
            "       weekly_observation_held" + _owner_column + " "
            "FROM weekly_usage_snapshots "
            "WHERE week_start_date = ?" + _acct_pred + _held_pred +
            " ORDER BY captured_at_utc" + _sample_order,
            (drow[0],) + _acct_p,
        ).fetchall()
        samples = _shape_week_samples(rows, include_held=include_held,
                                      include_account=include_account,
                                      include_journal_id=include_journal_id)
        samples = [s for s in samples if s[0] <= now_utc]
        if include_scope:
            return week_start_at, week_end_at, samples, (drow[0], None)
        return week_start_at, week_end_at, samples
    row = chosen
    week_start_at = parse_iso_datetime(row[0], "week_start_at")
    week_end_at = parse_iso_datetime(row[1], "week_end_at")
    # Collect every textual variant of week_start_at that parses to the same
    # instant as the chosen row, so legacy local-offset rows and newly
    # UTC-canonicalized rows for the SAME week are loaded together during an
    # upgrade-in-progress window.
    matching_texts: list[str] = []
    for r in candidates:
        try:
            rws = parse_iso_datetime(r[0], "week_start_at")
        except ValueError:
            continue
        if rws == week_start_at:
            matching_texts.append(r[0])
    chosen_date = chosen[2]
    placeholders = ",".join("?" * len(matching_texts))
    rows = _week_rows_by_capture(conn.execute(
        f"SELECT captured_at_utc, weekly_percent, five_hour_percent, "
        f"       weekly_observation_held{_owner_column}"
        f"{', id' if include_account else ''} "
        f"FROM weekly_usage_snapshots "
        f"WHERE (week_start_at IN ({placeholders}) "
        f"       OR (week_start_at IS NULL AND week_start_date = ?))"
        f"{_acct_pred}{_held_pred}",
        tuple(matching_texts) + (chosen_date,) + _acct_p,
    ), by_id=include_account)
    samples = _shape_week_samples(rows, include_held=include_held,
                                  include_account=include_account,
                                  include_journal_id=include_journal_id)
    samples = [s for s in samples if s[0] <= now_utc]
    if include_scope:
        return (week_start_at, week_end_at, samples,
                (chosen_date, tuple(matching_texts)))
    return week_start_at, week_end_at, samples


def _apply_midweek_reset_override(
    conn: sqlite3.Connection,
    week_start_at: dt.datetime,
    week_end_at: dt.datetime,
    samples: list,
    *,
    now_utc: dt.datetime,
) -> tuple[dt.datetime, list]:
    """If the current week's end_at matches a recorded reset event's
    ``new_week_end_at`` and was detected by ``now_utc``, shift
    ``week_start_at`` to the effective reset moment and drop pre-reset
    samples. The detection bound keeps historical replay causal while leaving
    the live path unchanged (live ``now_utc`` postdates retained events).

    Keeps callers (``_load_forecast_inputs``, ``_tui_build_current_week``)
    from reporting spent_usd summed across the pre-reset window.

    Returns the (possibly-shifted) ``week_start_at`` and a
    (possibly-filtered) samples list. On any SQL or parse error, returns
    the inputs unchanged — the override is best-effort.
    """
    try:
        end_iso = _normalize_week_boundary_dt(
            week_end_at.astimezone(dt.timezone.utc)
        ).isoformat(timespec="seconds")
        event_row = conn.execute(
            "SELECT effective_reset_at_utc FROM week_reset_events "
            "WHERE new_week_end_at = ? "
            "  AND datetime(detected_at_utc) <= datetime(?) "
            "ORDER BY datetime(detected_at_utc) DESC LIMIT 1",
            (end_iso, now_utc.isoformat()),
        ).fetchone()
        if event_row and event_row["effective_reset_at_utc"]:
            reset_dt = parse_iso_datetime(
                event_row["effective_reset_at_utc"], "reset_event.effective"
            )
            if reset_dt > week_start_at:
                week_start_at = reset_dt
                samples = [s for s in samples if s[0] >= reset_dt]
    except (sqlite3.DatabaseError, ValueError):
        pass
    return week_start_at, samples


# === #836: the decorated Current Week — one owner, one cycle identity =======
#
# On a store with more than one REAL Claude account (`provider_is_decorated`)
# the Current Week card, its weekly milestones and the history index's current
# entry describe ONE account: the owner of the newest non-held weekly sample at
# the build's as-of instant (#839's contract, spec 5.2). The merged reads above
# stay unchanged for every undecorated store and every other caller.

#: Every subscription window that can contain an instant starts no more than
#: seven days (plus host-offset slack on `week_start_date`) before it, so this
#: leading `week_start_date` bound keeps every candidate read an
#: `idx_usage_week_time` range rather than a scan of the whole history.
_CLAUDE_CYCLE_CANDIDATE_DAYS = 8


@dataclass(frozen=True)
class ClaudeCycleScope:
    """The decorated Current Week's cycle identity (#836, spec 5.2 step 2).

    Resolved once per build by `_claude_current_cycle_scope` and shared by the
    card, the weekly milestones and the scoped history index, so the three
    readers of one cycle cannot choose it differently.

    ``account_key``: the owner. ``as_of_utc``: the build instant (ISO-8601
    ``Z``); reset events are admitted only at or before it.
    ``week_start_date``: the storage key milestones are recorded under.
    ``week_start_at``: the owner's stored boundary text (``None`` on the
    date-only leg). ``week_end_at``: the canonical end
    (`_canonicalize_optional_iso`, the `week_reset_events.new_week_end_at`
    form; ``None`` on the date-only leg). ``effective_start_at``: the week
    start, or the active reset's effective instant when later (ISO-8601 ``Z``;
    ``None`` on the date-only leg). ``reset_event_id``: the active reset's id
    (the milestone segment), ``0`` when none.
    """
    account_key: str
    as_of_utc: str
    week_start_date: str
    week_start_at: "str | None"
    week_end_at: "str | None"
    effective_start_at: "str | None"
    reset_event_id: int


def _claude_newest_weekly_sample(conn, now_utc: dt.datetime, *,
                                 account_key: "str | None" = None):
    """The newest non-held weekly sample captured at or before ``now_utc``
    among windows containing it, or ``None`` (#836, spec 5.2 step 1).

    Only non-held rows take part, so a newer held row of another account (a
    copy of an older weekly value under a newer capture) never chooses the
    window — the defect of the held-inclusive ``MAX(captured_at_utc)`` window
    choice in `_fetch_current_week_snapshots` (spec D-C). Captures after
    ``now_utc`` never participate. Boundaryful windows
    (``[week_start_at, week_end_at)`` containing ``now_utc``) are preferred;
    when none qualifies, the date-only leg (``week_start_date`` .. 
    ``week_end_date`` containing today's host-local date) applies, as in
    `_fetch_current_week_snapshots`. Ties break by ``(captured_at_utc, id)``.

    Returns a dict of the row's identity and boundary columns plus
    ``boundaryful``: whether the CHOSEN row carries both parseable bounds,
    never which pool it came from. On the window's end date, after its reset
    instant and before any next-window sample, a bounded row reaches the
    date-only pool; its scope is still built from its own bounds, so the
    account's own reset stays in effect (#836 review F1).
    """
    floor_date = (now_utc.astimezone(dt.timezone.utc).date()
                  - dt.timedelta(days=_CLAUDE_CYCLE_CANDIDATE_DAYS)).isoformat()
    acct_pred = "" if account_key is None else " AND account_key = ?"
    acct_p: tuple = () if account_key is None else (account_key,)
    rows = conn.execute(
        "SELECT id, account_key, week_start_date, week_end_date, "
        "       week_start_at, week_end_at, captured_at_utc "
        "FROM weekly_usage_snapshots "
        "WHERE week_start_date >= ?" + acct_pred
        + weekly_held_exclusion(conn),
        (floor_date,) + acct_p,
    ).fetchall()
    # internal fallback: host-local intentional (the date-only leg's day,
    # matching `_fetch_current_week_snapshots`)
    today_local = now_utc.astimezone().date().isoformat()
    boundaryful = []
    date_only = []
    for r in rows:
        try:
            cap = parse_iso_datetime(r[6], "captured_at_utc")
        except (TypeError, ValueError):
            continue
        if cap > now_utc:
            continue
        rank = (cap, int(r[0]))
        try:
            ws = parse_iso_datetime(r[4], "week_start_at") if r[4] else None
            we = parse_iso_datetime(r[5], "week_end_at") if r[5] else None
        except ValueError:
            ws = we = None
        bounded = ws is not None and we is not None
        if bounded and ws <= now_utc < we:
            boundaryful.append((rank, r, True))
        elif (r[2] is not None and r[3] is not None
              and r[2] <= today_local <= r[3]):
            date_only.append((rank, r, bounded))
    pool = boundaryful or date_only
    if not pool:
        return None
    _rank, r, bounded = max(pool, key=lambda item: item[0])
    return {
        "id": int(r[0]),
        "account_key": r[1],
        "week_start_date": r[2],
        "week_end_date": r[3],
        "week_start_at": r[4],
        "week_end_at": r[5],
        "captured_at_utc": r[6],
        "boundaryful": bounded,
    }


def _claude_select_current_owner(conn, now_utc: dt.datetime) -> "str | None":
    """The displayed account: the owner of the newest non-held weekly sample
    at ``now_utc`` (#836, spec 5.2 step 1), or ``None`` when there is none."""
    sample = _claude_newest_weekly_sample(conn, now_utc)
    return None if sample is None else sample["account_key"]


def _claude_current_cycle_scope(conn, now_utc: dt.datetime, *,
                                account_key: str) -> "ClaudeCycleScope | None":
    """``account_key``'s current cycle identity at ``now_utc`` (#836, spec 5.2
    step 2), or ``None`` when the account has no eligible non-held sample.

    The window is the one holding the account's newest eligible non-held
    sample. The active reset is `_latest_reset_event_for_end` for the
    canonical end, scoped to the account and admitted only at or before
    ``now_utc`` — the #750 S3 chokepoint's effective-instant order — so another
    account's credit never re-anchors this cycle (spec D-A) and a reset that
    takes effect later does not cut it yet. The effective start is that
    reset's instant exactly when the history index cuts the account's storage
    bucket there (`_claude_reset_cuts_cycle`, the one rule both use) — which
    can be EARLIER than the nominal week start after a same-date early
    re-anchor (#836 review F7). The date-only leg has no end text, so it
    carries no reset.
    """
    sample = _claude_newest_weekly_sample(conn, now_utc, account_key=account_key)
    if sample is None:
        return None
    as_of = _iso_z(now_utc)
    if not sample["boundaryful"]:
        return ClaudeCycleScope(
            account_key=account_key, as_of_utc=as_of,
            week_start_date=sample["week_start_date"],
            week_start_at=None, week_end_at=None, effective_start_at=None,
            reset_event_id=0)
    week_start = parse_iso_datetime(sample["week_start_at"], "week_start_at")
    canon_end = _canonicalize_optional_iso(sample["week_end_at"],
                                           "claude.cycle.end")
    effective_start = week_start
    reset_event_id = 0
    if canon_end:
        event = _latest_reset_event_for_end(
            conn, canon_end, account_key=account_key, as_of_utc=as_of)
        if event is not None:
            reset_event_id = int(event["id"])
            if event["effective_reset_at_utc"]:
                try:
                    reset_dt = parse_iso_datetime(
                        event["effective_reset_at_utc"], "reset_event.effective")
                except ValueError:
                    reset_dt = None
                if reset_dt is not None:
                    import _cctally_milestone_history as _mhist
                    outer = _mhist._claude_storage_boundaries(
                        conn, sample["week_start_date"],
                        account_key=account_key)
                    if _mhist._claude_reset_cuts_cycle(outer, reset_dt):
                        effective_start = reset_dt
    return ClaudeCycleScope(
        account_key=account_key, as_of_utc=as_of,
        week_start_date=sample["week_start_date"],
        week_start_at=sample["week_start_at"],
        week_end_at=canon_end,
        effective_start_at=_iso_z(effective_start),
        reset_event_id=reset_event_id)


def _claude_cycle_scope_samples(conn, scope: ClaudeCycleScope,
                                now_utc: dt.datetime, *,
                                include_journal_id: bool = False):
    """The decorated card's held-inclusive samples for ``scope`` (#836).

    The shape of ``_fetch_current_week_snapshots(include_held=True,
    include_account=True, include_scope=True)`` — ``(week_start_at,
    week_end_at, samples, week_scope)`` — restricted to the scope's account and
    window, so the card reads the window its owner was chosen in rather than
    one `_fetch_current_week_snapshots` would choose by its held-inclusive
    ``MAX(captured_at_utc)``. ``week_start_at`` is the NOMINAL start; the
    caller filters from ``scope.effective_start_at``. Samples are filtered to
    ``captured_at <= now_utc``. Returns ``None`` when the window cannot be
    resolved. ``include_journal_id`` appends each row's `journal_id` as the
    last sample field (#1018 twin spec 5.3).
    """
    _jid = ", journal_id" if include_journal_id else ""
    floor_date = (now_utc.astimezone(dt.timezone.utc).date()
                  - dt.timedelta(days=_CLAUDE_CYCLE_CANDIDATE_DAYS)).isoformat()
    if scope.week_start_at is None:
        drow = conn.execute(
            "SELECT week_end_date FROM weekly_usage_snapshots "
            "WHERE week_start_date = ? AND account_key = ? "
            "AND week_end_date IS NOT NULL "
            "ORDER BY captured_at_utc DESC, id DESC LIMIT 1",
            (scope.week_start_date, scope.account_key),
        ).fetchone()
        if drow is None:
            return None
        # internal fallback: host-local intentional (the date-only leg)
        local_tz = dt.datetime.now().astimezone().tzinfo
        ws_date = dt.date.fromisoformat(scope.week_start_date)
        we_date = dt.date.fromisoformat(drow[0])
        week_start_at = dt.datetime.combine(
            ws_date, dt.time(0, 0), local_tz).astimezone(dt.timezone.utc)
        week_end_at = dt.datetime.combine(
            we_date + dt.timedelta(days=1), dt.time(0, 0),
            local_tz).astimezone(dt.timezone.utc)
        rows = conn.execute(
            "SELECT captured_at_utc, weekly_percent, five_hour_percent, "
            "       weekly_observation_held, account_key" + _jid + " "
            "FROM weekly_usage_snapshots "
            "WHERE week_start_date = ? AND account_key = ? "
            "ORDER BY captured_at_utc ASC, id ASC",
            (scope.week_start_date, scope.account_key),
        ).fetchall()
        samples = _shape_week_samples(rows, include_held=True,
                                      include_account=True,
                                      include_journal_id=include_journal_id)
        samples = [s for s in samples if s[0] <= now_utc]
        return (week_start_at, week_end_at, samples,
                (scope.week_start_date, None))
    week_start_at = parse_iso_datetime(scope.week_start_at, "week_start_at")
    week_end_at = parse_iso_datetime(scope.week_end_at, "week_end_at")
    # Every textual spelling of the same start instant, as the merged read
    # gathers them for an upgrade-in-progress window.
    matching_texts: list[str] = []
    for (text,) in conn.execute(
            "SELECT DISTINCT week_start_at FROM weekly_usage_snapshots "
            "WHERE week_start_date >= ? AND account_key = ? "
            "AND week_start_at IS NOT NULL AND week_end_at IS NOT NULL",
            (floor_date, scope.account_key)).fetchall():
        try:
            if parse_iso_datetime(text, "week_start_at") == week_start_at:
                matching_texts.append(text)
        except ValueError:
            continue
    if scope.week_start_at not in matching_texts:
        matching_texts.append(scope.week_start_at)
    matching_texts.sort()
    placeholders = ",".join("?" * len(matching_texts))
    rows = _week_rows_by_capture(conn.execute(
        f"SELECT captured_at_utc, weekly_percent, five_hour_percent, "
        f"       weekly_observation_held, account_key{_jid}, id "
        f"FROM weekly_usage_snapshots "
        f"WHERE (week_start_at IN ({placeholders}) "
        f"       OR (week_start_at IS NULL AND week_start_date = ?)) "
        f"  AND account_key = ?",
        tuple(matching_texts) + (scope.week_start_date, scope.account_key),
    ), by_id=True)
    samples = _shape_week_samples(rows, include_held=True,
                                  include_account=True,
                                  include_journal_id=include_journal_id)
    samples = [s for s in samples if s[0] <= now_utc]
    return (week_start_at, week_end_at, samples,
            (scope.week_start_date, tuple(matching_texts)))


def _current_week_five_hour_percent(conn, now_utc, week_scope, *,
                                    account_key, week_start_at,
                                    week_start_before_override):
    """The percentage of ``_current_week_five_hour_reading``, or ``None``."""
    reading = _current_week_five_hour_reading(
        conn, now_utc, week_scope, account_key=account_key,
        week_start_at=week_start_at,
        week_start_before_override=week_start_before_override)
    return None if reading is None else reading.percent


def _current_week_five_hour_reading(conn, now_utc, week_scope, *,
                                    account_key, week_start_at,
                                    week_start_before_override):
    """The current week's five-hour reading: the newest five-hour READING
    under the current-week read's own scope (#825/#832 spec 4.7 revision 7).
    Its percent and reset come from one row, so a caller that shows both
    shows one reading.

    ``week_scope`` is ``_fetch_current_week_snapshots(include_scope=True)``'s
    fourth element. When ``_apply_midweek_reset_override`` moved the week's
    start, its new start bounds the captures exactly as it bounded the samples.
    ``account_key`` ``None`` keeps the merged read's account-blind contract.
    """
    week_start_date, week_start_at_texts = week_scope
    floor = (week_start_at if week_start_at != week_start_before_override
             else None)
    reading = latest_five_hour_reading(
        conn, account_key=account_key,
        as_of_utc=_iso_z(now_utc),
        captured_at_or_after_utc=None if floor is None else _iso_z(floor),
        week_start_date=week_start_date,
        week_start_at_in=week_start_at_texts)
    return reading


def _resolve_current_budget_window(conn, now_utc, *, account_key=None):
    """Return ``(effective_week_start_dt, week_end_dt)`` for the subscription
    week containing ``now_utc``, honoring a mid-week reset re-anchor; or
    ``None`` if no snapshot exists yet.

    ``account_key`` (#341, spec §6 `*`-anchor): scopes the window to one
    account's snapshots (passed through to ``_fetch_current_week_snapshots``).
    ``None`` = merged / byte-identical.

    Reuses the SAME reset-aware resolution forecast/weekly use
    (``_fetch_current_week_snapshots`` + ``_apply_midweek_reset_override``)
    so the budget display window and the alert-firing window (Task 3) agree.
    Unlike forecast's ``_load_forecast_inputs``, this does NOT short-circuit
    on an empty samples list — budget computes live spend from
    ``session_entries`` regardless of whether a usage snapshot landed inside
    the window, so the worst case is ``spent_usd = 0`` (spec §6), not a
    no-window outcome.
    """
    fetched = _fetch_current_week_snapshots(conn, now_utc, account_key=account_key)
    if fetched is None:
        return None
    week_start_at, week_end_at, samples = fetched
    week_start_at, _samples = _apply_midweek_reset_override(
        conn, week_start_at, week_end_at, samples, now_utc=now_utc
    )
    return (week_start_at, week_end_at)


def _build_budget_status_inputs(
    conn, *, target_usd, now_utc, alert_thresholds, skip_sync=False
):
    """Gather live spend over the current subscription week and build a
    :class:`BudgetInputs`. Returns ``None`` when no week window resolves.

    Spend is recomputed live via ``_sum_cost_for_range(..., mode="auto")``
    (the same path ``weekly`` / ``forecast`` use — pricing edits take effect
    immediately; F3's reconcile invariant is pinned here, NOT to snapshot
    ``report``). ``recent_24h_usd`` is a second trailing-24h call that is NOT
    display-only: in ``_lib_budget.compute_budget_status`` it feeds
    ``rate_recent → rate_high → projected_high → projected``, which drives the
    ok/warn/over verdict. It is therefore clamped to the current budget week
    (``max(week_start_at, now - 24h)``) so a heavy spend just before reset
    can't leak last week's dollars into a fresh week's verdict (false
    WARN/OVER).

    ``skip_sync`` skips the JSONL ingest pass inside ``get_entries`` for BOTH
    cost SUMs — used by the projected-pace record path, where the actual-budget
    axis already ran ``_sum_cost_for_range`` (warming the cache) earlier in the
    same ``cmd_record_usage`` tick. The default ``False`` preserves the
    standalone ``budget`` command's sync-on-read behavior unchanged.
    """
    c = _cctally()
    window = _resolve_current_budget_window(conn, now_utc)
    if window is None:
        return None
    week_start_at, week_end_at = window
    spent = c._sum_cost_for_range(
        week_start_at, now_utc, mode="auto", skip_sync=skip_sync
    )
    # Clamp the recent-rate window at the week start: both bounds are tz-aware
    # so max() is well-defined. Without this, a brand-new week (now < week
    # start + 24h) would pull pre-reset spend into rate_recent and flip a
    # fresh verdict to warn/over.
    recent_start = max(week_start_at, now_utc - dt.timedelta(hours=24))
    recent_24h = c._sum_cost_for_range(
        recent_start, now_utc, mode="auto", skip_sync=skip_sync
    )
    return c.BudgetInputs(
        target_usd=float(target_usd),
        spent_usd=float(spent),
        recent_24h_usd=float(recent_24h),
        week_start_at=week_start_at,
        week_end_at=week_end_at,
        now=now_utc,
        alert_thresholds=tuple(alert_thresholds),
    )


#: Why a week's realized meter movement could not be measured. A closed set,
#: local to this consumer: these causes never reach the wire, because a week
#: whose movement is withheld is simply absent from the trailing median.
#:
#: The two `*-baseline-absent` members name the RECORD that created the
#: segment. Reporting a reset-created segment as `credit-baseline-absent`
#: named the wrong boundary kind — the withholding itself was right either
#: way, but the cause pointed a reader at a table with nothing in it.
#: `boundary-records-unreadable` is the fail-closed member: a present
#: boundary table that could not be read withholds the week rather than
#: summing it as if the credit had zeroed the meter.
MOVEMENT_WITHHELD_CAUSES = ("credit-baseline-absent", "reset-baseline-absent",
                            "boundary-records-unreadable", "right-censored",
                            "no-readings")

#: The `source` `_insert_credit_snapshot` stamps on the synthetic post-credit
#: baseline it writes. That writer is the sole producer of the string, and it
#: is what separates a new baseline from an ordinary reading.
_CREDIT_SNAPSHOT_SOURCE = "record-credit"

#: A displayed reading at or above this denotes `[99, inf)` and has no point
#: estimate, so the week is right-censored (spec §3.2, §4.1).
_CENSORED_READING = 100.0


@dataclass(frozen=True)
class WeekMovement:
    """The meter movement one prior week realized, or why it is unknowable.

    `points` and `withheld_cause` are mutually exclusive: a withheld week
    carries no number, and is absent from the trailing median rather than
    contributing a zero.
    """

    points: "float | None"
    withheld_cause: "str | None"
    segments: int = 0


def _credit_snapshot_effective(payload_json):
    """The credit instant a synthetic post-credit snapshot names, or None.

    `_insert_credit_snapshot` writes `{"kind", "from", "to", "effective"}`
    with the effective moment normalized to a `+00:00` spelling. A payload
    this cannot read yields None, which the caller treats as unbound rather
    than as a mismatch.
    """
    if not payload_json:
        return None
    try:
        payload = json.loads(payload_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        return parse_iso_datetime(
            str(payload.get("effective")), "credit.effective")
    except (TypeError, ValueError):
        return None


class BoundaryRecordsUnreadable(Exception):
    """A recorded boundary table exists but could not be read.

    The fail-closed signal for `_realized_week_movement`. Losing either
    boundary leg does not degrade the answer, it changes it: a credited week
    whose credit rows are missing collapses to one segment and is summed as
    if the credit had zeroed the meter, which spec §4.1 calls unknowable.
    """


def _boundary_table_present(conn, table: str) -> bool:
    """Whether `table` exists, RAISING when the catalogue itself is unreadable.

    The one permitted relaxation: a store with no `weekly_credit_floors`
    table has recorded no credits, and one with no `week_reset_events` table
    has recorded no resets, so an absent table really does contribute no
    boundaries. Everything else — a locked store, a corrupt file, a renamed
    column — is a read that failed and must withhold the week.
    """
    try:
        return bool(conn.execute(f"PRAGMA table_info({table})").fetchall())
    except sqlite3.Error as exc:
        raise BoundaryRecordsUnreadable(table) from exc


def _week_segment_boundaries(conn, week_start_at, week_end_at,
                             week_start_date, *, account_key=None):
    """The recorded reset and credit instants strictly inside the week.

    Returns `[(instant, kind)]` sorted by instant, where `kind` is `"reset"`
    or `"credit"` — the caller names the boundary kind in its withholding
    cause, so a reset-created segment is not reported as a missing credit
    baseline.

    Spec §4.1: `week_reset_events` and `weekly_credit_floors` are the
    authoritative boundary records, and a decrease is never used to infer
    one. Both legs are scoped the way `_reset_aware_floor` scopes them, to
    the same account and the same week, so this reducer and #290's floor
    agree on which record belongs to which week. The reset leg's upper
    comparison is strict here where the floor's is inclusive, because a
    record landing exactly on `week_end_at` opens the NEXT week rather than
    segmenting this one. `unixepoch()` rather than a textual comparison,
    because the two legs carry mixed offset spellings.

    Both legs fail CLOSED, by raising `BoundaryRecordsUnreadable`, on any
    store error other than the table not existing — and the credit leg also
    fails closed on a week key it cannot query with. Ten lines away
    `_snapshot_columns` already fails closed for the same class of defect,
    and the whole fail-closed argument for this reducer depends on seeing
    the credit rows. An ABSENT table is the one permitted relaxation: a
    store with no `weekly_credit_floors` records no credits at all, so there
    is no row to miss.
    """
    acct = "" if account_key is None else " AND account_key = ?"
    acct_p: tuple = () if account_key is None else (account_key,)
    stamps: list = []
    if _boundary_table_present(conn, "week_reset_events"):
        try:
            stamps += [
                (row[0], "reset") for row in conn.execute(
                    "SELECT effective_reset_at_utc FROM week_reset_events"
                    " WHERE unixepoch(effective_reset_at_utc) >= unixepoch(?)"
                    "   AND unixepoch(effective_reset_at_utc) <  unixepoch(?)"
                    + acct,
                    (week_start_at.isoformat(), week_end_at.isoformat())
                    + acct_p,
                ).fetchall()]
        except sqlite3.Error as exc:
            raise BoundaryRecordsUnreadable("week_reset_events") from exc
    if _boundary_table_present(conn, "weekly_credit_floors"):
        if not week_start_date:
            # The THIRD route to the same wrong arithmetic (#661 S2 Stage C
            # review). This table is keyed by `week_start_date`, so a falsy
            # key cannot select the week's credit rows: the leg used to be
            # SKIPPED here, silently, and a credited week then summed as one
            # unsegmented run. That is the arithmetic the two `raise`
            # statements around it exist to prevent, so this leg fails closed
            # too. `weekly_usage_snapshots.week_start_date` is `TEXT NOT
            # NULL`, so only an empty string reaches this in production and
            # the branch costs nothing; it makes the fail-closed claim true
            # rather than nearly true.
            raise BoundaryRecordsUnreadable("weekly_credit_floors")
        try:
            stamps += [
                (row[0], "credit") for row in conn.execute(
                    "SELECT effective_at_utc FROM weekly_credit_floors"
                    " WHERE week_start_date = ?" + acct,
                    (week_start_date,) + acct_p,
                ).fetchall()]
        except sqlite3.Error as exc:
            raise BoundaryRecordsUnreadable("weekly_credit_floors") from exc
    found: dict = {}
    for stamp, kind in stamps:
        try:
            at = parse_iso_datetime(str(stamp), "movement.boundary")
        except (TypeError, ValueError):
            continue
        if week_start_at < at < week_end_at:
            # A credit record wins a shared instant: it is the one that
            # writes the synthetic baseline the segment is measured from.
            if kind == "credit" or at not in found:
                found[at] = kind
    return [(at, found[at]) for at in sorted(found)]


def _realized_week_movement(conn, week_start_at, week_end_at, week_start_date,
                            readings, *,
                            account_key: "str | None" = None) -> WeekMovement:
    """How many meter points one completed week actually consumed.

    `readings` is the week's snapshots as `(captured_at, weekly_percent,
    source, payload_json)`; the caller supplies them because it has already
    selected them, and `conn` is used only for the two boundary tables.

    The reducer SEGMENTS at each recorded reset and credit boundary and sums
    positive deltas within each segment. The first segment measures from
    zero, because a week starts at an empty meter and its first reading is
    itself consumption. Every later segment measures from the synthetic
    post-credit snapshot `_apply_credit` writes, which is a new baseline and
    not fresh consumption.

    When a segment holding readings has no such baseline the WHOLE WEEK is
    withheld. It is not rescued by counting the first post-credit observation
    as consumption: on the #290 fixture's readings of 46 then 31, a naive
    positive-adjacent sum yields 46 because the drop contributes zero, and
    counting 31 yields 77 by assuming the credit zeroed the meter. Neither is
    knowable. A segment holding no readings needs no baseline, because a
    reset ends a week and the readings after it carry the next window's
    bounds.

    A week whose meter reached a displayed 100% is right-censored and is
    withheld for the same reason §3.2 refuses a point estimate there.
    """
    parsed: list = []
    for row in readings:
        captured, percent = row[0], row[1]
        source = row[2] if len(row) > 2 else None
        payload = row[3] if len(row) > 3 else None
        if percent is None:
            continue
        try:
            at = parse_iso_datetime(str(captured), "movement.captured_at")
        except (TypeError, ValueError):
            continue
        parsed.append((at, float(percent), str(source or ""), payload))
    if not parsed:
        return WeekMovement(None, "no-readings")
    parsed.sort(key=lambda row: row[0])
    if any(row[1] >= _CENSORED_READING for row in parsed):
        return WeekMovement(None, "right-censored")

    try:
        boundaries = _week_segment_boundaries(
            conn, week_start_at, week_end_at, week_start_date,
            account_key=account_key)
    except BoundaryRecordsUnreadable:
        # Fail CLOSED. Without the recorded boundaries `edges` collapses to
        # the week start and a credited week is summed as one segment, which
        # is the "assume the credit zeroed the meter" arithmetic §4.1 calls
        # unknowable — and on the #290 shape it yields 46 as the denominator
        # instead of a withholding.
        return WeekMovement(None, "boundary-records-unreadable")
    edges = [(week_start_at, "week-start")] + boundaries
    total = 0.0
    segments = 0
    for position, (low, kind) in enumerate(edges):
        high = edges[position + 1][0] if position + 1 < len(edges) else None
        chunk = [row for row in parsed
                 if (position == 0 or low <= row[0])
                 and (high is None or row[0] < high)]
        if not chunk:
            continue
        segments += 1
        if position == 0:
            previous = 0.0
            rest = chunk
        else:
            first = chunk[0]
            stated = _credit_snapshot_effective(first[3])
            if first[2] != _CREDIT_SNAPSHOT_SOURCE or (
                    stated is not None and stated != low):
                # Name the record that created the segment. A reset-created
                # segment reported as `credit-baseline-absent` names the
                # wrong boundary kind; the withholding itself is right
                # either way.
                return WeekMovement(None, f"{kind}-baseline-absent")
            previous = first[1]
            rest = chunk[1:]
        for row in rest:
            if row[1] > previous:
                total += row[1] - previous
            previous = row[1]
    return WeekMovement(total, None, segments)


def _snapshot_columns(conn) -> set:
    """The column names `weekly_usage_snapshots` actually carries.

    Every production store has `source` and `payload_json`, and several
    hand-built fixtures do not. Selecting them unconditionally would turn a
    thin fixture into an `OperationalError`; selecting NULL instead makes the
    reducer unable to identify a synthetic post-credit baseline, which
    withholds a credited week rather than mispricing it.
    """
    try:
        rows = conn.execute(
            "PRAGMA table_info(weekly_usage_snapshots)").fetchall()
    except sqlite3.Error:
        return set()
    return {str(row[1]) for row in rows}


def _dpp_candidate_regime(current_week_start, *, account_key,
                          stats_conn=None):
    """The S1 regime the TARGET week sits in, or None when there is none.

    None means "no regime restriction is knowable", which is the inert state
    and the common one. It arises when the validated reader refuses — no
    calibration, a fingerprint or revision mismatch, or S1's `detection-only`
    prediction gate — and equally when the target week falls outside the OPEN
    regime the reader publishes. The reader returns only that one regime, so
    a target week inside a closed predecessor cannot be matched against
    anything, and restricting it would exclude every candidate rather than
    the incomparable ones.

    `account_key=None` reads the MERGED `*` bucket, which spec §5.3 declares
    invalid as a source of published quota on a decorated install, and this
    path deliberately carries no decoration gate. Three reasons, recorded
    here so the question is not re-opened from the §5.3 text alone.

    First, §5.3 forbids PUBLISHING a modelled figure attributed to an
    account from a merged calibration. Nothing of the kind happens here: the
    regime is used only to decide which prior weeks are comparable, and its
    `units_per_point` never enters the returned rate, which is
    `week_cost / realized_points` end to end. A test pins that behaviourally
    — two regimes differing only in `unitsPerPoint` publish the same rate.

    Second, the regime's scope and the population's scope always agree,
    because both come from this same `account_key`: a merged call reads the
    merged bucket against merged candidate weeks and a merged entry
    population, and `forecast --account X` reads X's bucket against X's.

    Third, the residual case is bounded. On a decorated install `cctally
    quota` resolves real account keys and never writes the `*` bucket, so
    the reader refuses and the restriction is inert. The one reachable state
    is a `*` bucket fitted while the install had a single account and read
    after it became decorated, and there the regime can only DROP candidates
    — pushing the branch toward the fallback it already has — never publish
    a wrong number.
    """
    c = _cctally()
    try:
        qcg = c._load_sibling("_cctally_quota_calibration")
        read = qcg.read_calibration_file(account_key=account_key,
                                         stats_conn=stats_conn)
    except Exception:                                  # noqa: BLE001
        return None
    regime = getattr(read, "regime", None)
    if regime is None:
        return None
    if current_week_start < regime.effective_from:
        return None
    if regime.effective_until is not None \
            and current_week_start >= regime.effective_until:
        return None
    return regime


def _dpp_candidate_in_regime(regime, week_start_at, week_end_at) -> bool:
    """Whether one candidate week sits inside `regime`'s own interval.

    Split out of `_dpp_candidate_comparability` (#661 S2 Stage C review)
    because the two halves of that verdict have different costs and
    different failure modes. This half is a pure date comparison that
    reaches no store, so the caller keeps applying it after a population
    read has failed; the other half opens `cache.db`, so the caller stops
    applying it once one read has failed. Folding the two together let one
    unreadable probe admit every later week, including weeks on the far side
    of a metering-rate boundary, which is precisely what spec section 4.2's
    sparse fallback exists to avoid.
    """
    if week_start_at < regime.effective_from:
        return False
    if regime.effective_until is not None \
            and week_end_at > regime.effective_until:
        return False
    return True


def _dpp_candidate_comparability(regime, week_start_at, week_end_at, *,
                                 account_key, cache_conn_factory=None):
    """One candidate's verdict, over four distinct outcomes.

    - `"comparable"` — in regime, and its own population passes the support
      test.
    - `"incomparable"` — in regime, population read, and `apply_regime`
      rejected it. That is drift (the support test failed), or a week outside
      the regime's coefficient era (`unvalidated-coefficient-era`, #978 spec
      4.6), whose units were weighted with another era's coefficients and so
      cannot be compared with this regime's rate either, or a week with no
      local population to weigh (`no-local-history`). All three mean the
      same thing to the selector: the candidate is not comparable.
    - `"excluded"` — on the far side of a rate boundary.
    - `"unreadable"` — the population could not be read at all. Folding this
      into `"excluded"` made a locked `cache.db` look like twelve weeks that
      had each crossed a rate boundary, which silently collapsed the branch
      to `this_week_sparse`; the caller now acts on the distinction.

    Spec §4.2. Same-regime is necessary but not sufficient, because an S1
    regime describes weighted units per meter point while dollars per point
    also varies with model mix, pricing, cache mix and speed tier. The
    additional condition is §1.1's apply adapter run over the candidate
    week's own population: a week whose composition sits outside the regime's
    recorded radii is exactly the week `cctally quota` would refuse to model,
    so no second notion of comparability is invented here.

    `cache_conn_factory`, when given, returns a `cache.db` connection the
    caller reuses across candidates, so one selector call opens that database
    once rather than once per probe.
    """
    if not _dpp_candidate_in_regime(regime, week_start_at, week_end_at):
        return "excluded"
    c = _cctally()
    try:
        qcg = c._load_sibling("_cctally_quota_calibration")
        population = _week_population(
            regime, week_start_at, week_end_at, account_key=account_key,
            cache_conn_factory=cache_conn_factory)
    except Exception:                                  # noqa: BLE001
        return "unreadable"
    applied = _apply_week_population(
        qcg, regime, population, interval=(week_start_at, week_end_at))
    if isinstance(applied, qcg.ApplyRejection):
        return "incomparable"
    return "comparable"


def _select_dollars_per_percent(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    current_week_start: dt.datetime,
    p_now: float,
    spent_usd: float,
    *,
    skip_sync: bool = False,
    use_weekref_cost_cache: bool = False,
    account_key: "str | None" = None,
    p_now_corrected: "float | None" = None,
) -> "tuple[float | None, str]":
    """Return (dollars_per_percent, source_label). See spec §1 selection rule.

    #661 S2 spec section 3.1: ``p_now_corrected`` is the ceiling-corrected
    estimate of what was actually consumed and is the DIVISOR for the two
    current-week paths. ``p_now`` stays the displayed reading and remains the
    GATE, deliberately: the ``>= 10`` threshold is about having a stable
    sample, and dividing 10 into 9.5 would flip a displayed 10 into the
    trailing-median branch; the ``> 0`` threshold is what withholds the rate
    on a week with no observed usage, and the corrected point for a displayed
    0 is 0.25, so correcting the gate would publish a rate there. Omitting
    the argument keeps the displayed reading as the divisor, which is the
    right-censored case: there is no corrected point to divide by.

    #620 S1 D5: the rate is ``None`` when no usage has been observed. It used
    to be ``0.0`` paired with the ``this_week_sparse`` label, which published
    a rate of exactly $0.00 per percent and blamed a sparse week — a
    fabricated answer with a false cause, on a week that may carry real
    spend. Absence is now typed, and the cause travels on the existing
    companion source field rather than a new key.

    Eligible prior week (#661 S2 spec §4): it closed before `now_utc`, its
    REALIZED meter movement is known and at least 1 point, and — when a
    trustworthy S1 regime covers the target week — it sits in that same
    regime and its own population still passes the regime's composition
    support test. The denominator is that movement, not `_floored_week_max`.
    Uses the existing `_sum_cost_for_range` helper (which opens the cache DB
    via `get_entries`); `conn` is only used for snapshot queries.

    ``account_key`` (#341, spec §3): ``None`` = the account-blind merged read
    (byte-identical to today); a real key / ``unattributed`` scopes both the
    current-week ``spent_usd``/``p_now`` inputs (already scoped by the caller) and
    the trailing-4wk-median prior-week snapshot + cost reads to that account.
    """
    c = _cctally()
    divisor = p_now if p_now_corrected is None else p_now_corrected
    # Path 1: current week, stable sample.
    if p_now >= 10.0 and p_now > 0:
        return spent_usd / divisor, "this_week"

    # Path 2: trailing 4-week median over REALIZED meter movement (#661 S2
    # spec §4). The denominator used to be `_floored_week_max(week)` — #290's
    # reset-aware, display-oriented high-water mark, which on a credited week
    # is the POST-credit reading and therefore a fragment of the week's
    # cost-bearing consumption. `_floored_week_max` is unchanged and still
    # serves its current-high-water and MAX-clamp consumers; the defect was
    # in this consumer.
    import statistics
    # Bounded candidate selection: the <=12 most-recent prior weeks. The median
    # needs 4 eligible; 12 leaves margin so a withheld or incomparable week
    # can't starve it, while keeping this hot path (live forecast view +
    # dashboard refresh) from materializing all history.
    _acct_pred = "" if account_key is None else " AND account_key = ?"
    _acct_p: tuple = () if account_key is None else (account_key,)
    cand = conn.execute(
        "SELECT DISTINCT week_start_at, week_end_at, week_start_date "
        "FROM weekly_usage_snapshots "
        "WHERE week_start_at IS NOT NULL AND week_end_at IS NOT NULL "
        "  AND datetime(week_start_at) < datetime(?)" + _acct_pred +
        " ORDER BY datetime(week_start_at) DESC LIMIT 12",
        (current_week_start.isoformat(),) + _acct_p,
    ).fetchall()
    we_by_ws: dict[dt.datetime, dt.datetime] = {}
    wsd_by_ws: dict[dt.datetime, str] = {}
    readings_by_ws: dict = {}
    ws_iso_list = [row[0] for row in cand]
    if ws_iso_list:
        placeholders = ",".join("?" * len(ws_iso_list))
        # `source` and `payload_json` are what separate a synthetic
        # post-credit baseline from an ordinary reading. A store without them
        # cannot supply that distinction, so they are selected as NULL there
        # and the reducer withholds any credited week — the fail-closed
        # direction.
        present = _snapshot_columns(conn)
        source_col = ("source" if "source" in present else "NULL")
        payload_col = ("payload_json" if "payload_json" in present
                       else "NULL")
        # Held rows are excluded: `_realized_week_movement` sums POSITIVE
        # DELTAS between consecutive readings, which is a weekly-axis question
        # (#769 S11, #824).
        #
        # Inside one account a held row repeats the immediately preceding
        # genuine reading and contributes a delta of exactly zero, so this
        # predicate changes nothing there. It matters on the MERGED read, where
        # `account_key` is None: `_realized_week_movement` orders the merged
        # readings by capture instant alone, so account A's held row can follow
        # account B's lower reading and contribute a large spurious positive
        # delta. Review finding F2 — the earlier held-inclusive justification
        # was stated unqualified but is true only per account.
        #
        # Guarded on `_snapshot_columns`, because this query already reads a
        # store that may predate the column.
        held_pred = (" AND weekly_observation_held = 0"
                     if "weekly_observation_held" in present else "")
        snap = conn.execute(
            "SELECT week_start_date, week_start_at, week_end_at, "
            "       captured_at_utc, weekly_percent, "
            f"      {source_col}, {payload_col} "
            "FROM weekly_usage_snapshots "
            "WHERE week_start_at IN (" + placeholders + ")"
            + held_pred + _acct_pred,
            ws_iso_list + list(_acct_p),
        ).fetchall()
        for wsd, ws_iso, we_iso, cap_iso, pct, source, payload in snap:
            if pct is None:
                continue
            try:
                ws = parse_iso_datetime(ws_iso, "week_start_at")
                we = parse_iso_datetime(we_iso, "week_end_at")
            except ValueError:
                continue
            we_by_ws.setdefault(ws, we)  # first-wins; all rows share one instant
            if wsd is not None:
                wsd_by_ws.setdefault(ws, wsd)
            readings_by_ws.setdefault(ws, []).append(
                (cap_iso, pct, source, payload))
    # Spec §4.2. Both clauses are gated on a trustworthy regime existing: the
    # validated reader publishes only the OPEN regime and refuses one S1
    # marked `detection-only`, so on an install with no calibration there is
    # no regime information and the restriction is inert. Applying it anyway
    # would exclude every candidate rather than the incomparable ones.
    regime = _dpp_candidate_regime(current_week_start, account_key=account_key,
                                   stats_conn=conn)
    eligible: list[tuple[dt.datetime, dt.datetime, float]] = []
    drifted = False
    unverified = False
    # Cost bound (#661 S2 Stage C review). Each comparability probe opens
    # `cache.db`, scans one subscription week of `session_entries` and turns
    # the rows into kernel records, so an unbounded per-candidate probe
    # added up to twelve opens and twelve scans to the live forecast view
    # and to every dashboard refresh, arriving the day a user's calibration
    # first became prediction-ready. Two bounds, in the spirit of the
    # `use_weekref_cost_cache` read beside it:
    #   * the loop stops at the four candidates the median consumes, so the
    #     usual cost is four scans rather than twelve; and
    #   * one `cache.db` connection serves every probe in the call, so the
    #     open cost is paid once rather than per candidate.
    # MEASURED, over the twelve most recent completed subscription weeks of
    # the maintainer's August 2026 store snapshot (476,216 `session_entries`
    # rows), on an Apple M4 Max Mac Studio under CPython 3.14 with the file
    # cache warm: a median 16,923 rows and 28 ms per probe, worst 27,664
    # rows and 46 ms; the SQL scan alone is a median 13 ms and the rest is
    # building the records. So the usual bounded cost is about 110 ms, and
    # the WORST CASE — a trustworthy prediction-ready regime with eight or
    # more candidates rejected before four survive — is one open plus twelve
    # probes: about 340 ms at the MEDIAN per-probe cost, and up to about
    # 550 ms if every one of the twelve is as heavy as the heaviest week
    # measured. Both figures are stated because an earlier revision gave only
    # the first while calling it the worst case, which mixes the statistics:
    # a reader taking "worst case" literally computes 12 x 46 ms from the
    # figures two lines above and gets a different number. Those durations
    # are this machine's; another host will differ, and the two LAN runners
    # alone differ by about 1.4x. The
    # STRUCTURAL bound, at most twelve week-scans per call, is hardware
    # independent and is what the tests pin. With no trustworthy regime —
    # every install that has never fit one — no probe runs at all and the
    # cost is zero.
    #
    # NO COMMITTED PROBE-COST HARNESS, deliberately, unlike the realized-error
    # measurement at `tests/quota_budget_error_harness.py`. That one exists
    # because spec §4's acceptance criterion is a RE-RUN of it against a
    # committed artifact, so the number has to be reproducible to be checked.
    # This one is a duration on one machine over one private store, and a
    # committed harness would either need that store — which validates a
    # figure but must never supply one — or a synthetic corpus whose timings
    # say nothing about the real one. The bound a reader can act on is the
    # structural one, and it is pinned by test rather than by this comment.
    shared_cache: dict = {"conn": None, "opened": False}

    def _shared_cache_conn():
        # Opened on FIRST probe and never before: a selector call that never
        # reaches a probe — no regime, or every candidate rejected on
        # movement — must not touch `cache.db` at all.
        if not shared_cache["opened"]:
            shared_cache["opened"] = True
            try:
                # #787 / #861 AD21: per-statement cache read units.
                shared_cache["conn"] = _store_access.statement_reader(
                    "cache")
            except Exception:                          # noqa: BLE001
                shared_cache["conn"] = None
        return shared_cache["conn"]

    try:
        for ws in sorted(readings_by_ws, reverse=True):
            if len(eligible) >= 4:
                # Only the first four are ever used (`eligible[:4]` below),
                # so a fifth probe cannot change the published rate. It also
                # cannot change `drifted`, which qualifies the SELECTED
                # population: a candidate examined after the fourth survivor
                # was never a candidate for selection.
                break
            we = we_by_ws.get(ws)
            if we is None or ws >= current_week_start or we >= now_utc:
                continue
            movement = _realized_week_movement(
                conn, ws, we, wsd_by_ws.get(ws), readings_by_ws[ws],
                account_key=account_key)
            if movement.points is None or movement.points < 1.0:
                continue
            if regime is not None:
                # The BOUNDARY half is applied to EVERY candidate, including
                # the ones examined after a read has failed (#661 S2 Stage C
                # review). It is a date comparison that reaches no store, so
                # keeping it costs nothing, and dropping it admitted weeks
                # from the far side of a metering-rate boundary into the
                # median — the failure section 4.2 names outright. Only the
                # POPULATION half below goes inert on an unreadable store.
                if not _dpp_candidate_in_regime(regime, ws, we):
                    continue
            if regime is not None and not unverified:
                verdict = _dpp_candidate_comparability(
                    regime, ws, we, account_key=account_key,
                    cache_conn_factory=_shared_cache_conn)
                if verdict == "incomparable":
                    drifted = True
                    continue
                if verdict == "unreadable":
                    # The same store serves every candidate, so a read that
                    # failed here fails for all of them. Dropping them would
                    # exclude every candidate rather than the incomparable
                    # ones — the exact failure `_dpp_candidate_regime`'s
                    # docstring refuses — so the POPULATION test becomes
                    # inert for this call and the rate says it was not
                    # verified. The boundary test above is unaffected.
                    unverified = True
                elif verdict != "comparable":
                    continue
            eligible.append((ws, we, movement.points))
    finally:
        if shared_cache["conn"] is not None:
            try:
                shared_cache["conn"].close()
            except Exception:                          # noqa: BLE001
                pass
    prior = eligible[:4]
    if len(prior) >= 4:
        values: list[float] = []
        for ws, we, realized_points in prior:
            if use_weekref_cost_cache:
                # #269 §4: every `prior` week satisfies `we < now_utc` (an
                # eligibility filter above), so all four are CLOSED and
                # cacheable — this is the SAME immutable per-weekref cost the
                # trend builder caches (B1↔B3 shared key). The `ws=ws, we=we`
                # default-arg capture pins the loop variables (the closure is
                # invoked lazily inside cached_weekref_cost). `skip_sync=True`
                # unconditionally (the dashboard synced once at the top of the
                # rebuild; the flag is only True there).
                _sc = c._load_sibling("_lib_snapshot_cache")
                week_cost = _sc.cached_weekref_cost(
                    week_start_at=ws, week_end_at=we, now_utc=now_utc,
                    compute=lambda ws=ws, we=we: c._sum_cost_for_range(
                        ws, we, mode="auto", skip_sync=True,
                        account_key=account_key,
                    ),
                )
            else:
                week_cost = c._sum_cost_for_range(
                    ws, we, mode="auto", skip_sync=skip_sync,
                    account_key=account_key,
                )
            # `realized_points` is the week's REALIZED meter movement, not a
            # final percentage: since §4 the denominator is what the meter
            # actually moved through, so a credited week no longer divides by
            # its post-credit fragment.
            values.append(week_cost / realized_points)
        # Spec §4.2's third clause: the selected rate carries reduced
        # confidence when the historical population has drifted. The
        # qualification travels on the existing companion source field rather
        # than a new key, which is the same decision #620 S1 D5 made for the
        # withheld-rate cause. `unverified` is the third register: the
        # comparability test could not run at all, which is neither drift nor
        # a clean verification, and it outranks `drifted` because a drift
        # verdict from a partly-unreadable population is not one.
        if unverified:
            label = "trailing_4wk_median_unverified"
        elif drifted:
            label = "trailing_4wk_median_drifted"
        else:
            label = "trailing_4wk_median"
        return statistics.median(values), label

    # Path 3: fall back to current week even if sparse.
    if p_now > 0:
        return spent_usd / divisor, "this_week_sparse"
    # p_now == 0: there is no signal to divide by. Withhold the rate and say
    # why (#620 S1 D5). Every dollar figure derived from it becomes
    # unavailable; percent projections are unaffected because they never
    # depended on it.
    return None, "no_usage_observed"


def _assess_forecast_confidence(
    elapsed_hours: float, p_now: float, snapshot_count: int,
    *, has_sample_ge_24h: bool = True,
) -> tuple[str, list[str]]:
    """Alias onto the pure predicate in `_lib_forecast` (#620 S2 E3).

    Four import paths reach this name — `bin/cctally:1600`,
    `bin/_cctally_record.py:427-428`, `bin/_cctally_record.py:1539` and
    `tests/test_620_confidence_wording.py:141` — so it keeps its three
    positional parameters and its `(confidence, list_of_reasons)` return
    shape. `has_sample_ge_24h` defaults to True, which is what makes a
    three-argument call emit exactly the three reasons it always did.
    """
    assessment = assess_forecast_confidence(
        elapsed_hours, p_now, snapshot_count,
        has_sample_ge_24h=has_sample_ge_24h,
    )
    return assessment.confidence, list(assessment.reasons)


def _pick_p_24h_ago(
    # Three members when `_fetch_current_week_snapshots` ran with
    # `include_held=False`, four when the held flag is appended. Only the first
    # two are read here, so both shapes are accepted deliberately.
    samples: list[tuple],
    now_utc: dt.datetime,
) -> tuple[float | None, float | None]:
    """Return (p_24h_ago, t_24h_actual_hours). Closest to (now_utc - 24h)
    by absolute time delta. t_24h_actual_hours can be <24h even when
    ≥24h samples exist — that is fine; the confidence logic (spec §2)
    keys on sample availability, not on the picked sample's age.
    Returns (None, None) if there are no samples."""
    if not samples:
        return None, None
    target = now_utc - dt.timedelta(hours=24)
    pick = min(samples, key=lambda s: abs((s[0] - target).total_seconds()))
    t_actual = (now_utc - pick[0]).total_seconds() / 3600.0
    return pick[1], t_actual


#: Which member of the quota kernel's closed `EVIDENCE_CODES` union states
#: each calibration-read rejection. `stale` is the union's word for "fitted
#: under other constants", which is what a fingerprint or revision mismatch
#: means; every other rejection is reported as `unavailable`, because the
#: reader deliberately cannot distinguish a quarantined file from an absent
#: one without scanning sidecars, and it does not scan them.
_CALIBRATION_REJECTION_CODES: dict = {
    "calibration-fingerprint-mismatch": "stale",
    "calibration-revision-mismatch": "stale",
    # #1015 spec 5.4: a correction to the regime's inputs. Its attempt status
    # (when current) is stated instead, exactly as the detection-only branch
    # states the stored status. `calibration-lineage-unavailable` falls to
    # `unavailable` with every other rejection.
    "recalibration-needed": "recalibration-needed",
}

#: The cause a `detection-only` refusal states when the stored regime's own
#: status is not itself a member of the closed union. S1 only marks a
#: successor `detection-only` while its status is NOT `ok`, so the stored
#: status is normally the precise cause and this is the floor under it.
_DETECTION_ONLY_FALLBACK_CODE = "insufficient-history"


@dataclasses.dataclass(frozen=True)
class CalibratedWeek:
    """Everything one calibrated week-scan produces, or the cause it did not.

    A single dataclass rather than a widening tuple because the dashboard
    needs the CONSUMPTION and the headroom (spec §10) as well as the
    projection, and reading them from a second call would run a second
    unbounded week scan per refresh for numbers the first scan already
    computed.
    """
    projection_pct: "float | None" = None
    consumption_pct: "float | None" = None
    consumption_lo: "float | None" = None
    consumption_hi: "float | None" = None
    headroom_pct: "float | None" = None
    code: "str | None" = None


def _calibrated_projection(
    now_utc: dt.datetime,
    week_start_at: dt.datetime,
    week_end_at: dt.datetime,
    *,
    account_key: "str | None",
    stats_conn=None,
) -> "tuple[float | None, str | None]":
    """`(projected_end_of_week_percent, withheld_code)` from the S1 model.

    The two-value form every caller outside the dashboard envelope wants.
    `_calibrated_week_detail` is the one implementation.
    """
    detail = _calibrated_week_detail(
        now_utc, week_start_at, week_end_at, account_key=account_key,
        stats_conn=stats_conn)
    return detail.projection_pct, detail.code


def _calibrated_week_detail(
    now_utc: dt.datetime,
    week_start_at: dt.datetime,
    week_end_at: dt.datetime,
    *,
    account_key: "str | None",
    stats_conn=None,
) -> CalibratedWeek:
    """The S1 model's view of THIS week, or the typed cause it has none.

    Reads the persisted calibration through the section 1.1 NON-MUTATING
    reader — never `load_calibrations`, which quarantines by renaming — and
    only opens the entry cache when a regime actually validates, so the
    common no-calibration install pays one small file read and nothing else.

    The support test runs against THIS week's own population rather than
    trusting the regime's stored status, and the pace projection mirrors the
    kernel's `_project`: consumption scaled by span over elapsed.
    """
    c = _cctally()
    try:
        qcg = c._load_sibling("_cctally_quota_calibration")
    except Exception:                                  # noqa: BLE001
        # A `CalibratedWeek`, never the two-value tuple this function returned
        # before it grew a dataclass. `_calibrated_projection` reads
        # `detail.projection_pct` off the result, so a tuple here raises
        # `AttributeError` instead of withholding — the same defect class as a
        # `persist_and_detect` early return whose arity does not match the rest
        # of the function. That function now returns THREE values, which is why
        # its unreadable-state path returns `None, (), ()`.
        return CalibratedWeek(code="unavailable")
    # #1015: the stats connection the caller holds, when it holds one, so the
    # lineage assessment reads the same index; otherwise the reader's
    # fail-fast opener.
    read = qcg.read_calibration_file(account_key=account_key,
                                     stats_conn=stats_conn)
    if read.regime is None:
        rejection = getattr(read.rejection, "value", None)
        if rejection == "recalibration-needed":
            # #1015 spec 5.4: the sweep's withheld attempt over the current
            # basis names its own status; otherwise the refusal itself.
            qm = c._load_sibling("_lib_quota_model")
            stored = read.regime_status
            return CalibratedWeek(code=(
                stored if stored in qm.EVIDENCE_CODES
                else qm.RECALIBRATION_NEEDED))
        if rejection == "calibration-detection-only":
            # S1 held this successor fit below its prediction gate, and the
            # regime records which blocking status it carried. State that
            # rather than a generic word: the user reconciles it against
            # `cctally quota`, which prints the same status.
            qm = c._load_sibling("_lib_quota_model")
            stored = read.regime_status
            return CalibratedWeek(code=(
                stored if stored in qm.EVIDENCE_CODES
                else _DETECTION_ONLY_FALLBACK_CODE))
        return CalibratedWeek(code=_CALIBRATION_REJECTION_CODES.get(
            rejection, "unavailable"))

    horizon = min(now_utc, week_end_at)
    try:
        population = _week_population(
            read.regime, week_start_at, horizon, account_key=account_key)
    except sqlite3.Error:
        return CalibratedWeek(code="unavailable")
    # The interval is the whole week the projection extrapolates over, not
    # the entries' span: a week straddling the regime's coefficient era is
    # refused as `unvalidated-coefficient-era` even when every retained entry
    # so far is in-era (#978 spec 4.6).
    applied = _apply_week_population(
        qcg, read.regime, population, interval=(week_start_at, week_end_at))
    if isinstance(applied, qcg.ApplyRejection):
        return CalibratedWeek(code=applied.value)

    elapsed = (horizon - week_start_at).total_seconds()
    span = (week_end_at - week_start_at).total_seconds()
    if elapsed <= 0 or span <= 0:
        return CalibratedWeek(code="unavailable")
    projected = applied.consumed_points * (span / elapsed)
    if not math.isfinite(projected):
        # A non-finite product is not a projection. Returning it would let
        # the selector fall back to the meter with no cause on the wire —
        # `calibration_code` would read null beside a `corrected-meter`
        # basis, which is the silent fallback this function's own contract
        # forbids. The refusal is stated here, at the producer.
        return CalibratedWeek(code="unavailable")
    consumed = applied.consumed_points
    return CalibratedWeek(
        projection_pct=projected,
        consumption_pct=consumed,
        consumption_lo=getattr(applied, "consumed_lo", None),
        consumption_hi=getattr(applied, "consumed_hi", None),
        # Headroom is measured against the meter's 100-point ceiling and is
        # clamped at zero: a week already past its quota has no headroom
        # left, and a negative one would read as an overdraft the meter does
        # not express.
        headroom_pct=max(0.0, 100.0 - consumed),
    )


class _ProjectedWeek(tuple):
    """A week's calibration population read from the read-model lanes
    (`LanePopulation` rows), as opposed to the cold entry records."""


def _week_population(regime, start, end, *, account_key,
                     cache_conn_factory=None):
    """The calibration population of `[start, end)` for `regime`.

    #862 T9: inside a dashboard or TUI build that captured a matching Claude
    cut, the per-model calibration lanes over the window (complete slots
    from the rollup, the two edge slots from base rows), so no week of
    entries is read; otherwise, and in every CLI command (which never
    installs a cut), `_week_entry_records` unchanged. UTC bounds only: with
    another offset the cold text predicate cannot be reproduced from slots.
    """
    zero = dt.timedelta(0)
    if start.utcoffset() == zero and end.utcoffset() == zero:
        import _cctally_read_model_query as rmq
        hit = rmq.read_through("claude", lambda cut: rmq.calibration_lanes(
            cut, regime.coefficient_era,
            rmq.Window.half_open_text(start, end), account=account_key))
        if hit is not rmq.MISS:
            return _ProjectedWeek(hit)
    return _week_entry_records(start, end, account_key=account_key,
                               cache_conn_factory=cache_conn_factory)


def _apply_week_population(qcg, regime, population, *, interval):
    """`apply_regime` over either population `_week_population` returns."""
    if isinstance(population, _ProjectedWeek):
        return qcg.apply_regime_lanes(regime, population, interval=interval)
    return qcg.apply_regime(regime, population, interval=interval)


def _week_entry_records(start, end, *, account_key,
                        cache_conn_factory=None):
    """One subscription week's priced requests as quota-kernel `EntryRecord`s.

    Bounded by the subscription week, and read straight out of `cache.db`
    rather than through `analyse_account`, which runs two unbounded reads
    plus a detector.

    Named for a week rather than for THE current week because §4.2's
    comparability probe calls it for prior weeks too.

    `cache_conn_factory`, when given, returns a shared `cache.db` connection
    this call reads from and does NOT close; the caller owns its lifetime.
    The comparability probe passes one so a selector call opens that database
    once instead of once per candidate. It is a FACTORY rather than a live
    connection so a selector call that never reaches a probe never opens the
    database at all.
    """
    c = _cctally()
    qm = c._load_sibling("_lib_quota_model")
    glue = c._load_sibling("_cctally_quota_model")
    shared = None if cache_conn_factory is None else cache_conn_factory()
    owned = shared is None
    cache = (_store_access.statement_reader("cache")   # #787 AD21
             if owned else shared)
    try:
        sql = (
            "SELECT timestamp_utc, model, input_tokens, output_tokens,"
            " cache_create_tokens, cache_create_1h_tokens, cache_read_tokens"
            " FROM session_entries"
            " WHERE timestamp_utc >= ? AND timestamp_utc < ?"
        )
        params: list = [start.isoformat(), end.isoformat()]
        clause, extra = glue._account_clause("account_key", account_key)
        sql += clause
        params.extend(extra)
        rows = cache.execute(sql, params).fetchall()
    finally:
        if owned:
            cache.close()
    records = []
    for row in rows:
        at = glue.parse_instant(row[0], "timestamp_utc")
        if at is None or not (start <= at < end):
            continue
        records.append(qm.EntryRecord(
            at=at, model=str(row[1] or ""), fresh=row[2] or 0,
            output=row[3] or 0, cache_create_total=row[4] or 0,
            cache_1h=row[5], cache_read=row[6] or 0))
    return records


def _forecast_sample_summary(samples, now_utc, *, focused=False):
    """Bounded weekly evidence for a forecast, after segment and held filtering."""
    target = now_utc - dt.timedelta(hours=24)
    has_day = any(s[0] <= target for s in samples)
    count = len(samples)
    if focused:
        # #1230: a short spike must not enter the projection band or verdict.
        # Keep confidence based on the full cycle, but never compare the
        # latest reading to itself, even if it is closest to yesterday.
        if not has_day or count < 2:
            return count, has_day, None, None
        latest = samples[-1][0]
        samples = [s for s in samples if s[0] < latest]
    return count, has_day, *_pick_p_24h_ago(samples, now_utc)


def _forecast_week_observations(conn, now_utc, *, account_key):
    """The CLI and unqualified dashboard's own selection and reset override."""
    # #769 S11 (#824): ONE read, held-inclusive, split per axis below.
    fetched = _fetch_current_week_snapshots(
        conn, now_utc, account_key=account_key, include_held=True,
        include_scope=True)
    if fetched is None:
        return None
    week_start_at, week_end_at, observations, week_scope = fetched
    if not observations:
        return None
    week_start_before_override = week_start_at

    # Mid-week reset override: shift week_start_at to the effective
    # reset moment and drop pre-reset samples so elapsed/remaining math
    # and spent_usd reflect the post-reset window only.
    week_start_at, observations = _apply_midweek_reset_override(
        conn, week_start_at, week_end_at, observations, now_utc=now_utc
    )

    if not observations:
        return None
    # The weekly axis. A `weekly_observation_held` row repeats an older weekly
    # reading under a newer capture instant, so every weekly quantity derived
    # below — `p_now`, the 24-hour anchor, `snapshot_count` and
    # `latest_snapshot_at` — is taken from genuinely observed rows alone.
    # Counting a held row would both stamp stale weekly evidence as fresh and
    # raise the confidence assessment on a sample that observed nothing.
    samples = [s for s in observations if not s[3]]
    if not samples:
        return None
    # The five-hour axis, which is why the read is held-inclusive: a held row
    # exists precisely because its five-hour reading GREW, so the newest
    # READING of either kind is the current five-hour percentage. It is
    # selected through the one shared selection (#825/#832 spec 4.7 revision
    # 7) under this read's own scope: the account, the week, `now_utc`, and
    # the mid-week reset's lower bound when the override applied. The newest
    # observation is not the answer, because a retired replica or a
    # weekly-only reading carries no five-hour value.
    five_hr = _current_week_five_hour_percent(
        conn, now_utc, week_scope, account_key=account_key,
        week_start_at=week_start_at,
        week_start_before_override=week_start_before_override)

    return week_start_at, week_end_at, samples, five_hr


def _load_forecast_inputs(
    conn: sqlite3.Connection,
    now_utc: dt.datetime,
    *,
    skip_sync: bool = False,
    use_weekref_cost_cache: bool = False,
    account_key: "str | None" = None,
    account_card=None,
) -> ForecastInputs | None:
    """Gather everything from the DB. Returns None if no current-week snapshot.

    When `skip_sync=True`, all JSONL-backed cost lookups skip the ingest pass
    and serve whatever is already in the cache (honors `forecast --no-sync`).

    ``account_key`` (#341, spec §3): ``None`` = the account-blind merged read
    (today's byte-identical behavior); a real key / ``unattributed`` scopes the
    current-week snapshot window, the live spend, and the $/1% derivation to that
    account (``forecast --account``).
    """
    c = _cctally()
    if account_card is not None:
        # #1230: The decorated dashboard has already selected the cycle,
        # including early re-anchors, and priced it. Never re-resolve its
        # reset on the merged path or mix in a later generation of samples.
        if account_key is None or account_card.account_key != account_key:
            raise ValueError("forecast account does not match its card")
        week_start_at, week_end_at = account_card.week_start_at, account_card.week_end_at
        p_now, latest_at = account_card.used_pct, account_card.latest_snapshot_at
        five_hr, spent_usd = account_card.five_hour_pct, account_card.spent_usd
        summary = account_card.forecast_sample_summary
        use_weekref_cost_cache = False  # no account axis on this cache
    else:
        selected = _forecast_week_observations(conn, now_utc, account_key=account_key)
        if selected is None:
            return None
        week_start_at, week_end_at, samples, five_hr = selected
        latest_at, p_now = samples[-1][:2]
        spent_usd = c._sum_cost_for_range(
            week_start_at, now_utc, mode="auto", skip_sync=skip_sync,
            account_key=account_key)
        summary = _forecast_sample_summary(samples, now_utc)
    snapshot_count, has_sample_ge_24h, p_24h_ago, t_24h = summary
    elapsed_hours = (now_utc - week_start_at).total_seconds() / 3600.0
    total_hours = (week_end_at - week_start_at).total_seconds() / 3600.0
    elapsed_fraction = max(0.01, min(0.99, elapsed_hours / total_hours if total_hours else 0.5))
    remaining_hours = max(0.0, (week_end_at - now_utc).total_seconds() / 3600.0)
    remaining_days = remaining_hours / 24.0

    # #661 S2 spec section 3.1. The ceiling correction is applied HERE,
    # before `ForecastInputs` is constructed, for two independent reasons:
    # `_compute_forecast` does not select the dollars-per-percent
    # denominator, so a kernel-only correction would leave the call below
    # raw; and the kernel computes the recent rate as a DIFFERENCE of the two
    # endpoints, so correcting only the current one would corrupt that
    # difference rather than fix it. Both endpoints are corrected together.
    p_now_corrected = corrected_percent_point(p_now)
    p_now_interval = corrected_percent_interval(p_now)
    p_24h_ago_corrected = corrected_percent_point(p_24h_ago)
    right_censored = p_now_corrected is None
    calibrated = _calibrated_week_detail(
        now_utc, week_start_at, week_end_at, account_key=account_key,
        stats_conn=conn)

    # Cache is warm for this invocation after the spent_usd lookup. Suppress
    # re-syncs in downstream cost lookups (trailing-4wk-median loop hits
    # _sum_cost_for_range once per historical week).
    dpp, dpp_source = _select_dollars_per_percent(
        conn, now_utc, week_start_at, p_now, spent_usd, skip_sync=True,
        use_weekref_cost_cache=use_weekref_cost_cache,
        account_key=account_key,
        p_now_corrected=p_now_corrected,
    )
    confidence, reasons = _assess_forecast_confidence(
        elapsed_hours, p_now, snapshot_count,
        has_sample_ge_24h=has_sample_ge_24h,
    )

    return ForecastInputs(
        now_utc=now_utc,
        week_start_at=week_start_at,
        week_end_at=week_end_at,
        elapsed_hours=elapsed_hours,
        elapsed_fraction=elapsed_fraction,
        remaining_hours=remaining_hours,
        remaining_days=remaining_days,
        p_now=p_now,
        five_hour_percent=five_hr,
        spent_usd=spent_usd,
        snapshot_count=snapshot_count,
        latest_snapshot_at=latest_at,
        p_24h_ago=p_24h_ago,
        t_24h_actual_hours=t_24h,
        dollars_per_percent=dpp,
        dollars_per_percent_source=dpp_source,
        confidence=confidence,
        low_confidence_reasons=reasons,
        p_now_corrected=p_now_corrected,
        p_now_interval=p_now_interval,
        p_24h_ago_corrected=p_24h_ago_corrected,
        right_censored=right_censored,
        calibrated_projection_pct=calibrated.projection_pct,
        calibrated_withheld_code=calibrated.code,
        calibrated_consumption_pct=calibrated.consumption_pct,
        calibrated_consumption_interval=(
            None if calibrated.consumption_pct is None
            else (calibrated.consumption_lo, calibrated.consumption_hi)),
        calibrated_headroom_pct=calibrated.headroom_pct,
    )


# (moved to bin/_lib_forecast.py, #279 S4 F2 — honest-imported at module top)


def _parse_forecast_targets(raw: str) -> list[int]:
    """Parse --targets '100,90' → [100, 90]. Validate 0 < n <= 200."""
    out: list[int] = []
    for tok in raw.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            n = int(tok)
        except ValueError as exc:
            raise ValueError(f"invalid --targets token: {tok!r}") from exc
        if not (0 < n <= 200):
            raise ValueError(f"--targets value out of range: {n}")
        out.append(n)
    if not out:
        raise ValueError("--targets produced no valid values")
    return out


TOOL_VERSION = "forecast-v1"  # Bumped on material JSON-schema changes.

#: `forecast --json`'s envelope version (#661 S2 spec section 3.5).
#:
#: Bumped from 1 because `final_percent_low`, `final_percent_high` and
#: `week_avg_projection_pct` changed from always-number to NULLABLE, and
#: because their meaning changed from raw-derived to corrected-derived.
#: `docs/cli-contract.md` classifies a changed value type and a changed value
#: meaning as breaking, and this change is both. The new corrected, interval,
#: censoring and basis keys are additive and would not on their own have
#: required a bump.
FORECAST_JSON_SCHEMA_VERSION = 2


def _build_forecast_json_payload(out: ForecastOutput) -> dict:
    """Dict shape for the forecast JSON endpoint and for the dashboard
    envelope's ``forecast.explain`` subtree (design spec §2.2).

    Pure function — no I/O, no clock reads."""
    i = out.inputs
    payload = {
        "week": {
            "start_at":         _iso_z(i.week_start_at),
            "end_at":           _iso_z(i.week_end_at),
            "elapsed_hours":    round(i.elapsed_hours, 3),
            "elapsed_fraction": round(i.elapsed_fraction, 4),
            "remaining_hours":  round(i.remaining_hours, 3),
            "remaining_days":   round(i.remaining_days, 3),
        },
        "current": {
            "weekly_percent":     round(i.p_now, 3),
            # #661 S2 spec section 3.1. `weekly_percent` stays the RAW
            # displayed reading; the two keys below state the ceiling-
            # corrected operand every rate and projection above is computed
            # from, so a consumer can re-derive them rather than re-deriving
            # from a number the kernel did not use. Both null when the
            # reading is right-censored.
            "weekly_percent_corrected": (
                None if i.p_now_corrected is None
                else round(i.p_now_corrected, 3)),
            "weekly_percent_interval": (
                None if i.p_now_interval is None
                else [i.p_now_interval[0], i.p_now_interval[1]]),
            "five_hour_percent":  (None if i.five_hour_percent is None
                                   else round(i.five_hour_percent, 3)),
            "spent_usd":          round(i.spent_usd, 6),
            "snapshot_count":     i.snapshot_count,
            "latest_snapshot_at": _iso_z(i.latest_snapshot_at),
        },
        "rates": {
            # #661 S2 spec section 3.2: a right-censored reading supplies no
            # rate either, so this nulls rather than dividing the displayed
            # value the model declares censored.
            "week_average_pct_per_hour":   (None if out.r_avg is None
                                            else round(out.r_avg, 6)),
            "recent_24h_pct_per_hour":     (None if out.r_recent is None
                                            else round(out.r_recent, 6)),
            "dollars_per_percent":         (
                None if i.dollars_per_percent is None
                else round(i.dollars_per_percent, 6)
            ),
            "dollars_per_percent_source":  i.dollars_per_percent_source,
        },
        "forecast": {
            # #661 S2 spec section 3.2: a right-censored reading has no point
            # estimate, so these three null rather than carrying a value the
            # observation cannot supply. `right_censored` is the additive
            # companion field that says which state the nulls mean.
            "final_percent_low":  (None if out.final_percent_low is None
                                   else round(out.final_percent_low, 3)),
            "final_percent_high": (None if out.final_percent_high is None
                                   else round(out.final_percent_high, 3)),
            "week_avg_projection_pct": (
                None if out.week_avg_projection_pct is None
                else round(out.week_avg_projection_pct, 3)),
            "right_censored":     bool(out.right_censored),
            # #661 S2 spec section 3.3: one named typed state per surface.
            "projection_basis":   out.projection_basis,
            "projection_code":    out.projection_code,
            # Why the CALIBRATED basis was not reached, as a member of the
            # quota kernel's closed `EVIDENCE_CODES` union; null when it was.
            # `projection_code` is the cause of a WITHHELD projection and
            # cannot carry this: falling back to the corrected meter is not a
            # withholding, and a surface that says nothing here is silently
            # falling back (spec section 1.1).
            "calibration_code":   i.calibrated_withheld_code,
            "projected_cap":      out.projected_cap,
            "cap_at":             (None if out.cap_at is None else _iso_z(out.cap_at)),
            "already_capped":     out.already_capped,
            "confidence":         i.confidence,
            "low_confidence_reasons": list(i.low_confidence_reasons),
        },
        "budget": [
            {
                "target_percent": b.target_percent,
                "pct_headroom":   (None if b.pct_headroom is None
                                   else round(b.pct_headroom, 3)),
                "dollars_per_day":(None if b.dollars_per_day is None
                                   else round(b.dollars_per_day, 6)),
                "percent_per_day":(None if b.percent_per_day is None
                                   else round(b.percent_per_day, 3)),
            }
            for b in out.budgets
        ],
        "meta": {
            "generated_at": _iso_z(i.now_utc),
            "tool_version": TOOL_VERSION,
        },
    }
    return payload


def _emit_forecast_json(out: ForecastOutput, *, extra: "dict | None" = None) -> str:
    # Stamp at the CLI boundary ONLY — never in _build_forecast_json_payload,
    # which also feeds the dashboard `explain` subtree (spec gate F3).
    payload = _build_forecast_json_payload(out)
    if extra:  # #341 R8 decoration (accountKey/accountLabel; empty unless --account)
        payload.update(extra)
    return json.dumps(
        _cctally().stamp_schema_version(
            payload, version=FORECAST_JSON_SCHEMA_VERSION),
        indent=2)


#: The sentence a withheld projection states in the terminal's wide register
#: (spec section 8). Keyed on `ForecastOutput.projection_code`, a member of
#: the quota kernel's closed `EVIDENCE_CODES` union.
_WITHHELD_PROJECTION_WORDING: dict = {
    "right-censored": "the meter reads at its cap, so consumption has no "
                      "upper bound",
    # The uncensored withholding: the corrected point, the elapsed span or
    # the remaining span is missing, so there is no pace to project along.
    "unavailable": "the week's window supplies no pace to project along",
    # RETAINED although `select_projection_basis` no longer emits it. Spec
    # section 3.6 reversed the zero-end withholding, but `projection_code`
    # is a wire field a dashboard tab can still be holding from an older
    # server across an `execvp`, and a code with no wording renders the
    # generic fallback where a specific sentence exists.
    "no-local-history": "no usage has been observed this week",
}


def _withheld_projection_wording(out: ForecastOutput) -> str:
    """Why the projection is absent, never a blank."""
    return _WITHHELD_PROJECTION_WORDING.get(
        out.projection_code, "the projection is unavailable")


def _render_forecast_status_line(out: ForecastOutput, color: bool) -> str:
    """Compact one-line status-line segment (spec §5)."""
    c = _cctally()
    def _c(s: str, code: str) -> str:
        return c._style_ansi(s, code, color)

    i = out.inputs
    # `already_capped` is the whole predicate here: `_compute_forecast` sets
    # it only in the right-censored branch. That is NOT the only branch that
    # nulls `final_percent_high` — the WITHHELD branch does too — so the
    # `low is None or high is None` arm below is what handles that shape, and
    # the two arms are disjoint rather than one subsuming the other.
    if out.already_capped:
        return _c("\u26a0 CAPPED", "31")       # red
    if i.confidence == "low":
        return _c("tracking\u2026", "2")       # dim
    low = out.final_percent_low
    high = out.final_percent_high
    if low is None or high is None:
        # A projection the kernel withheld without the meter being capped:
        # the corrected point, the elapsed span or the remaining span was
        # missing, which `_load_forecast_inputs` does not produce. This arm
        # therefore guards the KERNEL's contract rather than the loader's
        # current output \u2014 `_compute_forecast` may return this shape for any
        # caller-built inputs, and the arms below would `round(None)`.
        return _c("tracking\u2026", "2")       # dim
    low_disp = round(low)
    high_disp = round(high)
    pct_range = f"{low_disp}\u2013{high_disp}%"
    if high_disp >= 100:
        # Conservative (to-90%) budget for actionability.
        budget = next((b for b in out.budgets if b.target_percent == 90), None)
        if budget is None or budget.dollars_per_day is None:
            budget_str = ""
        else:
            budget_str = f" ${budget.dollars_per_day:.2f}/d"
        return _c(f"\u26a0 proj {pct_range}{budget_str}", "31")  # red
    if high_disp >= 90:
        return _c(f"proj {pct_range}", "33")  # yellow
    return _c(f"proj {pct_range}", "36")      # cyan


def _forecast_color_enabled(mode: str, stream) -> bool:
    """Resolve --color {auto,always,never} + NO_COLOR. Returns bool."""
    if mode == "never":
        return False
    if "NO_COLOR" in os.environ:
        return False
    if mode == "always":
        return True
    # auto
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


def _render_forecast_progress_bar(
    used: float, low: float, high: float,
    width: int, unicode_ok: bool, color: bool,
) -> list[str]:
    """Return list of rendered lines: axis labels, ticks, bar, 100%-caption.

    `width` is the usable character width inside the box (not counting outer
    border + 2-col padding). scale = max(100, high) so >100% zone is visible.
    """
    c = _cctally()
    scale = max(100.0, high)

    def _pos(v: float) -> int:
        return max(0, min(width, int(round((v / scale) * width))))

    i_used = _pos(used)
    i_low = _pos(low)
    i_high = _pos(high)
    i_100 = _pos(100.0)
    # _pos() can return `width` exactly when v == scale (i.e., when high<=100
    # so scale==100 and _pos(100)==width). Clamp for anything that INDEXES
    # into a width-sized list (cap_row below). The `idx < i_X` comparisons
    # in the bar loop work fine with an unclamped value.
    i_100 = min(width - 1, i_100)

    if unicode_ok:
        glyph_used = "\u2588"   # █
        glyph_low = "\u2593"    # ▓
        glyph_gap = "\u2592"    # ▒
        glyph_over = "\u2588"   # █ (red)
    else:
        glyph_used = "#"
        glyph_low = "="
        glyph_gap = "-"
        glyph_over = "#"

    bar_chars: list[str] = []
    for idx in range(width):
        if idx < i_used:
            ch = c._style_ansi(glyph_used, "32", color)      # green
        elif idx < i_low:
            ch = c._style_ansi(glyph_low, "33", color)       # yellow
        elif idx < i_high and idx < i_100:
            ch = c._style_ansi(glyph_gap, "33", color)       # yellow
        elif idx < i_100:
            ch = " "
        elif idx < i_high:
            ch = c._style_ansi(glyph_over, "31", color)      # red: >100 zone
        else:
            ch = " "
        bar_chars.append(ch)
    bar_line = "".join(bar_chars)

    # Axis: 0  25  50  75  100  >100 (when scale>100)
    ticks = [0, 25, 50, 75, 100] + ([int(scale)] if scale > 100 else [])
    axis_line = ["\u2500"] * width if unicode_ok else ["-"] * width
    label_slots = [" "] * width
    for t in ticks:
        pos = _pos(t)
        pos = min(width - 1, pos)
        axis_line[pos] = ("\u253c" if unicode_ok else "+")
        lbl = f"{t}%" if t > 0 else "0%"
        # Left-justify the label starting at pos; if the label would run past
        # the right edge (e.g. the 100% tick at width-1 would clip "100%" to
        # "1"), left-shift the label so it fits within [0, width).
        start = pos
        if pos + len(lbl) > width:
            start = max(0, width - len(lbl))
        for j, c in enumerate(lbl):
            if start + j < width:
                label_slots[start + j] = c
    axis_str = "".join(axis_line)
    label_str = "".join(label_slots)

    # 100% caption row: a "│" at i_100.
    cap_row = [" "] * width
    if 0 <= i_100 < width:
        cap_row[i_100] = "\u2502" if unicode_ok else "|"
    cap_str = "".join(cap_row)

    return [label_str, axis_str, bar_line, cap_str]


# #620 S1 D10: the four reason codes `_assess_forecast_confidence` and
# `_load_forecast_inputs` emit are a wire contract that `--json` consumers
# read, so they are unchanged. What changed is that the terminal used to
# print them verbatim into a line a person reads. The mapping is a render
# step, and it stays in this I/O layer; moving cause classification beside
# the predicate in `_lib_forecast.py` buys nothing without a cause enum,
# which is S2's.
_FORECAST_CONFIDENCE_WORDING = {
    "elapsed_hours<24": "less than 24 hours into the week",
    "percent<2": "under 2% of quota used so far",
    "snapshots<3": "fewer than 3 usage snapshots",
    "no_sample_ge_24h": "no snapshot at least 24 hours old",
}


def _forecast_confidence_wording(reasons) -> str:
    """Render low-confidence reason codes as human wording.

    An unrecognised code falls back to the code itself rather than being
    dropped. Dropping it would render an empty parenthetical that states no
    cause at all, which is worse than an unfamiliar token: a code nobody
    recognises is still a fact about why the forecast is thin.
    """
    return ", ".join(
        _FORECAST_CONFIDENCE_WORDING.get(code, code) for code in reasons
    )


def _wrap_panel_text(text: str, width: int, indent: str = "  ") -> list[str]:
    """Break one statement into panel rows of at most ``width`` characters.

    ``_render_forecast_terminal``'s ``_row`` pads to a fixed width and never
    truncates, so a statement longer than the row runs past the frame's right
    border. Human confidence wording is longer than the machine codes it
    replaced and up to four reasons can fire at once, so the statement is laid
    across as many rows as it needs. Nothing is dropped and nothing is
    truncated: a single word longer than the row still gets its own row and
    overruns, which is the honest outcome for an unrecognised reason code.
    """
    words = text.split(" ")
    rows: list[str] = []
    current = ""
    prefix = ""
    for word in words:
        candidate = f"{current} {word}" if current else f"{prefix}{word}"
        if current and len(candidate) > width:
            rows.append(current)
            prefix = indent
            current = f"{prefix}{word}"
        else:
            current = candidate
    if current:
        rows.append(current)
    return rows or [text]


def _render_forecast_terminal(out: "ForecastOutput", args, color: bool) -> str:
    """Full box-frame terminal render (spec §4)."""
    c = _cctally()
    i = out.inputs
    unicode_ok = c._supports_unicode_stdout()

    # Outer frame width: 60 cols inner by default; expand up to terminal width.
    try:
        term_w = os.get_terminal_size().columns
    except OSError:
        term_w = 80
    inner_w = max(56, min(78, term_w - 2))

    def _box_top() -> str:
        return ("\u256d" + "\u2500" * inner_w + "\u256e") if unicode_ok else ("+" + "-" * inner_w + "+")

    def _box_bot() -> str:
        return ("\u2570" + "\u2500" * inner_w + "\u256f") if unicode_ok else ("+" + "-" * inner_w + "+")

    def _box_mid() -> str:
        return ("\u251c" + "\u2500" * inner_w + "\u2524") if unicode_ok else ("+" + "-" * inner_w + "+")

    def _row(text: str) -> str:
        # Row width must match border width (inner_w + 2).
        # Layout: border + " " + text + pad + border → 3 + text + pad == inner_w + 2,
        # so pad = inner_w - 1 - len(text).
        border = "\u2502" if unicode_ok else "|"
        pad = inner_w - 1 - len(c._ANSI_ESC_RE.sub("", text))
        pad = max(0, pad)
        return border + " " + text + " " * pad + border

    # ── Panel 1: title
    # cmd_forecast attaches the resolved zone (ZoneInfo or None for "local")
    # via args._resolved_tz. None means "host local"; bare astimezone() honors it.
    # Times pass through format_display_dt so a zone-label suffix tells the user
    # whether "Mon 5PM" is local or UTC \u2014 without the suffix, --tz handling was
    # silent on the rendered terminal text.
    tz_render = getattr(args, "_resolved_tz", None)
    fmt_dt = lambda d: c.format_display_dt(  # noqa: E731
        d, tz_render, fmt="%a %-I%p", suffix=True
    )
    title = c._style_ansi("Subscription Forecast", "36", color)
    # %b %-d sites carry suffix for symmetry with fmt_dt \u2014 Option A from the
    # localize-datetime-display reviewer: "Replace each _localize().strftime()
    # with format_display_dt(...suffix=True)".
    subtitle = (f"Week {c.format_display_dt(i.week_start_at, tz_render, fmt='%b %-d', suffix=True)} "
                f"\u2192 {c.format_display_dt(i.week_end_at, tz_render, fmt='%b %-d', suffix=True)}  "
                f"(resets {fmt_dt(i.week_end_at)}, {i.remaining_days:.1f}d remaining)")

    # ── Panel 2: used / forecast / bar
    used_line = f"Used     {i.p_now:.1f}%   ${i.spent_usd:.2f}"
    # Only the low-confidence branch can need continuation rows.
    forecast_extra_lines: list[str] = []
    if out.already_capped:
        forecast_line = c._style_ansi(
            f"\u26a0 CAPPED at {i.p_now:.1f}% \u2014 reset {fmt_dt(i.week_end_at)} "
            f"({i.remaining_days:.1f}d)", "31", color)
    elif i.confidence == "low":
        reasons = _forecast_confidence_wording(i.low_confidence_reasons)
        # `_row` fits `inner_w - 1` characters; one short of that keeps the
        # single trailing space every other row in the panel has.
        conf_rows = _wrap_panel_text(
            f"\u26a0 LOW CONF \u2014 insufficient data ({reasons})",
            inner_w - 2,
        )
        forecast_line = c._style_ansi(conf_rows[0], "33", color)
        forecast_extra_lines = [
            c._style_ansi(row, "33", color) for row in conf_rows[1:]
        ]
    elif out.final_percent_high is None or out.final_percent_low is None:
        # A projection the kernel withheld without the meter being capped —
        # today, a week with no observed usage. Through `_load_forecast_inputs`
        # that reading also trips `percent<2` and the LOW CONF arm above
        # catches it, so this arm guards the KERNEL's contract rather than the
        # loader's current output: the rounding below would `round(None)` for
        # any caller-built inputs in that state.
        forecast_line = c._style_ansi(
            f"Forecast withheld — {_withheld_projection_wording(out)}",
            "33", color)
    else:
        low, high = out.final_percent_low, out.final_percent_high
        low_rnd = round(low)
        high_rnd = round(high)
        high_disp = ">999%" if high > 999 else f"{high_rnd}%"
        glyph_color = "31" if high_rnd >= 100 else ("33" if high_rnd >= 90 else "32")
        warn = ""
        if high_rnd >= 100:
            warn = c._style_ansi(" \u26a0 may cap", "31", color)
        elif high_rnd >= 90:
            warn = c._style_ansi(" approaching 100%", "33", color)
        forecast_line = c._style_ansi(
            f"Forecast {low_rnd}%\u2013{high_disp}", glyph_color, color) + warn

    # A withheld projection collapses the bar's projection band onto the
    # observed reading, so the bar shows what was measured and draws no
    # forecast region at all (#661 S2 spec section 3.2).
    bar_lines = _render_forecast_progress_bar(
        used=i.p_now,
        low=(i.p_now if out.final_percent_low is None
             else out.final_percent_low),
        high=(i.p_now if out.final_percent_high is None
              else out.final_percent_high),
        width=inner_w - 2,
        unicode_ok=unicode_ok,
        color=color,
    )

    # ── Panel 3: budget
    budget_header = f"Daily budget \u2014 {i.remaining_days:.1f} days remaining"
    budget_rows = []
    for b in out.budgets:
        if b.dollars_per_day is None:
            # `past target` is the only cause reachable here. The other cause
            # of a `None` budget — no rate observed — cannot arrive: this
            # panel renders only when `confidence != "low"`, and `p_now == 0`
            # always sets `percent<2`, which is a low-confidence input.
            budget_rows.append(f"  to {b.target_percent:>3}%    \u2014 past target")
        else:
            budget_rows.append(
                f"  to {b.target_percent:>3}%    ${b.dollars_per_day:>6.2f}/day"
                f"    {b.percent_per_day:>5.1f}%/day")

    # ── Footer
    footer_bits = []
    footer_bits.append(c._style_ansi(
        "rate source: "
        + dollars_per_percent_source_label(i.dollars_per_percent_source),
        "2", color))
    if out.cap_at is not None:
        # format_display_dt: zone-label suffix disambiguates --tz vs host-local
        # in the rendered footer (matches the reset-chip subtitle).
        cap_str = c.format_display_dt(
            out.cap_at, tz_render, fmt="%a %-I:%M%p", suffix=True,
        )
        footer_bits.append(c._style_ansi(f"\u26a0 projected cap: {cap_str}", "31", color))
    footer = "    ".join(footer_bits)

    lines: list[str] = []
    lines.append(_box_top())
    lines.append(_row(title))
    lines.append(_row(c._style_ansi(subtitle, "2", color)))
    lines.append(_box_mid())
    lines.append(_row(used_line))
    lines.append(_row(forecast_line))
    for extra_line in forecast_extra_lines:
        lines.append(_row(extra_line))
    lines.append(_row(""))
    for bl in bar_lines:
        lines.append(_row(bl))
    if not out.already_capped and i.confidence != "low":
        lines.append(_box_mid())
        lines.append(_row(budget_header))
        lines.append(_row(""))
        for br in budget_rows:
            lines.append(_row(br))
    lines.append(_box_bot())
    lines.append("  " + footer)

    # --explain footer
    if getattr(args, "explain", False):
        r_rec = "\u2014" if out.r_recent is None else f"{out.r_recent:.3f}%/h"
        r_av = "\u2014" if out.r_avg is None else f"{out.r_avg:.3f}%/h"
        lines.append(c._style_ansi(
            f"  r_avg={r_av} \u00b7 r_recent={r_rec} \u00b7 "
            f"{i.snapshot_count} snapshots \u00b7 $/1% source={i.dollars_per_percent_source}",
            "2", color))

    return "\n".join(lines)


# A trend row is marked partial when its span falls short of the nominal
# subscription week by more than this. The tolerance absorbs the
# hour-boundary normalisation applied to Anthropic's reset jitter, so an
# ordinary week normalised by up to an hour is never marked (#620 S1 D9).
_REPORT_PARTIAL_WEEK_TOLERANCE = dt.timedelta(hours=1)
_REPORT_NOMINAL_WEEK = dt.timedelta(days=7)
_REPORT_PARTIAL_MARK = "~"
_REPORT_PARTIAL_LEGEND = (
    "~ marks a week shorter than the nominal 7 days, so its $ / 1% is not "
    "directly comparable with a full week's."
)


def _report_row_is_partial_week(row: "dict") -> bool:
    """True when this trend row's `[start, end)` span is short of a full
    subscription week by more than the jitter tolerance (#620 S1 D9).

    A row that does not carry both exact bounds is NOT marked: the span is
    unknown, and marking on a guess would assert something the data does not
    support. Absent weeks stay omitted, exactly as before.
    """
    start_iso = row.get("weekStartAt")
    end_iso = row.get("weekEndAt")
    if not start_iso or not end_iso:
        return False
    try:
        start = parse_iso_datetime(start_iso, "report row weekStartAt")
        end = parse_iso_datetime(end_iso, "report row weekEndAt")
    except (TypeError, ValueError):
        return False
    return (end - start) < (_REPORT_NOMINAL_WEEK - _REPORT_PARTIAL_WEEK_TOLERANCE)


def render_report_terminal(payload: "dict", *, tz) -> str:
    """Render the report's current-week and trend tables (#620 S1 D7).

    A pure function over the report's own JSON payload — the exact object
    `cmd_report` emits under `--json`. It was inline in `cmd_report`, which
    meant the all-source path had no way to reach it: `_render_claude_terminal`
    fell back to `_legacy_claude_totals`, which reads a `totals` object this
    payload does not have, so `report --source all` printed two lines and the
    literal `Data available.` while `report` alone printed the whole report.

    Teaching `_legacy_claude_totals` this payload's shape was rejected: it
    would reduce a rich two-table report to a misleading one-line total.
    """
    c = _cctally()
    current_row = payload.get("current")
    trend = payload.get("trend") or []
    blocks: "list[str]" = []

    if current_row is not None:
        week_window = c._format_week_window(
            current_row.get("weekStartDate"),
            current_row.get("weekEndDate"),
            current_row.get("weekStartAt"),
            current_row.get("weekEndAt"),
            tz=tz,
        )
        wp = current_row["weeklyPercent"]
        wc = current_row["weeklyCostUSD"]
        dpp = current_row["dollarsPerPercent"]
        blocks.append(
            c._boxed_table(
                ["Week Window", "Usage %", "Cost USD", "$ / 1%"],
                [[
                    week_window,
                    f"{wp:.2f}%" if wp is not None else "n/a",
                    f"${wc:.6f}" if wc is not None else "n/a",
                    f"${dpp:.6f}" if dpp is not None else "n/a",
                ]],
                ["left", "right", "right", "right"],
            )
        )
        blocks.append("")

    blocks.append("Trend:")
    headers = [
        "#",
        "Week Window",
        "Usage %",
        "Cost USD",
        "$ / 1%",
        "As Of",
        "Usage Captured",
        "Cost Captured",
    ]
    display_trend = sorted(
        trend,
        key=c._trend_row_recency_seconds,
        reverse=True,
    )
    table_rows: list[list[str]] = []
    any_partial = False
    for idx, row in enumerate(display_trend, start=1):
        percent = "n/a" if row["weeklyPercent"] is None else f"{row['weeklyPercent']:.2f}%"
        cost = "n/a" if row["weeklyCostUSD"] is None else f"${row['weeklyCostUSD']:.6f}"
        dpp = "n/a" if row["dollarsPerPercent"] is None else f"${row['dollarsPerPercent']:.6f}"
        week_window = c._format_week_window(
            row.get("weekStartDate"),
            row.get("weekEndDate"),
            row.get("weekStartAt"),
            row.get("weekEndAt"),
            tz=tz,
        )
        # The marker rides in the `#` column so no new column is added and a
        # table of full weeks keeps its bytes apart from that column's width.
        partial = _report_row_is_partial_week(row)
        any_partial = any_partial or partial
        index_cell = f"{_REPORT_PARTIAL_MARK}{idx}" if partial else str(idx)
        table_rows.append(
            [
                index_cell,
                week_window,
                percent,
                cost,
                dpp,
                c._format_ts_compact(row.get("asOf"), tz=tz),
                c._format_ts_compact(row.get("usageCapturedAt"), tz=tz),
                c._format_ts_compact(row.get("costCapturedAt"), tz=tz),
            ]
        )

    blocks.append(
        c._boxed_table(
            headers,
            table_rows,
            aligns=[
                "right",
                "left",
                "right",
                "right",
                "right",
                "left",
                "left",
                "left",
            ],
            color_header=True,
        )
    )
    # The legend renders only when a marked row exists, so a full-week table
    # gains no line at all.
    if any_partial:
        blocks.append(_REPORT_PARTIAL_LEGEND)
    return "\n".join(blocks)


def cmd_report(args: argparse.Namespace) -> int:
    c = _cctally()
    c._share_validate_args(args)
    # #341 --account: resolve the render filter (provider=claude; fail closed
    # with exit 3 when the entry cache is unavailable, since reset-affected
    # weeks live-compute cost from session_entries). None = merged / byte-stable.
    acct_key, acct_exit = c.resolve_account_filter(args, "claude", needs_cache=True)
    if acct_exit is not None:
        return acct_exit
    _acct_fields = c.account_json_fields(acct_key)  # #341 R8 (empty unless --account)
    if args.sync_current:
        sync_ns = argparse.Namespace(
            week_start=None,
            week_end=None,
            week_start_name=args.week_start_name,
            mode=args.mode,
            offline=args.offline,
            project=args.project,
            json=False,
            quiet=True,
        )
        c.cmd_sync_week(sync_ns)

    config = c.load_config()
    tz = c.resolve_display_tz(args, config)
    args._resolved_tz = tz
    week_start_name = get_week_start_name(config, args.week_start_name)

    # #787 / #861 AD21: each statement is one read unit, so no stats
    # session is held across the report's computation and rendering.
    conn = _store_access.statement_reader("stats")
    try:
        _rep_acct_pred = "" if acct_key is None else " WHERE account_key = ?"
        _rep_acct_p = () if acct_key is None else (acct_key,)
        latest_usage = conn.execute(
            "SELECT * FROM weekly_usage_snapshots" + _rep_acct_pred +
            " ORDER BY captured_at_utc DESC, id DESC LIMIT 1",
            _rep_acct_p,
        ).fetchone()
        if latest_usage is not None:
            date_str = latest_usage["week_start_date"]
            # SCOPED to the requesting account (#834 S2, #837). The latest
            # usage row above is already account-scoped, so resolving its
            # boundary account-blind handed the current week the window the
            # EARLIEST-capturing account established.
            canon_start, canon_end = c._get_canonical_boundary_for_date(
                conn, date_str, account_key=acct_key)
            current_ref = make_week_ref(
                week_start_date=date_str,
                week_end_date=latest_usage["week_end_date"],
                week_start_at=canon_start,
                week_end_at=canon_end,
            )
        else:
            now_local = dt.datetime.now().astimezone(tz)
            current_start, current_end = compute_week_bounds(now_local, week_start_name)
            current_ref = make_week_ref(
                week_start_date=current_start.isoformat(),
                week_end_date=current_end.isoformat(),
            )

        # Bug D (v1.7.2 round-4): when an in-place credit event exists for
        # the current subscription week, `_apply_reset_events_to_weekrefs`
        # synthesizes a pre-credit ref alongside the post-credit one (both
        # share `WeekRef.key`). The live "current week" segment is the
        # POST-credit one (its `week_start_at` was shifted to the
        # effective reset moment). Route `current_ref` through the same
        # override so its `week_start_at` reflects the post-credit start;
        # this lets the per-row match below disambiguate the synthesized
        # earlier refs from the live one via both `key` AND `week_start_at`.
        # Order contract from `_apply_reset_events_to_weekrefs`: the output is
        # NEWEST-FIRST, so the live segment is at index 0 and every earlier
        # segment follows it in descending order. #750 S3 made the applier
        # N-ary, so index 1 is the segment before the live one rather than
        # "the pre-credit ref" — a week credited twice puts a middle segment
        # there. Only index 0 is read here. Non-credit weeks return the
        # single input ref unchanged, so this is a no-op on the common
        # path.
        # SCOPED to the requesting account (#750 S3, Unit B review). The match
        # below disambiguates the live segment by `week_start_at`, so a merged
        # read lets ANOTHER account's cut shift that value and the current-week
        # row is then misidentified. `acct_key` is None without `--account`,
        # which is the explicit merged read this call always made.
        _adjusted_current = c._apply_reset_events_to_weekrefs(
            conn, [current_ref], account_key=acct_key)
        if _adjusted_current:
            current_ref = _adjusted_current[0]

        weeks = c.get_recent_weeks(conn, max(1, args.weeks), account_key=acct_key)
        if not weeks:
            # Format-aware empty path mirrors cmd_forecast:18578-18629 — a
            # fresh install requesting `report --format html` should emit a
            # uniformly-shaped artifact, not a free-form "No data yet"
            # sentence the share consumer can't parse.
            if getattr(args, "format", None):
                display_tz_str = c._share_display_tz_label(tz)
                # Anchor the period_label on the current subscription
                # week so the artifact's subtitle is meaningful (the
                # week the report WOULD describe if data existed).
                # `_command_as_of()` honors CCTALLY_AS_OF — keeps the
                # period_label coherent with `generated_at` (which goes
                # through `_share_now_utc` from the same env hook) so
                # fixture goldens don't drift when the harness host's
                # wall-clock day rolls past CCTALLY_AS_OF.
                now_local = _command_as_of().astimezone(tz)
                ws_d, we_d = compute_week_bounds(now_local, week_start_name)
                # Grounded in the zone the period is LABELLED with, not in
                # `now_local.tzinfo` (#503 S2 D7). That attribute is the
                # fixed offset in force right now, so a week that began
                # under a different DST offset was anchored an hour away
                # from its own midnight and could state the previous day.
                ws_dt = c._share_ground_civil_date(ws_d, tz)
                we_dt = c._share_ground_civil_date(
                    we_d + dt.timedelta(days=1), tz)
                snap = c._build_report_snapshot(
                    c.TrendView(),
                    period_start=ws_dt,
                    period_end=we_dt,
                    display_tz=display_tz_str,
                    version=c._share_resolve_version(),
                )
                c._share_render_and_emit(snap, args)
                return 0
            if args.json:
                _empty = {"current": None, "trend": []}
                _empty.update(_acct_fields)  # #341 R8 decoration
                payload = c.stamp_schema_version(_empty)
                sink = getattr(args, "_source_result_sink", None)
                if sink is not None:
                    sink(payload)
                else:
                    print(json.dumps(payload, indent=2))
            else:
                print("No data yet. Add record-usage to your status line script (see record-usage --help).")
            return 0

        # Build the unified trend view (spec §5.4). `build_trend_view`
        # owns the per-row construction, including:
        # - get_latest_usage_for_week with split-key as_of_utc pinning
        #   for credited weeks (Bug D / round-3 Bug B parity)
        # - _week_ref_has_reset_event → _compute_cost_for_weekref bypass
        #   for reset-affected weeks
        # - freshness sub-dict derivation
        # - 3-sample-rule average
        # Note: build_trend_view returns rows oldest-first (chronological);
        # cmd_report's JSON contract is newest-first to mirror
        # get_recent_weeks's order — we reverse below.
        # #1195 6.9: a reset-affected week live-computes its cost through
        # the Claude sync; a cache.db busy there refuses (exit 3).
        with c.claude_totals_boundary():
            view = c.build_trend_view(
                conn, now_utc=_command_as_of(), n=args.weeks,
                display_tz=tz, account_key=acct_key)
        # Serialize TuiTrendRow → today's camelCase keys. Order:
        # newest-first (matches the prior cmd_report behavior).
        # Map week_start_date → original WeekRef ISO strings so the
        # JSON serialization preserves the snapshot-stored tz format
        # (`+00:00` for UTC-anchored weeks) — TuiTrendRow's datetime
        # form re-localizes via parse_iso_datetime, which would emit
        # `+03:00` on a UTC+3 host and break byte-stability.
        #
        # Index by ``(week_start_date_iso, week_start_at_utc_instant)``
        # so ``_row_to_dict`` resolves a row's original WeekRef ISO
        # strings in O(1) — credited weeks share ``week_start_date`` so
        # the UTC-instant disambiguates them. The lookup key matches the
        # row-side derivation in ``_row_to_dict`` (UTC instant from the
        # parsed datetime).
        week_iso_by_key: dict[tuple[str, dt.datetime],
                              tuple[str | None, str | None]] = {}
        for wr in weeks:
            if wr.week_start_at is None:
                continue
            try:
                wr_utc = parse_iso_datetime(
                    wr.week_start_at, "wr.week_start_at",
                ).astimezone(dt.timezone.utc)
            except ValueError:
                continue
            week_iso_by_key[(wr.week_start.isoformat(), wr_utc)] = (
                wr.week_start_at,
                wr.week_end_at,
            )

        def _row_to_dict(r):
            # Match this row's WeekRef by (week_start_date, UTC instant
            # of parsed week_start_at) — credited weeks share
            # week_start_date so we disambiguate via the UTC instant.
            wsd_str = (
                r.week_start_date.isoformat() if r.week_start_date else None
            )
            ws_at = ws_at_end = None
            if wsd_str is not None and r.week_start_at is not None:
                r_utc = r.week_start_at.astimezone(dt.timezone.utc)
                hit = week_iso_by_key.get((wsd_str, r_utc))
                if hit is not None:
                    ws_at, ws_at_end = hit

            d: dict[str, Any] = {
                "weekStartDate": wsd_str,
                "weekEndDate": (
                    r.week_end_date.isoformat() if r.week_end_date else None
                ),
                "weekStartAt": ws_at,
                "weekEndAt": ws_at_end,
                "weeklyPercent": r.used_pct,
                "weeklyCostUSD": (
                    round(r.weekly_cost_usd, 9)
                    if r.weekly_cost_usd is not None else None
                ),
                "dollarsPerPercent": (
                    round(r.dollars_per_percent, 9)
                    if r.dollars_per_percent is not None else None
                ),
                "usageCapturedAt": r.usage_captured_at,
                "costCapturedAt": r.cost_captured_at,
                "asOf": r.as_of,
                "rangeStartIso": r.range_start_iso,
                "rangeEndIso": r.range_end_iso,
            }
            if r.freshness:
                d["freshness"] = r.freshness
            return d

        # view.rows is oldest-first; reverse for cmd_report's newest-first
        # JSON contract. Also need WeekRef-based current_row matching —
        # use weekRef key + week_start_at to disambiguate credited weeks.
        # We re-walk the original `weeks` list to map (key, week_start_at)
        # → the corresponding dict row.
        trend: list[dict[str, Any]] = []
        current_row: dict[str, Any] | None = None
        # `view.rows` order = chrono asc (oldest first). Build trend in
        # the reverse order (newest first) to match the historical
        # cmd_report contract.
        # The view's TuiTrendRow doesn't carry WeekRef.key directly; we
        # use (week_start_date, week_start_at) for the match — week_start_at
        # in TuiTrendRow is a parsed datetime, and current_ref carries
        # ISO strings.
        for r in reversed(view.rows):
            row = _row_to_dict(r)
            trend.append(row)
            # Match against current_ref. Compare by week_start ISO date
            # AND week_start_at ISO string.
            week_start_at_iso = row["weekStartAt"]
            if (
                r.week_start_date is not None
                and r.week_start_date.isoformat() == current_ref.key
                and week_start_at_iso == current_ref.week_start_at
            ):
                current_row = row

        if current_row is None and trend:
            current_row = trend[0]

        output = {
            "current": current_row,
            "trend": trend,
            "weekStartRule": week_start_name,
            # Honor the CCTALLY_AS_OF testing hook (matches cache-report's
            # generatedAt, #279 S7 W6) — real behavior is unchanged since
            # _command_as_of() returns wall-clock when the hook is unset, but the
            # field becomes deterministic under the hook so report --json is
            # golden-testable.
            "generatedAt": now_utc_iso(now_utc=_command_as_of()),
            "currentWeek": {
                "weekStartDate": current_ref.week_start.isoformat(),
                "weekEndDate": current_ref.week_end.isoformat() if current_ref.week_end else None,
                "weekStartAt": current_ref.week_start_at,
                "weekEndAt": current_ref.week_end_at,
            },
        }

        if args.detail:
            milestone_rows = c.get_milestones_for_week(
                conn, current_ref.week_start.isoformat(), account_key=acct_key)
            # #1279: a report that shows no milestones searches for no sessions
            # either. `--source all` calls this handler for its JSON whatever
            # the user asked for, so it says itself whether it shows them.
            sessions = c.milestone_disclosure(
                milestone_rows if not getattr(args, "format", None)
                and getattr(args, "_shows_milestones", True) else ())
            output["milestones"] = [
                {
                    "percentThreshold": int(m["percent_threshold"]),
                    "cumulativeCostUSD": round(float(m["cumulative_cost_usd"]), 9),
                    "marginalCostUSD": round(float(m["marginal_cost_usd"]), 9) if m["marginal_cost_usd"] is not None else None,
                    "capturedAt": m["captured_at_utc"],
                    **sessions.row_keys(index),
                }
                for index, m in enumerate(milestone_rows)
            ]
            output.update(sessions.payload_keys())

        # Shareable-reports gate: --format short-circuits the terminal/JSON
        # paths. The mutex in `_add_share_args` guarantees --format and
        # --json are not both set, so checking --format first is unambiguous.
        # Snapshot rows are reversed to ascending chronological order so
        # the line chart trends left->right with time (`get_recent_weeks`
        # returns newest-first; `trend` mirrors that order).
        if getattr(args, "format", None):
            # Note: --detail is a no-op under --format (snapshot focuses on
            # the headline weekly-trend table + chart; per-percent milestone
            # detail isn't in the share spec scope). Same convention applies
            # to other share-enabled subcommands (cmd_daily's --breakdown,
            # etc.).
            #
            # `view.rows` is already chronological (oldest-first), the
            # order the chart needs. period_start / period_end derived
            # from the view's oldest / newest rows.
            if view.rows:
                first_r = view.rows[0]
                last_r = view.rows[-1]
                first_wsd = (
                    first_r.week_start_date.isoformat()
                    if first_r.week_start_date else None
                )
                last_wed = (
                    last_r.week_end_date.isoformat()
                    if last_r.week_end_date else first_wsd
                )
                period_start = c._share_parse_date_to_dt(first_wsd, tz)
                period_end = c._share_parse_date_to_dt(last_wed, tz)
            else:
                period_start = period_end = c._share_now_utc()
            display_tz_str = c._share_display_tz_label(tz)
            snap = c._build_report_snapshot(
                view,
                period_start=period_start,
                period_end=period_end,
                display_tz=display_tz_str,
                version=c._share_resolve_version(),
            )
            c._share_render_and_emit(snap, args)
            return 0

        if args.json:
            output.update(_acct_fields)  # #341 R8 decoration
            payload = c.stamp_schema_version(output)
            sink = getattr(args, "_source_result_sink", None)
            if sink is not None:
                sink(payload)
            else:
                print(json.dumps(payload, indent=2))
            return 0

        print(render_report_terminal(output, tz=tz))

        if args.detail:
            if milestone_rows:
                print()
                print("Percent breakdown (current week):\n")
                # #750 S3 Unit C (issue #738). This table is a SECOND surface
                # over the same rows, with its own column set and its own bare
                # `n/a`, so it had the same defect and shipping the disclosure
                # on only one of the two would leave the issue half fixed. The
                # classifier is C1's, reached on the namespace — the predicate
                # has one home. It groups by `(account_key, reset_event_id)`
                # itself, which matters here because this table is NOT
                # segment-filtered and renders every epoch of the week.
                gap_disclosure = c.classify_observation_gaps(milestone_rows)
                notes = (c.observation_gap_notes(gap_disclosure, tz=tz)
                         + sessions.notes(milestone_rows))
                for note in notes:
                    print(note)
                if notes:
                    print()
                m_headers = ["#", "Threshold", "Cumulative Cost", "Marginal Cost"]
                m_rows: list[list[str]] = []
                for idx, m in enumerate(milestone_rows, start=1):
                    pct = f"{int(m['percent_threshold'])}%"
                    cum = c._fmt_usd_accounting(float(m['cumulative_cost_usd']), 6)
                    marg = c.observation_gap_marginal_cell(
                        m["marginal_cost_usd"],
                        withheld=(idx - 1) in gap_disclosure.withheld_indexes,
                    )
                    m_rows.append([str(idx), pct, cum, marg])
                print(c._boxed_table(m_headers, m_rows, ["right", "right", "right", "right"]))

        return 0
    finally:
        conn.close()


def cmd_forecast(args: argparse.Namespace) -> int:
    """`cmd_forecast` with its stats connection closed on every return
    (#787 / #861 D10: the connection used to be left open)."""
    with contextlib.ExitStack() as stack:
        return _cmd_forecast_body(args, stack)


def _cmd_forecast_body(args: argparse.Namespace, stack) -> int:
    """Project current-week usage to reset boundary. Emit terminal report,
    JSON, or status-line one-liner. See docs/commands/forecast.md.
    """
    c = _cctally()
    c._share_validate_args(args)
    if args.json and args.status_line:
        print("forecast: --json and --status-line are mutually exclusive",
              file=sys.stderr)
        # cctally-native usage error → exit 2 (docs/cli-contract.md; #279 S6 W2).
        return 2

    # Resolve display tz via the unified --tz / config.display.tz pipeline.
    # The renderer reads it back from args._resolved_tz.
    config = c.load_config()
    args._resolved_tz = c.resolve_display_tz(args, config)

    try:
        targets = _parse_forecast_targets(args.targets)
    except ValueError as exc:
        print(f"forecast: {exc}", file=sys.stderr)
        # cctally-native usage error → exit 2 (docs/cli-contract.md; #279 S6 W2).
        return 2

    # #341 --account: resolve the render filter (provider=claude; fail closed
    # with exit 3 when the entry cache is unavailable, since current-week spend
    # comes from session_entries). None = merged / byte-stable.
    acct_key, acct_exit = c.resolve_account_filter(args, "claude", needs_cache=True)
    if acct_exit is not None:
        return acct_exit
    _acct_fields = c.account_json_fields(acct_key)  # #341 R8 (empty unless --account)

    now_utc = _resolve_forecast_now(args.as_of)
    # #787 / #861 AD21: per-statement read units over stats (the cache
    # refresh stays in get_entries' owner phase).
    conn = _store_access.statement_reader("stats")
    # Cache sync is gated inside get_entries(..., skip_sync=args.no_sync); no
    # sync_cache(conn) here — that prior call ran on the stats DB connection
    # (wrong conn) and was a no-op for the real cache anyway.

    # Route through ``build_forecast_view`` (issue #57). The View is the
    # kernel-pattern wrapper; ``view.output`` carries the existing
    # ``ForecastOutput`` math result so every downstream renderer here
    # (text / JSON / status-line / share) reuses the same projection,
    # verdict, budgets, and per-method rate fields without recomputing.
    with c.claude_totals_boundary():  # #1195 6.9: a busy refuses (exit 3)
        view = c.build_forecast_view(
            conn, now_utc=now_utc, targets=tuple(targets),
            skip_sync=args.no_sync, display_tz=args._resolved_tz,
            account_key=acct_key,
        )
    inputs = view.output.inputs if view.output is not None else None
    if inputs is None:
        # No snapshot for the current week.
        if getattr(args, "format", None):
            # Shareable-reports empty-data path: emit a "no data" snapshot
            # rather than a free-form text message so consumers of the share
            # output (md / html / svg) get a uniformly-shaped artifact.
            #
            # Compute the real subscription-week boundaries from config
            # rather than collapsing to a 0-duration `now → now` window —
            # the period_label in the artifact's subtitle is meaningful
            # (the week the forecast WOULD describe if data existed).
            # Lift the `dt.date` boundaries from `compute_week_bounds`
            # to tz-aware datetimes anchored on local midnight so the
            # PeriodSpec stays consistent with sibling builders.
            tz = getattr(args, "_resolved_tz", None)
            display_tz_str = c._share_display_tz_label(tz)
            week_start_name = get_week_start_name(
                config, getattr(args, "week_start_name", None)
            )
            ws_date, we_date = compute_week_bounds(now_utc, week_start_name)
            # Grounded in the zone `display_tz_str` names (#503 S2 D7). It
            # used to be host-local, which disagrees with the label
            # whenever `display.tz` names another zone.
            _res_tz = getattr(args, "_resolved_tz", None)
            week_start_dt = c._share_ground_civil_date(ws_date, _res_tz)
            week_end_dt = c._share_ground_civil_date(
                we_date + dt.timedelta(days=1), _res_tz)
            # Pass `low_conf=False` + explicit notes: the issue is "no data
            # recorded yet," not "thin data." LOW CONF would mislead the
            # reader into thinking a projection ran with sparse samples.
            snap = c._build_forecast_snapshot(
                week_start=week_start_dt,
                week_end=week_end_dt,
                display_tz=display_tz_str,
                version=c._share_resolve_version(),
                actual_series=[],
                projected_series=[],
                current_pct=0.0,
                projected_low_pct=0.0,
                projected_high_pct=0.0,
                days_remaining=0.0,
                # #620 S1 D5/A5: with no snapshot recorded this week there is
                # no rate, and zero would render `$0.00` in the artifact's
                # `$ / 1% (this week)` row — a fabricated answer on the one
                # path whose whole message is that nothing was measured.
                # `_build_forecast_snapshot` renders `None` as `n/a`.
                dollars_per_percent=None,
                dollars_per_percent_source="this_week",
                low_conf=False,
                notes=(
                    "No snapshots recorded for this week yet — run "
                    "cctally record-usage to populate.",
                ),
            )
            c._share_render_and_emit(snap, args)
            return 0
        if args.json:
            _nodata = {
                "error": "no_current_week_data",
                "meta": {"generated_at": _iso_z(now_utc), "tool_version": TOOL_VERSION},
            }
            _nodata.update(_acct_fields)  # #341 R8 decoration
            print(json.dumps(c.stamp_schema_version(_nodata), indent=2))
        elif args.status_line:
            pass  # silent segment
        else:
            print("forecast: no data for current week yet")
        return 0

    output = view.output

    # Shareable-reports gate: --format short-circuits the JSON / status-line /
    # terminal dispatch via `_share_render_and_emit`. The mutex in
    # `_add_share_args(has_status_line=True)` keeps `--format`, `--json`, and
    # `--status-line` from coexisting. The gate fires AFTER ``build_forecast_view``
    # so the snapshot reuses the same projection math as the terminal/JSON
    # paths — no parallel computation.
    if getattr(args, "format", None):
        i = output.inputs
        # Re-fetch the samples for the LineChart's actual_series. The
        # `_load_forecast_inputs` path dropped them after deriving p_now /
        # p_24h_ago / snapshot_count; re-running `_fetch_current_week_snapshots`
        # is a single indexed query against `weekly_usage_snapshots` and only
        # fires when `--format` is requested, so the cost is bounded.
        # `_apply_midweek_reset_override` is replayed so the chart axis
        # matches the (possibly-shifted) week_start_at carried by `inputs`.
        fetched = _fetch_current_week_snapshots(conn, now_utc, account_key=acct_key)
        actual_series: list[tuple[str, float, float]] = []
        if fetched is not None:
            _ws_at, _we_at, raw_samples = fetched
            _ws_at_shifted, samples = _apply_midweek_reset_override(
                conn, _ws_at, _we_at, raw_samples, now_utc=now_utc
            )
            tz_render = getattr(args, "_resolved_tz", None)
            for cap_at, pct, _five_hr in samples:
                elapsed_h = (
                    (cap_at - i.week_start_at).total_seconds() / 3600.0
                )
                lbl = c.format_display_dt(
                    cap_at, tz_render, fmt="%a %H:%M", suffix=False,
                )
                actual_series.append((lbl, elapsed_h, float(pct)))
        # Projected series: a 2-point ray from (now, p_now) to
        # (week_end, projected_high). The high-end matches the terminal
        # render's "may cap" warning so the chart and table tell the same
        # story. When `already_capped` is true the ray collapses to a flat
        # horizontal line at p_now from (now → week_end) — visually
        # signals "you are pinned at the cap; no further growth expected"
        # instead of the visually-empty (no-projection) chart that was
        # confusable with "no projection computed."
        projected_series: list[tuple[str, float, float]] = []
        if i.remaining_hours > 0:
            tz_render = getattr(args, "_resolved_tz", None)
            now_label = c.format_display_dt(
                i.now_utc, tz_render, fmt="%a %H:%M", suffix=False,
            )
            end_label = c.format_display_dt(
                i.week_end_at, tz_render, fmt="%a %H:%M", suffix=False,
            )
            now_x = (i.now_utc - i.week_start_at).total_seconds() / 3600.0
            end_x = (i.week_end_at - i.week_start_at).total_seconds() / 3600.0
            if output.final_percent_high is None:
                # #661 S2 spec section 3.2. The ray used to run flat at
                # `p_now` across the remaining window, which draws a
                # projection under a "projected" label out of a reading that
                # supplies no point estimate. There is no ray to draw.
                pass
            else:
                projected_series.append(
                    (now_label, now_x, float(i.p_now))
                )
                projected_series.append(
                    (end_label, end_x, float(output.final_percent_high))
                )
        display_tz_str = c._share_display_tz_label(
            getattr(args, "_resolved_tz", None)
        )
        snap = c._build_forecast_snapshot(
            week_start=i.week_start_at,
            week_end=i.week_end_at,
            display_tz=display_tz_str,
            version=c._share_resolve_version(),
            actual_series=actual_series,
            projected_series=projected_series,
            current_pct=float(i.p_now),
            # #661 S2 spec section 3.2. Substituting `p_now` printed
            # "Projected end-of-week % 103.0% — 103.0%" — the CURRENT reading
            # under a "Projected" label, with nothing saying it was withheld.
            # `None` reaches the table as the same withheld token the ceiling
            # distances already use.
            projected_low_pct=(None if output.final_percent_low is None
                               else float(output.final_percent_low)),
            projected_high_pct=(None if output.final_percent_high is None
                                else float(output.final_percent_high)),
            days_remaining=float(i.remaining_days),
            # #620 S1 D5: no `float(...)` coercion — that would turn a
            # withheld rate back into $0.00 one layer below the fix.
            dollars_per_percent=(
                None if i.dollars_per_percent is None
                else float(i.dollars_per_percent)
            ),
            dollars_per_percent_source=i.dollars_per_percent_source,
            low_conf=(i.confidence == "low"),
        )
        c._share_render_and_emit(snap, args)
        return 0

    if args.json:
        print(_emit_forecast_json(output, extra=_acct_fields))
        return 0
    if args.status_line:
        # --status-line is invoked via $(cmd 2>/dev/null) by design — stdout is
        # a pipe and stderr is /dev/null, so auto-TTY detection always sees
        # non-interactive. Promote auto -> always here; NO_COLOR and explicit
        # `--color never` still disable (both handled inside _forecast_color_enabled).
        effective_mode = "always" if args.color == "auto" else args.color
        color = _forecast_color_enabled(effective_mode, sys.stdout)
        print(_render_forecast_status_line(output, color))
        return 0

    color = _forecast_color_enabled(args.color, sys.stdout)
    print(_render_forecast_terminal(output, args, color))
    # #620 S1 D11: a capped or low-confidence forecast routes to the command
    # that explains the week it is about. The line sits under the panel rather
    # than inside it, because the panel is width-fixed and a wrapped command
    # is not one a reader can copy.
    if output.already_capped or output.inputs.confidence == "low":
        i = output.inputs
        print(_lib_alert_scope.next_step_line(
            f"cctally percent-breakdown --week-start {i.week_start_at:%Y-%m-%d}",
            provider="claude",
            window_start=i.week_start_at,
            window_end=i.week_end_at,
            tz=getattr(args, "_resolved_tz", None),
        ))
    return 0


# ── budget ──────────────────────────────────────────────────────────────
# `cctally budget` — weekly equivalent-$ budget + pace + spend alerts.
# cctally-original (NOT a ccusage drop-in) → flat surface only, no
# claude/codex subgroup. Status reads live spend; `set`/`unset` write the
# DEFAULT config (F4 — the path the alert firing in Task 3 reads). See
# docs/commands/budget.md + spec §4/§6.

_BUDGET_JSON_SCHEMA_VERSION = 1

# Calendar-period + Codex budgets (spec §2/§3): single-source the short→canonical
# `--period` spellings so the parser choices and the handler normalizer never
# drift. The SHORT aliases live here, keyed canonical → its short spelling;
# `_BUDGET_PERIOD_ALIASES` (the normalizer's lookup) and `_BUDGET_PERIOD_CHOICES`
# (the parser's `choices=`) are BOTH derived from this map + the canonical
# `BUDGET_PERIODS` tuple in _cctally_core, so adding a period (or renaming a
# spelling) touches exactly one place (code-review #5).
_BUDGET_PERIOD_SHORT = {
    "subscription-week": "sub-week",
    "calendar-week": "week",
    "calendar-month": "month",
}

# short → canonical (the handler normalizer's lookup), plus identity entries so
# canonical spellings pass through unchanged.
_BUDGET_PERIOD_ALIASES = {
    **{short: canonical for canonical, short in _BUDGET_PERIOD_SHORT.items()},
    **{canonical: canonical for canonical in _CCTALLY_BUDGET_PERIODS},
}

# The parser's `choices=` — canonical-first within each period group, matching
# the prior hardcoded order so `--help` stays byte-stable.
_BUDGET_PERIOD_CHOICES = [
    spelling
    for canonical in _CCTALLY_BUDGET_PERIODS
    for spelling in (canonical, _BUDGET_PERIOD_SHORT[canonical])
]


def _normalize_budget_period(raw):
    """Map a `--period` flag value (short or canonical) to the canonical enum.

    ``None`` (flag omitted) passes through so the set/unset semantics can
    distinguish "preserve stored / per-vendor default" from an explicit choice.
    An unknown value passes through unchanged so the per-vendor config validator
    raises the canonical _BudgetConfigError (single error surface).
    """
    if raw is None:
        return None
    return _BUDGET_PERIOD_ALIASES.get(raw, raw)


def _resolve_local_calendar_window(period, now_utc, week_start_idx=None):
    """DST-correct ``(start_utc, end_utc)`` for the ``display.tz=local`` case
    (issue #136).

    The explicit-tz path feeds a real DST-aware ``ZoneInfo`` to the pure
    kernels, which is correct. But ``display.tz=local`` has no clean stdlib
    IANA-name handle — ``datetime.now().astimezone().tzinfo`` is only a
    *fixed-offset* ``datetime.timezone`` snapped at one instant. Feeding that to
    the kernel converts the period-start local midnight to UTC at the wrong
    offset whenever the period straddles a DST transition, so the same civil
    period resolves to two different ``period_start_at`` instants before vs
    after the boundary — shifting the ``[start, now]`` spend window AND drifting
    the ``UNIQUE(period_start_at, threshold)`` milestone key into a re-fire.

    Instead, mirror ``_period_label_local``: build the NAIVE local civil
    boundaries, then convert each via a bare ``astimezone()`` so each boundary
    picks up the offset in effect at ITS OWN wall-clock instant — stable across
    an in-period transition and with NO dependency on the real wall clock.
    Period boundaries sit at 00:00 local, which is never inside a US/EU
    spring-forward gap (those land at 01:00–03:00), so the naive→aware
    conversion is unambiguous. Impure (it reads the process zone, like
    ``_period_label_local``); kept in the forecast layer so ``_lib_budget``
    stays a pure, dependency-injected kernel.
    """
    # internal fallback: host-local intentional (per-instant DST-correct)
    now_local = now_utc.astimezone()
    if period == "calendar-month":
        start_naive = now_local.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0, tzinfo=None
        )
        if start_naive.month == 12:
            end_naive = start_naive.replace(year=start_naive.year + 1, month=1)
        else:
            end_naive = start_naive.replace(month=start_naive.month + 1)
    else:  # calendar-week
        midnight_naive = now_local.replace(
            hour=0, minute=0, second=0, microsecond=0, tzinfo=None
        )
        diff = (midnight_naive.weekday() - week_start_idx) % 7
        start_naive = midnight_naive - dt.timedelta(days=diff)
        end_naive = start_naive + dt.timedelta(days=7)
    return (
        start_naive.astimezone(dt.timezone.utc),
        end_naive.astimezone(dt.timezone.utc),
    )


def _resolve_calendar_window(period, now_utc, config, tz):
    """Resolve a calendar period's ``(start_utc, end_utc)`` (spec §3). ``period``
    is canonical (calendar-week / calendar-month). Reuses the existing
    ``collector.week_start`` config for the week-start index — no new config key.

    Two paths (issue #136). An explicit ``display.tz`` (``utc`` / IANA) resolves
    to a real DST-aware ``ZoneInfo``, so it goes straight to the pure kernels —
    already DST-correct (proven by ``test_budget_periods.py``). ``display.tz=
    local`` (``tz is None``) has no DST-aware stdlib handle, so it takes
    ``_resolve_local_calendar_window``'s per-instant path instead of collapsing
    the zone to a single fixed offset."""
    c = _cctally()
    if period == "calendar-month":
        if tz is None:
            return _resolve_local_calendar_window("calendar-month", now_utc)
        return c.calendar_month_window(now_utc, tz)
    # calendar-week
    week_start_idx = WEEKDAY_MAP[get_week_start_name(config)]
    if tz is None:
        return _resolve_local_calendar_window(
            "calendar-week", now_utc, week_start_idx
        )
    return c.calendar_week_window(now_utc, tz, week_start_idx)


def _period_label_local(instant, tz):
    """Render ``instant`` (a UTC-aware datetime) into the DISPLAY-TZ civil
    wall-clock, PER INSTANT (code-review #4).

    For an explicit ``tz`` (utc / IANA) the offset is uniform, so this is just
    ``instant.astimezone(tz)``. For the ``display.tz=local`` case (``tz is
    None``) it does a BARE ``instant.astimezone()`` so EACH instant picks up its
    OWN host-local offset — matching the prior ``format_display_dt(..., tz=None)``
    behavior. Window RESOLUTION (``_resolve_local_calendar_window``) applies the
    same per-instant conversion for ``display.tz=local`` (issue #136); a single
    fixed offset captured at ``now()`` would shift a boundary that straddles a
    DST transition by an hour (and so a day, at midnight)."""
    if tz is not None:
        return instant.astimezone(tz)
    # internal fallback: host-local intentional
    return instant.astimezone()


def _civil_period_label(period, start_utc, end_utc, tz):
    """Build the terminal header period label from the DISPLAY-TZ civil
    boundary (NOT the UTC instant — spec §3). Returns e.g.
    ``subscription week 2026-05-26 → 2026-06-02`` /
    ``calendar month 2026-06`` / ``calendar week 2026-06-01 → 06-08``.

    The start/end are converted PER INSTANT (code-review #4) so a window
    straddling a DST transition renders each boundary at its own local offset."""
    s_local = _period_label_local(start_utc, tz)
    e_local = _period_label_local(end_utc, tz)
    if period == "calendar-month":
        return f"calendar month {s_local.strftime('%Y-%m')}"
    if period == "calendar-week":
        return (
            f"calendar week {s_local.strftime('%Y-%m-%d')} → "
            f"{e_local.strftime('%m-%d')}"
        )
    # subscription-week
    return (
        f"subscription week {s_local.strftime('%Y-%m-%d')} → "
        f"{e_local.strftime('%Y-%m-%d')}"
    )


def _build_vendor_budget_inputs(
    *, vendor, period, target_usd, alert_thresholds, now_utc, config, tz,
    skip_sync=False, window_account_key=None,
):
    """Resolve the window + live spend for one (vendor, period) budget and
    return a :class:`BudgetInputs` (or ``None`` only for the Claude /
    subscription-week case where no usage snapshot has landed yet).

    Decoupled from ``weekly_usage_snapshots`` for every calendar period (spec
    §4 review #5): the calendar/Codex path resolves the window from the pure
    ``calendar_*_window`` functions and renders ``$0`` / ``0%`` when entries are
    empty — it NEVER short-circuits to the no-data note. Only the legacy
    Claude + subscription-week path can return ``None`` (no resolvable week
    window yet), preserving the existing byte-identical no-data behavior.

    The stats DB is opened LAZILY and ONLY on the Claude + subscription-week
    branch (the sole reader of ``weekly_usage_snapshots`` via
    ``_resolve_current_budget_window``). Codex spend and Claude calendar-period
    spend come from the cache DB / pure window functions, so a Codex-only or
    calendar-period budget never opens a stats connection (code-review #2).

    Spend: Claude → ``_sum_cost_for_range``; Codex → ``_sum_codex_cost_for_range``
    (cache DB; spec §4). ``recent_24h_usd`` is the same helper over the CLAMPED
    trailing-24h window ``[max(start, now-24h), now]`` so a heavy spend just
    before the window start can't leak into a fresh window's verdict. The
    returned dataclass keeps the ``week_*`` field names (a deliberate
    back-compat misnomer — they back documented ``--json`` fields, spec §9).
    """
    c = _cctally()
    vendor = c.stats_first_budget_vendor(vendor).id   # #1145 S2: unknown raises
    if vendor == "claude" and period == "subscription-week":
        conn = _store_access.statement_reader("stats")   # #787 AD21
        try:
            # #341 `*`-anchor: the projected vendor-budget metric passes the
            # active account so its window matches the actual-budget ladder;
            # `None` (the budget DISPLAY + every other caller) = merged /
            # byte-identical.
            window = _resolve_current_budget_window(
                conn, now_utc, account_key=window_account_key)
        finally:
            conn.close()
        if window is None:
            return None
        start_at, end_at = window
    else:
        start_at, end_at = _resolve_calendar_window(period, now_utc, config, tz)

    recent_start = max(start_at, now_utc - dt.timedelta(hours=24))
    # The full-window sum (first call) honors the caller's ``skip_sync`` (render
    # callers default False; the Claude record/projected leg passes True because
    # other record-usage work already warmed the cache; the Codex projected leg
    # passes False — R5 — since Codex has no other record-path warmer). Either
    # way the recent-24h window is a SUBSET of the full window already fetched,
    # so ``skip_sync=True`` on the second call avoids a redundant JSONL walk.
    if vendor == "codex":
        spent = c._sum_codex_cost_for_range(start_at, now_utc, skip_sync=skip_sync)
        recent_24h = c._sum_codex_cost_for_range(
            recent_start, now_utc, skip_sync=True
        )
    else:
        spent = c._sum_cost_for_range(
            start_at, now_utc, mode="auto", skip_sync=skip_sync
        )
        recent_24h = c._sum_cost_for_range(
            recent_start, now_utc, mode="auto", skip_sync=True
        )
    return c.BudgetInputs(
        target_usd=float(target_usd),
        spent_usd=float(spent),
        recent_24h_usd=float(recent_24h),
        week_start_at=start_at,
        week_end_at=end_at,
        now=now_utc,
        alert_thresholds=tuple(alert_thresholds),
    )


def cmd_budget(args: argparse.Namespace) -> int:
    """Dispatch `cctally budget [set AMOUNT | unset]`. See docs/commands/budget.md."""
    c = _cctally()
    action = getattr(args, "action", None)

    # F4: mutations always target the DEFAULT config; --config is read-only.
    # --format is a status-only render surface — reject it on set/unset.
    if action in {"set", "unset"} and getattr(args, "config", None):
        eprint(
            "cctally budget: --config is read-only; "
            "set/unset always write the default config"
        )
        return 2
    if action in {"set", "unset"} and getattr(args, "format", None):
        eprint("cctally budget: --format is not valid with set/unset")
        return 2

    # Per-vendor calendar-period budgets (spec §2): `--vendor`/`--period`
    # normalize + validate in the handler so the error is a clean exit 2 with a
    # message (not an argparse usage error). `--project` is Claude/subscription-
    # week-only (spec Q5), so reject combining it with --vendor codex / --period.
    vendor = getattr(args, "vendor", "claude") or "claude"
    raw_period = getattr(args, "period", None)
    period = _normalize_budget_period(raw_period)
    # #1145 S2 §6.11: every vendor branch resolves through the descriptor
    # table; an unknown vendor raises instead of falling back.
    vendor = c.budget_vendor(vendor).id
    if vendor == "antigravity":
        # An Antigravity budget is vendor-wide: every `--project` form
        # (set, unset and status) refuses before any write, as the Codex
        # forms do, rather than silently acting on the vendor-wide budget.
        if getattr(args, "project", None) is not None:
            eprint(
                "cctally budget: --project budgets are Claude / subscription-week "
                "only; drop --vendor/--period"
            )
            return 2
        return _cmd_budget_antigravity(args, action, period)
    if action in {"set", "unset"}:
        if getattr(args, "project", None) is not None and (
            vendor != "claude" or period is not None
        ):
            eprint(
                "cctally budget: --project budgets are Claude / subscription-week "
                "only; drop --vendor/--period"
            )
            return 2
        if vendor == "codex" and period in {"subscription-week"}:
            eprint(
                "cctally budget: Codex has no subscription week; use "
                "--period calendar-week or --period calendar-month"
            )
            return 2

    if action == "set":
        if getattr(args, "project", None) is not None:
            return _cmd_budget_set_project(args)
        if vendor == "codex":
            return _cmd_budget_set_codex(args, period)
        return _cmd_budget_set(args, period)
    if action == "unset":
        if getattr(args, "project", None) is not None:
            return _cmd_budget_unset_project(args)
        if vendor == "codex":
            return _cmd_budget_unset_codex(args)
        return _cmd_budget_unset(args)

    # ── bare status ──
    # Early reject of bad share-flag combos BEFORE any DB/sync work
    # (mirrors cmd_forecast; calls sys.exit(2) directly inside).
    c._share_validate_args(args)
    config = c._load_claude_config_for_args(args)  # honors --config read-only
    args._resolved_tz = c.resolve_display_tz(args, config)
    tz = args._resolved_tz
    try:
        budget_cfg = _get_budget_config(config)
    except _BudgetConfigError as exc:
        eprint(f"cctally budget: {exc}")
        return 2

    # Per-project section is appended to WHICHEVER global path runs (unset,
    # no-data, full status) — gated on budget.projects being non-empty. When
    # empty, NOTHING is appended → the existing global render paths stay
    # byte-identical (spec §7.3a). It needs the budget window, so the work
    # happens after we have now_utc below (project rows open their own conn).
    has_projects = bool(budget_cfg["projects"])

    target = budget_cfg["weekly_usd"]
    claude_period = budget_cfg["period"]
    codex_cfg = budget_cfg["codex"]
    has_codex = codex_cfg is not None
    # Vendor labels / equivalent-$ vs actual-$ cues appear in the TERMINAL block
    # ONLY once a Codex budget exists OR the Claude period is non-default — so a
    # legacy Claude/subscription-week + no-Codex render stays byte-identical
    # (spec §5/§10.1). `coexists` gates the terminal header relabel; the share
    # artifact keys its period label off `claude_period` directly (code-review
    # #3), so it doesn't need `coexists`.
    coexists = has_codex or claude_period != "subscription-week"

    # Resolve the window-dependent per-project rows once (only when configured).
    # `project_rows` is None when no window resolves (no snapshot yet) — the
    # render paths degrade to the no-data note for the section. When projects
    # are unconfigured, we never open a connection just for them: the
    # individual global paths open their own.
    now_utc = _command_as_of()  # honors the CCTALLY_AS_OF testing hook
    project_rows = None
    project_window_resolved = False
    if has_projects:
        pj_conn = _store_access.statement_reader("stats")   # #787 AD21
        try:
            # #1195 6.9/6.10: the configured projects' Claude spend is read
            # first; a cache.db busy there refuses (exit 3) before the Codex
            # and global legs run.
            with c.claude_totals_boundary():
                project_rows = _build_project_budget_rows(
                    pj_conn, budget_cfg, now_utc)
        finally:
            pj_conn.close()
        project_window_resolved = project_rows is not None

    # Build the Codex sibling inputs/status once (when configured) so every
    # render path (terminal / --json / share) can reuse them. Decoupled from
    # weekly snapshots — always resolves a calendar window (spec §4 review #5).
    codex_inputs = None
    codex_status = None
    if has_codex:
        # Codex spend reads the cache DB — no stats connection needed here;
        # _build_vendor_budget_inputs opens one lazily only for the
        # Claude+subscription-week branch (code-review #2).
        # #1106 6.7: the displayed Codex spend's ingest found cache.db busy;
        # exit 3 with the totals sentence, no budget rendered. #1195 6.14:
        # also a Claude busy its reconciliation's replay met.
        with c.codex_busy_boundary(c.CodexTotalsBusy):
            codex_inputs = _build_vendor_budget_inputs(
                vendor="codex", period=codex_cfg["period"],
                target_usd=codex_cfg["amount_usd"],
                alert_thresholds=codex_cfg["alert_thresholds"],
                now_utc=now_utc, config=config, tz=tz,
            )
        codex_status = c.compute_budget_status(codex_inputs)
        # Opportunistic Codex-budget alert firing (spec §6 trigger 2) — the
        # INTERACTIVE backstop for spend that crosses a threshold BETWEEN
        # record-usage ticks. Gated to the plain terminal status render:
        #   * never under `--config PATH` (documented read-only — firing would
        #     write milestones into the DEFAULT stats.db + dispatch off an
        #     alternate config), and
        #   * never under the machine-readable `--json` / artifact `--format`
        #     surfaces (a scripted/automated read must not pop a desktop
        #     notification).
        # Routes through the SAME record-path helper as the automated trigger so
        # the dedup key is resolved in CONFIG tz (like record-usage), NOT the
        # display `--tz`: a `cctally budget --tz X` near a period boundary must
        # not fork `period_start_at` and double-fire. The helper pre-probes,
        # forward-only/fire-once via UNIQUE(period_start_at, threshold), and is
        # best-effort (it never raises into the status render).
        interactive_status = not (
            getattr(args, "config", None)
            or getattr(args, "json", False)
            or getattr(args, "format", None)
        )
        if interactive_status and codex_cfg.get("alerts_enabled"):
            # Task 7 Item 4: the interactive on-demand Codex budget (+ #135
            # projected) backstop routes through the single-flight ingest cycle
            # (the `codex_apply` seam) instead of opening its own stats
            # connection — so its `budget_milestones`/`projected_milestones`
            # (vendor=codex) crossings are journaled by the harvest and their
            # alerts dispatch post-commit (set-then-dispatch). OPPORTUNISTIC +
            # cycle-swallowed, preserving "never raises into the status render".
            # The passed-conn helpers re-raise on error (invariant ii), which the
            # opportunistic cycle catches. The #135 projected leg stays scoped to
            # the codex_budget_usd metric so a bare `cctally budget` never pops a
            # weekly_pct / Claude budget_usd notification.
            import _cctally_journal as _jr_codex
            projected_on = codex_cfg.get("projected_enabled")

            def _codex_backstop_leg(ictx):
                c.maybe_record_codex_budget_milestone(
                    {}, conn=ictx.conn, alert_sink=ictx.pending_alerts,
                    journal_ctx=ictx)
                if projected_on:
                    c.maybe_record_projected_alert(
                        {}, only_metrics={"codex_budget_usd"},
                        conn=ictx.conn, alert_sink=ictx.pending_alerts)

            _jr_codex.run_stats_ingest(
                mode="opportunistic", codex_apply=_codex_backstop_leg)

    if target is None:
        # Global Claude budget unset → friendly message, then (if configured)
        # the per-project section + the Codex sibling. --json carries
        # status:"unset" + projects[] + the gated codex block.
        return _budget_render_unset(
            args,
            claude_period=claude_period,
            project_rows=project_rows,
            has_projects=has_projects,
            project_window_resolved=project_window_resolved,
            codex_cfg=codex_cfg, codex_inputs=codex_inputs,
            codex_status=codex_status, tz=tz,
        )

    with c.claude_totals_boundary():  # #1195 6.9: a busy refuses (exit 3)
        inputs = _build_vendor_budget_inputs(
            vendor="claude", period=claude_period,
            target_usd=target,
            alert_thresholds=budget_cfg["alert_thresholds"],
            now_utc=now_utc, config=config, tz=tz,
        )
    if inputs is None:
        # Claude/subscription-week with no usage snapshot yet → no resolvable
        # week window (spec §6 worst case). Calendar periods never reach here.
        if getattr(args, "format", None):
            snap = _build_budget_no_data_snapshot(args, budget_cfg, now_utc)
            snap = _append_project_share_rows(snap, project_rows, has_projects)
            snap = _append_codex_share_rows(
                snap, codex_cfg, codex_inputs, codex_status, tz
            )
            c._share_render_and_emit(snap, args)
            return 0
        if getattr(args, "json", False):
            payload = {
                "schemaVersion": _BUDGET_JSON_SCHEMA_VERSION,
                "status": "no_data",
                "weekly_usd": target,
                "period": claude_period,
            }
            if has_codex:
                _append_codex_json(payload, codex_cfg, codex_inputs, codex_status)
            if has_projects:
                _append_project_json(payload, project_rows)
            print(json.dumps(payload))
            return 0
        print(f"Weekly budget: ${target:,.2f} — no usage data yet this week.")
        _print_codex_section(codex_cfg, codex_inputs, codex_status, tz, args)
        _print_project_section_or_note(
            project_rows, has_projects, project_window_resolved, args
        )
        return 0

    status = c.compute_budget_status(inputs)
    if getattr(args, "format", None):
        snap = _build_budget_snapshot(
            args, budget_cfg, inputs, status,
            period=claude_period, tz=tz,
        )
        snap = _append_project_share_rows(snap, project_rows, has_projects)
        snap = _append_codex_share_rows(
            snap, codex_cfg, codex_inputs, codex_status, tz
        )
        c._share_render_and_emit(snap, args)
        return 0
    if getattr(args, "json", False):
        return _budget_emit_json(
            budget_cfg, inputs, status,
            project_rows=project_rows, has_projects=has_projects,
            period=claude_period,
            codex_cfg=codex_cfg, codex_inputs=codex_inputs,
            codex_status=codex_status,
        )
    rc = _budget_render_terminal(
        args, budget_cfg, inputs, status,
        period=claude_period, coexists=coexists, tz=tz,
    )
    _print_codex_section(codex_cfg, codex_inputs, codex_status, tz, args)
    _print_project_section_or_note(
        project_rows, has_projects, project_window_resolved, args
    )
    return rc


def _resolve_project_budget_target(raw: str):
    """Resolve the ``--project`` value to a canonical git-root path.

    BOTH branches route through ``_resolve_project_key(..., "git-root", {})``
    so the stored key is the SAME canonical bucket ``_sum_cost_by_project``
    buckets entries under — otherwise a sub-directory path (e.g.
    ``~/code/monorepo/packages/foo`` under a monorepo git-root) would store
    a key that never matches any entry, permanently rendering ``$0``.

    ``__CWD__`` (the bare-flag sentinel) → resolve ``os.getcwd()`` to its
    ``.git`` root; a result that is ``is_no_git``/``is_unknown`` (not inside
    a git repo) → return ``None`` (the caller emits the "not inside a git
    repository" error + exit 2).

    An explicit path → resolve the same way: take ``.git_root`` when a ``.git``
    is found (so a sub-dir path collapses onto its monorepo root), else the
    normalized ``bucket_path`` (a path that is itself a git-root resolves to
    itself; a genuinely non-git path keeps its normalized form). Explicit
    paths never return ``None`` — they always resolve to a usable key.
    """
    c = _cctally()
    if raw == "__CWD__":
        key = c._resolve_project_key(os.getcwd(), "git-root", {})
        if key.is_no_git or key.is_unknown or not key.git_root:
            return None
        return key.git_root
    key = c._resolve_project_key(raw, "git-root", {})
    return key.git_root or key.bucket_path


def _looks_numeric(s) -> bool:
    """True iff `s` parses as a positive finite number — used to detect the
    `budget set --project 25` footgun (#130)."""
    try:
        v = float(s)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and v > 0


def _cmd_budget_set_project(args: argparse.Namespace) -> int:
    """`cctally budget set AMOUNT --project[=PATH]` — write one entry into
    `budget.projects`, keyed by the resolved canonical git-root. Writes the
    DEFAULT config (F4); Task 3's forward-only reconcile runs after the write."""
    c = _cctally()
    raw_amount = getattr(args, "amount", None)
    if raw_amount is None:
        proj = getattr(args, "project", None)
        if proj and proj != "__CWD__" and _looks_numeric(proj) and not os.path.isdir(proj):
            # `budget set --project 25` → argparse bound 25 to --project,
            # leaving amount=None (#130). A bare numeric value is almost always
            # the amount in the wrong slot — but NOT when it names a real
            # directory (e.g. a repo literally called `./2025`), which the
            # `not os.path.isdir(proj)` guard excludes so a numeric-named path
            # falls through to the generic "requires an amount" message below
            # instead of being misread as a misplaced amount. Point at the
            # right ordering.
            eprint(
                f"cctally budget: '{proj}' looks like an amount, not a "
                f"project path. Did you mean: cctally budget set {proj} "
                f"--project"
            )
        else:
            eprint(
                "cctally budget: `set --project` requires an amount, e.g. "
                "cctally budget set 25 --project"
            )
        return 2
    try:
        amount = float(raw_amount)
    except (TypeError, ValueError):
        eprint(f"cctally budget: amount must be a positive number, got {raw_amount!r}")
        return 2
    if not math.isfinite(amount) or amount <= 0:
        eprint(
            f"cctally budget: amount must be a positive finite number, "
            f"got {raw_amount!r}"
        )
        return 2

    root = _resolve_project_budget_target(args.project)
    if root is None:
        eprint("cctally budget: not inside a git repository")
        return 2

    with c.config_writer_lock():
        config = c._load_config_unlocked()
        existing = config.get("budget")
        if existing is not None and not isinstance(existing, dict):
            eprint("cctally budget: budget config must be an object")
            return 2
        block = dict(existing or {})
        # Guard the merge-copy: a hand-edited non-dict `budget.projects`
        # (string / non-pair list) would traceback on `dict(...)` BEFORE
        # `_get_budget_config` can raise a controlled _BudgetConfigError.
        # Mirror the `existing` budget-block guard above → clean exit 2.
        existing_projects = block.get("projects")
        if existing_projects is not None and not isinstance(
            existing_projects, dict
        ):
            eprint("cctally budget: budget.projects must be an object")
            return 2
        projects = dict(existing_projects or {})
        projects[root] = amount
        block["projects"] = projects
        config["budget"] = block
        try:
            validated = _get_budget_config(config)
        except _BudgetConfigError as exc:
            eprint(f"cctally budget: {exc}")
            return 2
        block["projects"] = dict(validated["projects"])
        config["budget"] = block
        c.save_config(config)

    # Forward-only reconcile (spec §6.8): record `root`'s already-crossed
    # (project, threshold) pairs alerted_at-set WITHOUT dispatch, so setting a
    # budget mid-week (already over) doesn't storm. Scoped to the TOUCHED
    # project so it never latches a sibling's already-crossed-but-not-yet-
    # dispatched threshold (which would permanently suppress that alert).
    # 6f writer reroute: routed THROUGH the ingest cycle (opportunistic +
    # exception-wrapped) so the latched crossings are journaled (rebuild-
    # replayable) instead of written on a bespoke stats.db connection.
    import _cctally_journal as _jr
    _jr.reconcile_budget_config(
        validated, axes={"project_budget"}, touched_projects={root})

    basename = os.path.basename(root) or root
    if getattr(args, "json", False):
        print(json.dumps({
            "schemaVersion": _BUDGET_JSON_SCHEMA_VERSION,
            "status": "set",
            "project_key": root,
            "budget_usd": amount,
        }))
        return 0
    print(f"Project budget set: {basename} ${amount:,.2f}")
    return 0


def _cmd_budget_unset_project(args: argparse.Namespace) -> int:
    """`cctally budget unset --project[=PATH]` — remove one `budget.projects`
    entry. Idempotent (message-only when absent)."""
    c = _cctally()
    root = _resolve_project_budget_target(args.project)
    if root is None:
        eprint("cctally budget: not inside a git repository")
        return 2

    removed = False
    with c.config_writer_lock():
        config = c._load_config_unlocked()
        existing = config.get("budget")
        if existing is not None and not isinstance(existing, dict):
            eprint("cctally budget: budget config must be an object")
            return 2
        block = dict(existing or {})
        # Guard the merge-copy: a hand-edited non-dict `budget.projects`
        # would traceback on `dict(...)` before the validator can report a
        # controlled error (mirrors `_cmd_budget_set_project`).
        existing_projects = block.get("projects")
        if existing_projects is not None and not isinstance(
            existing_projects, dict
        ):
            eprint("cctally budget: budget.projects must be an object")
            return 2
        projects = dict(existing_projects or {})
        if root in projects:
            projects.pop(root)
            removed = True
        block["projects"] = projects
        config["budget"] = block
        try:
            validated = _get_budget_config(config)
        except _BudgetConfigError as exc:
            eprint(f"cctally budget: {exc}")
            return 2
        c.save_config(config)

    # Reconcile scoped to the TOUCHED project. The unset removed `root` from
    # the map, so this is a no-op for `root` — and it must NOT scan the
    # remaining projects: scanning them would latch a sibling's already-crossed-
    # but-not-yet-dispatched threshold, permanently suppressing its real alert.
    # 6f writer reroute: routed THROUGH the ingest cycle (opportunistic +
    # exception-wrapped) so the latched crossings are journaled.
    import _cctally_journal as _jr
    _jr.reconcile_budget_config(
        validated, axes={"project_budget"}, touched_projects={root})

    basename = os.path.basename(root) or root
    if getattr(args, "json", False):
        print(json.dumps({
            "schemaVersion": _BUDGET_JSON_SCHEMA_VERSION,
            "status": "unset" if removed else "noop",
            "project_key": root,
        }))
        return 0
    if removed:
        print(f"Project budget cleared: {basename}")
    else:
        print(f"No project budget set for: {basename}")
    return 0


def _cmd_budget_set(args: argparse.Namespace, period=None) -> int:
    """`cctally budget set AMOUNT [--period P]` — write `budget.weekly_usd`,
    preserving the other budget keys. Writes the DEFAULT config (F4). Task 3
    appends the forward-only milestone reconcile here.

    ``period`` is the canonical-normalized ``--period`` (or ``None`` = omitted).
    When omitted, the stored period is preserved (a pre-existing budget keeps
    its chosen period; first-create defaults to ``subscription-week`` via the
    validator). When supplied, it's written as ``budget.period`` (spec §2)."""
    c = _cctally()
    raw = getattr(args, "amount", None)
    if raw is None:
        eprint("cctally budget: `set` requires an amount, e.g. cctally budget set 300")
        return 2
    try:
        amount = float(raw)
    except (TypeError, ValueError):
        eprint(f"cctally budget: amount must be a positive number, got {raw!r}")
        return 2
    if not math.isfinite(amount) or amount <= 0:
        eprint(f"cctally budget: amount must be a positive finite number, got {raw!r}")
        return 2

    # Read-modify-write under config_writer_lock + _load_config_unlocked
    # (load_config inside the lock self-deadlocks — fcntl.flock is per-fd).
    # Re-validate the merged block via _get_budget_config before persisting.
    with c.config_writer_lock():
        config = c._load_config_unlocked()
        existing = config.get("budget")
        if existing is not None and not isinstance(existing, dict):
            eprint("cctally budget: budget config must be an object")
            return 2
        block = dict(existing or {})
        block["weekly_usd"] = amount
        if period is not None:
            block["period"] = period
        config["budget"] = block
        try:
            validated = _get_budget_config(config)
        except _BudgetConfigError as exc:
            eprint(f"cctally budget: {exc}")
            return 2
        block["weekly_usd"] = validated["weekly_usd"]
        block["period"] = validated["period"]
        config["budget"] = block
        c.save_config(config)

    weekly_usd = validated["weekly_usd"]
    alerts_enabled = validated["alerts_enabled"]
    thresholds = validated["alert_thresholds"]
    stored_period = validated["period"]

    # Forward-only-from-set reconcile (Task 3, spec §5): record thresholds
    # ALREADY crossed with alerted_at set but WITHOUT dispatch, so setting a
    # budget mid-week doesn't instant-popup; only LATER crossings fire. Runs
    # OUTSIDE the config_writer_lock (open_db has its own locking; reusing the
    # config lock here would needlessly serialize a stats.db write behind it).
    # Shared with `config set budget.*` + dashboard POST /api/settings via
    # _reconcile_budget_on_config_write (gated on _budget_alerts_active — a
    # budget with alerts off or no thresholds records nothing).
    # 6f writer reroute: routed THROUGH the ingest cycle (opportunistic +
    # exception-wrapped) so the latched crossings are journaled.
    import _cctally_journal as _jr
    _jr.reconcile_budget_config(validated, axes={"budget"})
    if getattr(args, "json", False):
        print(json.dumps({
            "schemaVersion": _BUDGET_JSON_SCHEMA_VERSION,
            "status": "set",
            "weekly_usd": weekly_usd,
            "period": stored_period,
            "alerts_enabled": alerts_enabled,
            "alert_thresholds": list(thresholds),
        }))
        return 0
    alerts_part = "alerts on" if alerts_enabled else "alerts off"
    if thresholds:
        thr_part = " · thresholds " + " ".join(f"{t}%" for t in thresholds)
    else:
        thr_part = " · no thresholds"
    # Back-compat: the subscription-week confirmation stays byte-identical; a
    # non-default period appends a ` · <period>` segment (spec §5).
    period_part = "" if stored_period == "subscription-week" else f" · {stored_period}"
    print(
        f"Weekly budget set to ${weekly_usd:,.2f}{period_part} · "
        f"{alerts_part}{thr_part}"
    )
    return 0


def _cmd_budget_unset(args: argparse.Namespace) -> int:
    """`cctally budget unset` — clear `budget.weekly_usd` (preserve
    alerts_enabled / alert_thresholds / period). Idempotent."""
    c = _cctally()
    with c.config_writer_lock():
        config = c._load_config_unlocked()
        existing = config.get("budget")
        if existing is not None and not isinstance(existing, dict):
            eprint("cctally budget: budget config must be an object")
            return 2
        block = dict(existing or {})
        block["weekly_usd"] = None
        config["budget"] = block
        c.save_config(config)

    if getattr(args, "json", False):
        print(json.dumps({
            "schemaVersion": _BUDGET_JSON_SCHEMA_VERSION,
            "status": "unset", "weekly_usd": None}))
        return 0
    print("Weekly budget cleared")
    return 0


# ── #1145 S2 §6.11: the Antigravity budget ──────────────────────────────

#: Appendix C: the wording of an unproven verdict.
ANTIGRAVITY_UNPROVEN_TEXT = ("unknown — Antigravity spend could not be read "
                             "completely: {reason}")


def _antigravity_spent_text(status) -> str:
    """``—`` for no priced calls, ``≥ $X (partial: <reason>)`` for a lower
    bound, ``$X`` when complete, ``unknown`` when unproven."""
    if status.coverage == "unproven":
        return "unknown"
    if status.priced_lower_bound is None:
        return "—"
    amount = f"${status.priced_lower_bound:,.2f}"
    if status.coverage == "partial":
        return f"≥ {amount} (partial: {status.coverage_reason})"
    return amount


def _antigravity_verdict_text(status) -> str:
    if status.coverage == "unproven":
        return ANTIGRAVITY_UNPROVEN_TEXT.format(reason=status.coverage_reason)
    if status.verdict == "unknown":
        return "unknown (partial)"
    return status.verdict


def _antigravity_budget_json(status) -> dict:
    return {
        "schemaVersion": _BUDGET_JSON_SCHEMA_VERSION,
        "status": "set",
        "vendor": "antigravity",
        "amountUsd": status.amount,
        "period": status.period,
        # The CLI contract's `…Z` form (#1145 S2 amendment A1).
        "periodStartAt": _iso_z(status.period_start),
        "periodEndAt": _iso_z(status.period_end),
        "pricedLowerBoundUsd": status.priced_lower_bound,
        "consumptionPct": status.consumption_pct,
        "coverage": {"state": status.coverage, "reason": status.coverage_reason},
        "verdict": status.verdict,
        "alertsEnabled": status.alerts_enabled,
        "alertThresholds": list(status.alert_thresholds),
        "alertsLatched": list(status.latched),
        "trailing24hUsd": "unsupported",
        "pace": "unsupported",
        "projection": "unsupported",
    }


def _antigravity_budget_snapshot(args, status, tz):
    c = _cctally()
    lib = c._share_load_lib()
    tz_label = c._share_display_tz_label(getattr(args, "_resolved_tz", None))
    label = _civil_period_label(status.period, status.period_start, status.period_end, tz)
    pct = status.consumption_pct
    rows = (
        lib.Row(cells={"metric": lib.TextCell("Spent so far"),
                       "value": lib.TextCell(_antigravity_spent_text(status))}),
        lib.Row(cells={"metric": lib.TextCell("Consumption"),
                       "value": (lib.PercentCell(pct) if pct is not None
                                 else lib.TextCell("unknown"))}),
        lib.Row(cells={"metric": lib.TextCell("Coverage"),
                       "value": lib.TextCell(status.coverage)}),
        lib.Row(cells={"metric": lib.TextCell("Pace and projection"),
                       "value": lib.TextCell("unsupported")}),
    )
    return lib.ShareSnapshot(
        cmd="budget",
        title=f"Antigravity budget — {label}",
        subtitle=None,
        period=lib.PeriodSpec(start=status.period_start, end=status.period_end,
                              display_tz=tz_label, label=label),
        columns=(lib.ColumnSpec(key="metric", label="Metric", align="left"),
                 lib.ColumnSpec(key="value", label="Value", align="right",
                                emphasis=True)),
        rows=rows,
        chart=None,
        totals=(lib.Totalled(label="Verdict",
                             value=_antigravity_verdict_text(status).upper()),
                lib.Totalled(label="Budget", value=f"${status.amount:,.2f}")),
        notes=(),
        generated_at=c._share_now_utc(),
        version=c._share_resolve_version(),
        source="antigravity",
        source_label="Antigravity",
    )


def _render_antigravity_budget(status, tz) -> "list[str]":
    label = _civil_period_label(status.period, status.period_start, status.period_end, tz)
    pct = status.consumption_pct
    lines = [
        f"Antigravity budget · {label}",
        f"  Budget:       ${status.amount:,.2f}",
        f"  Spent:        {_antigravity_spent_text(status)}",
        f"  Consumption:  {'unknown' if pct is None else f'{pct:.1f}%'}",
        f"  Verdict:      {_antigravity_verdict_text(status)}",
        "  Pace, trailing 24h and projection: unsupported for Antigravity",
    ]
    if status.alerts_enabled and status.alert_thresholds:
        lines.append("  Alerts:       "
                     + " ".join(f"{t}%" for t in status.alert_thresholds))
    else:
        lines.append("  Alerts:       off")
    return lines


def _cmd_budget_antigravity(args: argparse.Namespace, action, period) -> int:
    """`cctally budget [set AMOUNT | unset] --vendor antigravity` (§6.11).

    Status syncs the Antigravity stores and renders the vendor-wide budget;
    it never claims (claims are the quota worker's budget leg, R-6). Every
    form refuses a data directory inside a protected root."""
    import pathlib
    import _cctally_core as core
    import _lib_antigravity_paths as paths
    c = _cctally()
    if paths.writer_refused(core.APP_DIR, os.environ, pathlib.Path.home()):
        eprint(f"cctally budget: {paths.PROTECTED_DATA_DIR_MESSAGE}")
        return 2
    if period == "subscription-week":
        eprint("cctally budget: Antigravity has no subscription week; use "
               "--period calendar-week or --period calendar-month")
        return 2
    as_json = bool(getattr(args, "json", False))
    if action == "set":
        raw = getattr(args, "amount", None)
        try:
            amount = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            amount = None
        if amount is None or not math.isfinite(amount) or amount <= 0:
            eprint("cctally budget: `set --vendor antigravity` requires a positive "
                   "amount, e.g. cctally budget set 50 --vendor antigravity")
            return 2
        try:
            block = c._cctally_milestones.budget_set_antigravity(amount, period=period)
        except _BudgetConfigError as exc:
            eprint(f"cctally budget: {exc}")
            return 2
        if as_json:
            print(json.dumps({
                "schemaVersion": _BUDGET_JSON_SCHEMA_VERSION, "status": "set",
                "vendor": "antigravity", "amount_usd": block["amount_usd"],
                "period": block["period"], "alerts_enabled": block["alerts_enabled"],
                "alert_thresholds": list(block["alert_thresholds"])}))
            return 0
        alerts = "alerts on" if block["alerts_enabled"] else "alerts off"
        thresholds = (" · thresholds " + " ".join(f"{t}%" for t in block["alert_thresholds"])
                      if block["alert_thresholds"] else " · no thresholds")
        print(f"Antigravity budget set to ${block['amount_usd']:,.2f} · "
              f"{block['period']} · {alerts}{thresholds}")
        return 0
    if action == "unset":
        try:
            removed = c._cctally_milestones.budget_unset_antigravity()
        except _BudgetConfigError as exc:
            eprint(f"cctally budget: {exc}")
            return 2
        if as_json:
            print(json.dumps({"schemaVersion": _BUDGET_JSON_SCHEMA_VERSION,
                              "status": "unset" if removed else "noop",
                              "vendor": "antigravity"}))
            return 0
        print("Antigravity budget cleared" if removed else "No Antigravity budget set")
        return 0

    c._share_validate_args(args)
    config = c._load_claude_config_for_args(args)  # honors --config read-only
    args._resolved_tz = c.resolve_display_tz(args, config)
    tz = args._resolved_tz
    try:
        block = c.budget_vendor("antigravity").config_reader(config)
    except _BudgetConfigError as exc:
        eprint(f"cctally budget: {exc}")
        return 2
    if block is None:
        if as_json:
            print(json.dumps({"schemaVersion": _BUDGET_JSON_SCHEMA_VERSION,
                              "status": "unset", "vendor": "antigravity"}))
        else:
            print("No Antigravity budget set. Set one with: "
                  "cctally budget set <amount> --vendor antigravity")
        return 0
    now_utc = _command_as_of()
    stats = None
    try:
        stats = _store_access.statement_reader("stats")
    except Exception:  # noqa: BLE001 — the latched list is decoration only
        stats = None
    try:
        status, _sync = c._cctally_milestones.read_antigravity_budget_status(
            config, now=now_utc, tz=tz, stats_conn=stats)
    finally:
        if stats is not None:
            stats.close()
    if getattr(args, "format", None):
        c._share_render_and_emit(_antigravity_budget_snapshot(args, status, tz), args)
        return 0
    if as_json:
        print(json.dumps(_antigravity_budget_json(status)))
        return 0
    for line in _render_antigravity_budget(status, tz):
        print(line)
    return 0


def _cmd_budget_set_codex(args: argparse.Namespace, period=None) -> int:
    """`cctally budget set AMOUNT --vendor codex [--period P]` — write the
    nested ``budget.codex`` block (spec §2). ``period`` is the canonical-
    normalized ``--period`` (or ``None`` = omitted → preserve the stored period
    on an existing Codex budget, else the per-vendor default calendar-month)."""
    c = _cctally()
    raw = getattr(args, "amount", None)
    if raw is None:
        eprint(
            "cctally budget: `set --vendor codex` requires an amount, e.g. "
            "cctally budget set 200 --vendor codex --period month"
        )
        return 2
    try:
        amount = float(raw)
    except (TypeError, ValueError):
        eprint(f"cctally budget: amount must be a positive number, got {raw!r}")
        return 2
    if not math.isfinite(amount) or amount <= 0:
        eprint(f"cctally budget: amount must be a positive finite number, got {raw!r}")
        return 2

    with c.config_writer_lock():
        config = c._load_config_unlocked()
        existing = config.get("budget")
        if existing is not None and not isinstance(existing, dict):
            eprint("cctally budget: budget config must be an object")
            return 2
        block = dict(existing or {})
        existing_codex = block.get("codex")
        if existing_codex is not None and not isinstance(existing_codex, dict):
            eprint("cctally budget: budget.codex must be an object")
            return 2
        codex_block = dict(existing_codex or {})
        codex_block["amount_usd"] = amount
        if period is not None:
            codex_block["period"] = period
        # First create with no period → the validator fills calendar-month.
        block["codex"] = codex_block
        config["budget"] = block
        try:
            validated = _get_budget_config(config)
        except _BudgetConfigError as exc:
            eprint(f"cctally budget: {exc}")
            return 2
        block["codex"] = dict(validated["codex"])
        config["budget"] = block
        c.save_config(config)

    # Forward-only-from-set reconcile (spec §6): record Codex thresholds ALREADY
    # crossed this period with alerted_at set but WITHOUT dispatch, so setting a
    # Codex budget mid-period doesn't instant-popup; only LATER crossings fire.
    # Runs OUTSIDE the config_writer_lock (open_db has its own locking). Gated on
    # codex alerts_enabled + thresholds — a Codex budget with alerts off records
    # nothing.
    # 6f writer reroute: routed THROUGH the ingest cycle (opportunistic +
    # exception-wrapped) so the latched crossings are journaled.
    import _cctally_journal as _jr
    _jr.reconcile_budget_config(validated, axes={"codex_budget"})

    codex = validated["codex"]
    amount_usd = codex["amount_usd"]
    stored_period = codex["period"]
    alerts_enabled = codex["alerts_enabled"]
    thresholds = codex["alert_thresholds"]
    if getattr(args, "json", False):
        print(json.dumps({
            "schemaVersion": _BUDGET_JSON_SCHEMA_VERSION,
            "status": "set",
            "vendor": "codex",
            "amount_usd": amount_usd,
            "period": stored_period,
            "alerts_enabled": alerts_enabled,
            "alert_thresholds": list(thresholds),
        }))
        return 0
    alerts_part = "alerts on" if alerts_enabled else "alerts off"
    if thresholds:
        thr_part = " · thresholds " + " ".join(f"{t}%" for t in thresholds)
    else:
        thr_part = " · no thresholds"
    print(
        f"Codex budget set to ${amount_usd:,.2f} · {stored_period} · "
        f"{alerts_part}{thr_part}"
    )
    return 0


def _cmd_budget_unset_codex(args: argparse.Namespace) -> int:
    """`cctally budget unset --vendor codex` — remove the ``budget.codex``
    block entirely (spec §2). Idempotent."""
    c = _cctally()
    removed = False
    with c.config_writer_lock():
        config = c._load_config_unlocked()
        existing = config.get("budget")
        if existing is not None and not isinstance(existing, dict):
            eprint("cctally budget: budget config must be an object")
            return 2
        block = dict(existing or {})
        if block.get("codex") is not None:
            removed = True
        block["codex"] = None
        config["budget"] = block
        c.save_config(config)

    if getattr(args, "json", False):
        print(json.dumps({
            "schemaVersion": _BUDGET_JSON_SCHEMA_VERSION,
            "status": "unset" if removed else "noop", "vendor": "codex",
        }))
        return 0
    if removed:
        print("Codex budget cleared")
    else:
        print("No Codex budget set")
    return 0


def _budget_render_unset(
    args: argparse.Namespace,
    *,
    claude_period: str = "subscription-week",
    project_rows=None,
    has_projects: bool = False,
    project_window_resolved: bool = False,
    codex_cfg=None,
    codex_inputs=None,
    codex_status=None,
    tz=None,
) -> int:
    """No GLOBAL Claude budget set → friendly stdout message, exit 0 (NOT an
    error).

    When per-project budgets ARE configured (``has_projects``), the
    per-project section is STILL rendered below the unset message (spec
    §7.3a) — a project-only configuration is fully supported. A configured
    Codex budget likewise renders as a sibling section (a Codex-only
    configuration is supported). When neither is configured, every output mode
    is byte-identical to the pre-feature behavior (no ``projects``/``codex`` key
    in --json, no extra lines).
    """
    c = _cctally()
    has_codex = codex_cfg is not None
    if getattr(args, "format", None):
        snap = _build_budget_no_budget_snapshot(args)
        snap = _append_project_share_rows(snap, project_rows, has_projects)
        snap = _append_codex_share_rows(
            snap, codex_cfg, codex_inputs, codex_status, tz
        )
        c._share_render_and_emit(snap, args)
        return 0
    if getattr(args, "json", False):
        payload = {
            "schemaVersion": _BUDGET_JSON_SCHEMA_VERSION,
            "status": "unset",
            "weekly_usd": None,
            # `period` is ALWAYS present (spec §5/§10.8) — even with no global
            # Claude budget, the configured/default Claude period rides along so
            # consumers never have to special-case an absent key.
            "period": claude_period,
        }
        if has_codex:
            _append_codex_json(payload, codex_cfg, codex_inputs, codex_status)
        if has_projects:
            _append_project_json(payload, project_rows)
        print(json.dumps(payload))
        return 0
    print("No weekly budget set. Set one with: cctally budget set <amount>.")
    _print_codex_section(codex_cfg, codex_inputs, codex_status, tz, args)
    _print_project_section_or_note(
        project_rows, has_projects, project_window_resolved, args
    )
    return 0


def _budget_verdict_ansi_code(verdict: str) -> str:
    """ANSI color code for a budget verdict: ok→green, warn→amber, over→red."""
    return {"ok": "32", "warn": "33", "over": "31"}.get(verdict, "32")


def _budget_block_lines(
    inputs, status, *, header_label, alerts_line, color, provider="claude",
    tz=None,
) -> list:
    """Render one budget block (header + spent/remaining/pace/projected + the
    alerts footer) as a list of lines. Shared by the Claude top block and the
    Codex sibling so their layout is identical (spec §5). ``header_label`` is
    the fully-formed first line (already carries the period/equivalent-$ cue);
    ``alerts_line`` is the pre-rendered footer.

    ``tz`` is the resolved display zone, the same one ``header_label`` was
    built from. ``None`` means ``display.tz = local``, which is what
    ``format_display_dt`` already treats it as."""
    c = _cctally()
    total_seconds = (inputs.week_end_at - inputs.week_start_at).total_seconds()
    elapsed_days = status.elapsed_fraction * total_seconds / 86400.0
    remaining_days = max(
        0.0, total_seconds * (1.0 - status.elapsed_fraction) / 86400.0
    )
    lines = [header_label, ""]
    lines.append(
        f"  Spent so far    ${status.spent_usd:,.2f}    "
        f"{status.consumption_pct:.1f}% of budget"
    )
    lines.append(f"  Remaining       ${status.remaining_usd:,.2f}")
    lines.append(
        f"  Pace            ${status.daily_pace_usd:,.2f}/day  ·  "
        f"{elapsed_days:.1f} d elapsed"
    )
    lines.append(
        f"  Daily budget    ${status.daily_budget_remaining_usd:,.2f}/day for the "
        f"{remaining_days:.1f} d left to stay under"
    )
    verdict_label = {"ok": "OK", "warn": "WARN", "over": "OVER"}.get(
        status.verdict, status.verdict.upper()
    )
    verdict_glyph = {"ok": "✓", "warn": "⚠", "over": "✗"}.get(status.verdict, "")
    verdict_text = c._style_ansi(
        f"{verdict_glyph} {verdict_label}".strip(),
        _budget_verdict_ansi_code(status.verdict),
        color,
    )
    proj_line = (
        f"  Projected EOW   ${status.projected_eow_low_usd:,.0f}"
        f"–${status.projected_eow_high_usd:,.0f}   →   {verdict_text}"
    )
    if status.low_confidence:
        # #620 S1 D10: `low_confidence` fires when the period is barely
        # elapsed OR nothing has been spent. On a fully elapsed period with
        # zero spend the second disjunct fires and a claim about the first is
        # simply false. Cause-neutral rather than a cause enum: naming the
        # disjunct is new vocabulary and belongs to S2.
        proj_line += "   (LOW CONF — limited evidence)"
    lines.append(proj_line)
    lines.append("")
    lines.append(alerts_line)
    # #620 S1 D11: a warn or over verdict routes to the command that explains
    # where the spend went, over this block's OWN vendor and period. `--until`
    # is inclusive while the period is half-open, so it names the last day
    # inside the window.
    if status.verdict in ("warn", "over"):
        since = inputs.week_start_at
        until = _lib_alert_scope.inclusive_last_day(inputs.week_end_at)
        selector = "" if provider == "claude" else f" --source {provider}"
        lines.append("")
        lines.append("  " + _lib_alert_scope.next_step_line(
            f"cctally project{selector} --since {since:%Y-%m-%d} "
            f"--until {until:%Y-%m-%d}",
            provider=provider,
            window_start=inputs.week_start_at,
            window_end=inputs.week_end_at,
            tz=tz,
        ))
    return lines


def _claude_budget_header(inputs, period, coexists, tz):
    """The Claude block's header line. Byte-identical to the legacy
    ``Weekly budget: $X   (subscription week WS → WE)`` for the
    subscription-week + no-Codex case; switches to the civil-period label (and
    an `equivalent-$` cue) once a Codex budget coexists or the period is
    non-default (spec §5)."""
    period_label = _civil_period_label(
        period, inputs.week_start_at, inputs.week_end_at, tz
    )
    if not coexists:
        # Legacy byte-identical path (subscription-week, no Codex).
        return f"Weekly budget: ${inputs.target_usd:,.2f}   ({period_label})"
    return (
        f"Claude budget: ${inputs.target_usd:,.2f}   ({period_label})"
        f"   — equivalent-$"
    )


def _budget_render_terminal(
    args, budget_cfg, inputs, status, *,
    period="subscription-week", coexists=False, tz=None,
) -> int:
    """Render the §4 Claude status block to stdout. The period header is derived
    from the DISPLAY-TZ civil boundary (spec §3); ``coexists`` switches in the
    vendor label + equivalent-$ cue only when a Codex budget exists or the
    period is non-default (byte-identical legacy render otherwise)."""
    color = _cctally()._supports_color_stdout()
    header = _claude_budget_header(inputs, period, coexists, tz)
    lines = _budget_block_lines(
        inputs, status,
        header_label=header,
        alerts_line=_budget_alerts_line(budget_cfg, status),
        color=color,
        tz=tz,
    )
    print("\n".join(lines))
    return 0


def _print_codex_section(codex_cfg, codex_inputs, codex_status, tz, args) -> None:
    """Print the Codex budget sibling section below the Claude block (spec §5).
    No-op when no Codex budget is configured so the existing terminal output
    stays byte-identical. Layout mirrors the Claude block; the header carries an
    `actual API $` cue (vs Claude's equivalent-$)."""
    if codex_cfg is None or codex_inputs is None:
        return
    c = _cctally()
    color = c._supports_color_stdout()
    period_label = _civil_period_label(
        codex_cfg["period"], codex_inputs.week_start_at,
        codex_inputs.week_end_at, tz,
    )
    header = (
        f"Codex budget: ${codex_inputs.target_usd:,.2f}   ({period_label})"
        f"   — actual API $"
    )
    # The Codex alerts footer reads the codex block's own enabled/thresholds.
    alerts_line = _budget_alerts_line(
        {
            "alerts_enabled": codex_cfg["alerts_enabled"],
            "alert_thresholds": codex_cfg["alert_thresholds"],
        },
        codex_status,
    )
    lines = _budget_block_lines(
        codex_inputs, codex_status,
        header_label=header, alerts_line=alerts_line, color=color,
        provider="codex", tz=tz,
    )
    print("\n" + "\n".join(lines))


def _budget_alerts_line(budget_cfg, status) -> str:
    """Render the "Alerts: ..." footer line: on/off + thresholds + crossed."""
    enabled = budget_cfg["alerts_enabled"]
    thresholds = budget_cfg["alert_thresholds"]
    if not enabled:
        return "  Alerts: off"
    if not thresholds:
        return "  Alerts: on · no thresholds configured"
    thr_str = " · ".join(f"{t}%" for t in thresholds)
    crossed = status.crossed_thresholds
    if crossed:
        crossed_str = ", ".join(f"{t}%" for t in crossed)
        tail = f"({crossed_str} crossed)"
    else:
        tail = "(none crossed yet)"
    return f"  Alerts: on · thresholds {thr_str} · {tail}"


def _budget_emit_json(
    budget_cfg, inputs, status, *, project_rows=None, has_projects=False,
    period="subscription-week", codex_cfg=None, codex_inputs=None,
    codex_status=None,
) -> int:
    """Emit the full BudgetStatus + config echo + window as JSON (schemaVersion 1).
    Window timestamps are `…Z`, ignoring display.tz (every --json is UTC).

    Additive (no schemaVersion bump — spec §5/§10.8): a ``period`` string
    (ALWAYS present) + a gated ``codex`` sibling object (only when a Codex
    budget is configured, like ``projects``). When per-project budgets are
    configured (``has_projects``), an additive ``projects: [...]`` array is
    appended. The terminal output stays byte-identical for the legacy case;
    the --json golden is regenerated to carry ``period``."""
    payload = {
        "schemaVersion": _BUDGET_JSON_SCHEMA_VERSION,
        "status": "ok",
        "weekly_usd": inputs.target_usd,
        "period": period,
        "alerts_enabled": budget_cfg["alerts_enabled"],
        "alert_thresholds": list(budget_cfg["alert_thresholds"]),
        "week_start_at": _iso_z(inputs.week_start_at),
        "week_end_at": _iso_z(inputs.week_end_at),
        "as_of": _iso_z(inputs.now),
        "spent_usd": status.spent_usd,
        "remaining_usd": status.remaining_usd,
        "consumption_pct": status.consumption_pct,
        "elapsed_fraction": status.elapsed_fraction,
        "projected_eow_low_usd": status.projected_eow_low_usd,
        "projected_eow_high_usd": status.projected_eow_high_usd,
        "week_avg_projection_usd": status.week_avg_projection_usd,
        "daily_pace_usd": status.daily_pace_usd,
        "daily_budget_remaining_usd": status.daily_budget_remaining_usd,
        "verdict": status.verdict,
        "low_confidence": status.low_confidence,
        "crossed_thresholds": list(status.crossed_thresholds),
    }
    if codex_cfg is not None:
        _append_codex_json(payload, codex_cfg, codex_inputs, codex_status)
    if has_projects:
        _append_project_json(payload, project_rows)
    print(json.dumps(payload))
    return 0


def _append_codex_json(payload, codex_cfg, codex_inputs, codex_status) -> None:
    """Attach the additive, gated ``codex`` sibling object to a budget --json
    payload (spec §5). Gated exactly like ``projects`` — only emitted when a
    Codex budget is configured, so unconfigured users keep the smaller payload.
    The amount key is ``amount_usd`` (NOT ``weekly_usd`` — a misnomer inside a
    monthly Codex block); the status fields mirror the Claude top level."""
    payload["codex"] = {
        "amount_usd": codex_inputs.target_usd,
        "period": codex_cfg["period"],
        "alerts_enabled": codex_cfg["alerts_enabled"],
        "alert_thresholds": list(codex_cfg["alert_thresholds"]),
        "period_start_at": _iso_z(codex_inputs.week_start_at),
        "period_end_at": _iso_z(codex_inputs.week_end_at),
        "as_of": _iso_z(codex_inputs.now),
        "spent_usd": codex_status.spent_usd,
        "remaining_usd": codex_status.remaining_usd,
        "consumption_pct": codex_status.consumption_pct,
        "elapsed_fraction": codex_status.elapsed_fraction,
        "projected_eow_low_usd": codex_status.projected_eow_low_usd,
        "projected_eow_high_usd": codex_status.projected_eow_high_usd,
        "week_avg_projection_usd": codex_status.week_avg_projection_usd,
        "daily_pace_usd": codex_status.daily_pace_usd,
        "daily_budget_remaining_usd": codex_status.daily_budget_remaining_usd,
        "verdict": codex_status.verdict,
        "low_confidence": codex_status.low_confidence,
        "crossed_thresholds": list(codex_status.crossed_thresholds),
    }


def _build_project_budget_rows(conn, budget_cfg, now_utc):
    """Build per-project budget status dicts for the configured projects.

    Returns ``None`` when no budget week window resolves (no usage snapshot
    yet) — the caller renders the "no usage data yet this week" note instead
    of a table. Otherwise a list of dicts (one per configured project),
    SORTED by ``consumption_pct`` descending, each carrying the same verdict
    fields as the global status (from one ``compute_budget_status`` codepath).

    Spend is the shared ``_sum_cost_by_project`` scan over the current week
    ``[week_start_at, now]``; the recent-rate input is a SECOND scan over the
    CLAMPED trailing-24h window ``[max(week_start_at, now-24h), now]``. The
    clamp at ``week_start_at`` is MANDATORY (spec §7.1): without it a fresh
    week (``now < week_start + 24h``) pulls pre-reset spend into
    ``rate_recent`` and false-WARN/OVERs a project. Mirrors the global
    ``_build_budget_status_inputs`` (forecast.py) exactly.

    A configured ``project_key`` with no matching entry this week (deleted /
    moved / never-matched repo, spec §7.2) is absent from both scan maps →
    ``spent=0`` / ``recent_24h=0`` → a ``$0 / 0% / ok`` row, never an error.
    """
    c = _cctally()
    window = _resolve_current_budget_window(conn, now_utc)
    if window is None:
        return None
    week_start_at, week_end_at = window
    week = c._sum_cost_by_project(week_start_at, now_utc, mode="auto")
    recent_start = max(week_start_at, now_utc - dt.timedelta(hours=24))
    last24h = c._sum_cost_by_project(recent_start, now_utc, mode="auto")
    thresholds = tuple(budget_cfg["alert_thresholds"])

    # Collision-aware labels via the shared primitive (#130). Same-basename
    # roots (/work/app + /personal/app) get a parent segment ("app (work)");
    # uniquely-named roots keep their bare display_key.
    labels = c._project_budget_labels(budget_cfg["projects"])

    rows = []
    for key, target in budget_cfg["projects"].items():
        inputs = c.BudgetInputs(
            target_usd=float(target),
            spent_usd=float(week.get(key, 0.0)),
            recent_24h_usd=float(last24h.get(key, 0.0)),
            week_start_at=week_start_at,
            week_end_at=week_end_at,
            now=now_utc,
            alert_thresholds=thresholds,
        )
        status = c.compute_budget_status(inputs)
        label = labels[key]
        rows.append({
            "project": label,
            "project_key": key,
            "budget_usd": float(target),
            "spent_usd": status.spent_usd,
            "consumption_pct": status.consumption_pct,
            "verdict": status.verdict,
            "low_confidence": status.low_confidence,
        })
    rows.sort(key=lambda r: r["consumption_pct"], reverse=True)
    return rows


def _render_project_budget_section(rows, *, color: bool) -> str:
    """Render the per-project budget table as plain aligned text below the
    global status block (spec §7.3). Columns:
    ``Project · Budget · Spent · Used % · Verdict`` (LOW CONF cue), already
    sorted by Used % desc by ``_build_project_budget_rows``."""
    c = _cctally()
    headers = ["Project", "Budget", "Spent", "Used %", "Verdict"]
    body = []
    for r in rows:
        verdict_label = {"ok": "OK", "warn": "WARN", "over": "OVER"}.get(
            r["verdict"], r["verdict"].upper()
        )
        if r["low_confidence"]:
            verdict_label += " (LOW CONF)"
        body.append([
            r["project"],
            f"${r['budget_usd']:,.2f}",
            f"${r['spent_usd']:,.2f}",
            f"{r['consumption_pct']:.1f}%",
            verdict_label,
        ])
    # Column widths sized to content (header + every cell).
    widths = [len(h) for h in headers]
    for cells in body:
        for i, cell in enumerate(cells):
            widths[i] = max(widths[i], len(cell))
    # Project + Verdict left-aligned; the three money/percent columns right.
    aligns = ["<", ">", ">", ">", "<"]

    def _fmt_row(cells):
        return "  ".join(
            f"{cell:{aligns[i]}{widths[i]}}" for i, cell in enumerate(cells)
        )

    lines = ["", "Per-project budgets:", "", ("  " + _fmt_row(headers)).rstrip()]
    for cells, r in zip(body, rows):
        rendered = ("  " + _fmt_row(cells)).rstrip()
        if color:
            code = _budget_verdict_ansi_code(r["verdict"])
            rendered = c._style_ansi(rendered, code, color)
        lines.append(rendered)
    return "\n".join(lines)


def _print_project_section_or_note(rows, has_projects, window_resolved, args):
    """Terminal helper: when projects are configured, print either the
    per-project table (window resolved) or a brief no-data note (parallel to
    the global no-data text, spec §7.3a). No-op when projects are empty so the
    existing global terminal output stays byte-identical."""
    if not has_projects:
        return
    c = _cctally()
    if not window_resolved:
        print("\nPer-project budgets: no usage data yet this week.")
        return
    print(_render_project_budget_section(rows, color=c._supports_color_stdout()))


def _append_project_share_rows(snap, rows, has_projects):
    """Append per-project ProjectCell rows to a budget ShareSnapshot so the
    share-output anonymization chokepoint (the preparation pass
    ``_lib_share.render()`` runs over the raw snapshot) rewrites the
    basenames under default output and reveals them under ``--reveal-projects``
    (spec §7.5). No-op when projects are empty → existing share goldens stay
    byte-identical. Project names go through ``ProjectCell`` (the single
    anonymization chokepoint); the [Anonymization fails closed] invariant
    applies."""
    if not has_projects or not rows:
        return snap
    c = _cctally()
    _lib_share = c._share_load_lib()
    # Reuse the snapshot's 2-col (Metric/Value) shape but render each project
    # as a ProjectCell in the metric column + its spend in the value.
    extra_rows = []
    # A header-ish separator row keeps the per-project block visually distinct
    # without changing the column schema.
    extra_rows.append(_lib_share.Row(cells={
        "metric": _lib_share.TextCell("— Per-project budgets —"),
        "value": _lib_share.TextCell(""),
    }))
    for r in rows:
        verdict = r["verdict"].upper()
        # Explicit rank via ProjectCell.rank_cost (#130) — spend-ranks the
        # anonymized labels (matching the `project` share convention) without a
        # hidden MoneyCell. Budget / consumption / verdict stay in the visible
        # `value` TextCell.
        extra_rows.append(_lib_share.Row(cells={
            "metric": _lib_share.ProjectCell(r["project"], rank_cost=r["spent_usd"]),
            "value": _lib_share.TextCell(
                f"${r['spent_usd']:,.2f} / ${r['budget_usd']:,.2f} "
                f"({r['consumption_pct']:.0f}%) {verdict}"
            ),
        }))
    return _replace_snapshot_rows(snap, tuple(snap.rows) + tuple(extra_rows))


def _replace_snapshot_rows(snap, rows):
    """Return a copy of ``snap`` with ``rows`` replaced (frozen dataclass)."""
    return replace(snap, rows=rows)


def _append_project_json(payload: dict, project_rows) -> None:
    """Attach the additive ``projects[]`` array to a budget ``--json`` payload
    (spec §7.4). Always present when this helper is called (the caller has
    already gated on ``has_projects``); empty ``project_rows`` → ``[]`` so a
    project-only configuration with no resolvable rows still emits the key.
    Single chokepoint for the three ``--json`` paths (full status / no-data /
    unset) so the append shape stays identical across them."""
    payload["projects"] = (
        _project_rows_json(project_rows) if project_rows else []
    )


def _project_rows_json(rows) -> list:
    """Project the per-project status dicts onto the additive ``projects[]``
    JSON shape (spec §7.4): real paths, no anonymization (every --json emits
    real values, like ``project --json``)."""
    return [
        {
            "project": r["project"],
            "project_key": r["project_key"],
            "budget_usd": r["budget_usd"],
            "spent_usd": r["spent_usd"],
            "consumption_pct": r["consumption_pct"],
            "verdict": r["verdict"],
            "low_confidence": r["low_confidence"],
        }
        for r in rows
    ]


def _append_codex_share_rows(snap, codex_cfg, codex_inputs, codex_status, tz):
    """Append the Codex budget section to a budget ShareSnapshot (spec §5). The
    Codex figures are vendor-level (no project names) → nothing new to
    anonymize. No-op when no Codex budget is configured so existing share
    goldens stay byte-identical."""
    if codex_cfg is None or codex_inputs is None:
        return snap
    c = _cctally()
    _lib_share = c._share_load_lib()
    extra_rows = [
        _lib_share.Row(cells={
            "metric": _lib_share.TextCell("— Codex budget (actual API $) —"),
            "value": _lib_share.TextCell(""),
        }),
        _lib_share.Row(cells={
            "metric": _lib_share.TextCell("Codex budget"),
            "value": _lib_share.MoneyCell(codex_inputs.target_usd),
        }),
        _lib_share.Row(cells={
            "metric": _lib_share.TextCell("Codex spent so far"),
            "value": _lib_share.MoneyCell(codex_status.spent_usd),
        }),
        _lib_share.Row(cells={
            "metric": _lib_share.TextCell("Codex consumption"),
            "value": _lib_share.PercentCell(codex_status.consumption_pct),
        }),
        _lib_share.Row(cells={
            "metric": _lib_share.TextCell("Codex remaining"),
            "value": _lib_share.MoneyCell(codex_status.remaining_usd),
        }),
        _lib_share.Row(cells={
            "metric": _lib_share.TextCell("Codex verdict"),
            "value": _lib_share.TextCell(codex_status.verdict.upper()),
        }),
    ]
    return _replace_snapshot_rows(snap, tuple(snap.rows) + tuple(extra_rows))


def _build_budget_snapshot(
    args, budget_cfg, inputs, status, *,
    period="subscription-week", tz=None,
):
    """Build a `_lib_share.ShareSnapshot` (cmd="budget") for `--format` output.

    This builds the GLOBAL budget rows only; when per-project budgets are
    configured, `_append_project_share_rows` appends ProjectCell rows so
    `--reveal-projects` reveals (or, by default, `render()`'s preparation
    pass anonymizes) the per-project
    basenames via the share chokepoint. No parallel renderer; the gate calls
    `_share_render_and_emit(snap, args)`.

    ``period`` selects the artifact's period label + title (code-review #3):
    a Claude *calendar* period (calendar-week / calendar-month) renders the
    DISPLAY-TZ civil label (e.g. ``calendar month 2026-06``) — matching the
    terminal header — instead of the UTC-instant ``week of <month-1st>``
    date-range. The legacy subscription-week artifact stays byte-identical."""
    c = _cctally()
    _lib_share = c._share_load_lib()
    tz_label = c._share_display_tz_label(getattr(args, "_resolved_tz", None))
    if period in {"calendar-week", "calendar-month"}:
        # Civil period label off the display-tz boundary (NOT the UTC instant),
        # so a month/week artifact reads "calendar month 2026-06" / "calendar
        # week 2026-06-08 → 06-15" — the same label the terminal header uses.
        period_label = _civil_period_label(
            period, inputs.week_start_at, inputs.week_end_at, tz
        )
        title = f"Budget — {period_label}"
    else:
        # subscription-week: legacy date-range label + "week of …" title
        # (byte-identical to the pre-feature artifact).
        period_label = c._share_period_label(
            inputs.week_start_at, inputs.week_end_at, tz_label
        )
        title = f"Budget — week of {inputs.week_start_at.date().isoformat()}"
    period_spec = _lib_share.PeriodSpec(
        start=inputs.week_start_at, end=inputs.week_end_at,
        display_tz=tz_label, label=period_label,
    )
    columns = (
        _lib_share.ColumnSpec(key="metric", label="Metric", align="left"),
        _lib_share.ColumnSpec(key="value", label="Value", align="right",
                              emphasis=True),
    )
    rows = (
        _lib_share.Row(cells={"metric": _lib_share.TextCell("Spent so far"),
                              "value": _lib_share.MoneyCell(status.spent_usd)}),
        _lib_share.Row(cells={"metric": _lib_share.TextCell("Consumption"),
                              "value": _lib_share.PercentCell(status.consumption_pct)}),
        _lib_share.Row(cells={"metric": _lib_share.TextCell("Remaining"),
                              "value": _lib_share.MoneyCell(status.remaining_usd)}),
        _lib_share.Row(cells={"metric": _lib_share.TextCell("Daily pace"),
                              "value": _lib_share.MoneyCell(status.daily_pace_usd)}),
        _lib_share.Row(cells={"metric": _lib_share.TextCell("Projected EOW (low)"),
                              "value": _lib_share.MoneyCell(status.projected_eow_low_usd)}),
        _lib_share.Row(cells={"metric": _lib_share.TextCell("Projected EOW (high)"),
                              "value": _lib_share.MoneyCell(status.projected_eow_high_usd)}),
    )
    # #620 S1 D10 — the same neutral string the terminal renders, because the
    # shared artifact and the terminal describe one status.
    notes = ("LOW CONF — limited evidence",) if status.low_confidence else ()
    return _lib_share.ShareSnapshot(
        cmd="budget",
        title=title,
        # #503 S2 D5 — the facts strip states the period and the
        # privacy mode; the theme is dropped deliberately.
        subtitle=None,
        period=period_spec,
        columns=columns,
        rows=rows,
        chart=None,
        totals=(
            _lib_share.Totalled(label="Verdict", value=status.verdict.upper()),
            _lib_share.Totalled(label="Budget", value=f"${inputs.target_usd:,.2f}"),
        ),
        notes=notes,
        generated_at=c._share_now_utc(),
        version=c._share_resolve_version(),
    )


def _build_budget_no_data_snapshot(args, budget_cfg, now_utc):
    """Share snapshot for "budget set but no usage data yet this week" — a
    uniformly-shaped artifact rather than free-form text. Computes the real
    subscription-week boundaries from config so the period label is meaningful."""
    c = _cctally()
    _lib_share = c._share_load_lib()
    config = c._load_claude_config_for_args(args)
    tz = getattr(args, "_resolved_tz", None)
    tz_label = c._share_display_tz_label(tz)
    week_start_name = get_week_start_name(
        config, getattr(args, "week_start_name", None)
    )
    ws_date, we_date = compute_week_bounds(now_utc, week_start_name)
    # Grounded in the zone `tz_label` names (#503 S2 D7), not host-local.
    week_start_dt = c._share_ground_civil_date(ws_date, tz)
    week_end_dt = c._share_ground_civil_date(we_date + dt.timedelta(days=1), tz)
    period_label = c._share_period_label(week_start_dt, week_end_dt, tz_label)
    target = budget_cfg["weekly_usd"]
    return _lib_share.ShareSnapshot(
        cmd="budget",
        title=f"Budget — week of {week_start_dt.date().isoformat()}",
        # #503 S2 D5 — the facts strip states the period and the
        # privacy mode; the theme is dropped deliberately.
        subtitle=None,
        period=_lib_share.PeriodSpec(
            start=week_start_dt, end=week_end_dt,
            display_tz=tz_label, label=period_label,
        ),
        columns=(
            _lib_share.ColumnSpec(key="metric", label="Metric", align="left"),
            _lib_share.ColumnSpec(key="value", label="Value", align="right",
                                  emphasis=True),
        ),
        rows=(
            _lib_share.Row(cells={
                "metric": _lib_share.TextCell("Weekly budget"),
                "value": _lib_share.MoneyCell(float(target)),
            }),
        ),
        chart=None,
        totals=(),
        notes=("No usage data recorded for this week yet — run "
               "cctally record-usage to populate.",),
        generated_at=c._share_now_utc(),
        version=c._share_resolve_version(),
    )


def _build_budget_no_budget_snapshot(args):
    """Share snapshot for the "no budget set" status — a uniform artifact."""
    c = _cctally()
    _lib_share = c._share_load_lib()
    now_utc = _command_as_of()
    tz = getattr(args, "_resolved_tz", None)
    if tz is None:
        # Purely defensive: the sole caller (_budget_render_unset) already
        # resolves args._resolved_tz before dispatch, so this rarely fires —
        # resolve here anyway so the artifact always carries a tz label.
        config = c._load_claude_config_for_args(args)
        tz = c.resolve_display_tz(args, config)
    tz_label = c._share_display_tz_label(tz)
    period_label = c._share_period_label(now_utc, now_utc, tz_label)
    return _lib_share.ShareSnapshot(
        cmd="budget",
        title="Budget — no budget set",
        # #503 S2 D5 — the facts strip states the period and the
        # privacy mode; the theme is dropped deliberately.
        subtitle=None,
        period=_lib_share.PeriodSpec(
            start=now_utc, end=now_utc, display_tz=tz_label, label=period_label,
        ),
        columns=(
            _lib_share.ColumnSpec(key="metric", label="Metric", align="left"),
            _lib_share.ColumnSpec(key="value", label="Value", align="right",
                                  emphasis=True),
        ),
        rows=(),
        chart=None,
        totals=(),
        notes=("No weekly budget set. Set one with: cctally budget set <amount>.",),
        generated_at=c._share_now_utc(),
        version=c._share_resolve_version(),
    )
