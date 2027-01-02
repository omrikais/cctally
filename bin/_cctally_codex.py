# bin/_cctally_codex.py
"""Codex (OpenAI) parity command family.

Holds the four codex commands — `cmd_codex_daily`, `cmd_codex_monthly`,
`cmd_codex_weekly`, `cmd_codex_session` — their speed/tz resolvers
(`_resolve_codex_speed`, `_resolve_codex_tz_name`) and the cost-stats/debug cluster
(`_CodexCostSample`, `_CodexCostStats`, `_compute_codex_cost_stats`,
`_render_codex_cost_report`, `_emit_codex_debug_samples_if_set`).

Honest *name* imports are KERNEL-ONLY (`_cctally_core`). This module
references the bin/cctally RE-EXPORTED names of every library kernel it
needs (`build_codex_daily_view`, `_calculate_codex_entry_cost`,
`_render_codex_session_table`, …) — NOT the `_lib_*` module objects — so
NO qualified `_lib_*` import is required; every such name is reached via
the call-time `_cctally()` accessor so test monkeypatches through
`cctally`'s namespace are preserved (spec §3.1). The codex path-resolvers
`_codex_home_roots`/`_codex_session_roots` STAY in bin/cctally (shared
with cache/doctor/aggregators) and are reached via `c.`.

THE SHARED DEBUG GUARD: `_DEBUG_REPORT_EMITTED` STAYS in bin/cctally
(module-global); `_emit_codex_debug_samples_if_set` reaches it via
`c._DEBUG_REPORT_EMITTED` for BOTH read and write — there is NO `global`
declaration here (spec §3.3).

bin/cctally re-exports EVERY moved symbol (eager): the parser resolves
`c.cmd_codex_*`; tests reach `mod._compute_codex_cost_stats` /
`mod._render_codex_cost_report` / `cc._resolve_codex_speed` off the `cctally` namespace.

Spec: docs/superpowers/specs/2026-05-31-extract-codex-reporting-cmd-design.md
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import sys
from dataclasses import dataclass, field, replace
from datetime import timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from _cctally_core import WEEKDAY_MAP, _command_as_of, eprint, get_week_start_name
from _lib_display_tz import _resolve_tz, format_display_dt, resolve_display_tz_name


UTC = timezone.utc


def _cctally():
    """Resolve the current `cctally` module at call-time (spec §3.1)."""
    return sys.modules["cctally"]


# === moved verbatim from bin/cctally (Regions A–C) ===


@dataclass
class _CodexCostSample:
    file: str
    timestamp: str
    model: str
    calculated_cost: float
    usage: dict
    is_fallback: bool


@dataclass
class _CodexCostStats:
    command_label: str | None = None
    total_entries: int = 0
    total_cost: float = 0.0
    model_counts: dict = field(default_factory=dict)
    fallback_models: set = field(default_factory=set)
    samples: list = field(default_factory=list)


def _compute_codex_cost_stats(entries, speed: str = "auto"):
    """Walk ``entries: Iterable[CodexEntry]`` and compute the totals +
    per-entry computed-cost samples that ``_render_codex_cost_report``
    consumes (issue #92).

    Unlike the Claude ``_compute_pricing_mismatch_stats`` there is no
    recorded cost to diff against, so every entry contributes a sample.
    Samples are collected for all entries and sorted descending by
    computed cost; the renderer slices to ``--debug-samples``. (Memory is
    O(entries); acceptable for typical codex histories and symmetric with
    the Claude helper, which retains its full discrepancy list.)

    Cost + fallback resolution mirror the live aggregation path:
    ``_calculate_codex_entry_cost`` (LiteLLM token semantics) and
    ``_resolve_codex_pricing`` (unknown model → ``gpt-5`` fallback).
    """
    c = _cctally()
    stats = _CodexCostStats()
    for entry in entries:
        stats.total_entries += 1
        stats.model_counts[entry.model] = (
            stats.model_counts.get(entry.model, 0) + 1
        )
        _, is_fallback = c._resolve_codex_pricing(entry.model)
        if is_fallback:
            stats.fallback_models.add(entry.model)
        cost = c._calculate_codex_entry_cost(
            entry.model,
            entry.input_tokens,
            entry.cached_input_tokens,
            entry.output_tokens,
            entry.reasoning_output_tokens,
            speed=c.codex_entry_speed(speed, entry.service_tier),
        )
        stats.total_cost += cost
        stats.samples.append(_CodexCostSample(
            file=os.path.basename(entry.source_path),
            timestamp=entry.timestamp.isoformat(),
            model=entry.model,
            calculated_cost=cost,
            usage={
                "input_tokens": entry.input_tokens,
                "cached_input_tokens": entry.cached_input_tokens,
                "output_tokens": entry.output_tokens,
                "reasoning_output_tokens": entry.reasoning_output_tokens,
                "total_tokens": entry.total_tokens,
            },
            is_fallback=is_fallback,
        ))
    # Stable sort: equal-cost samples keep iteration order (mirrors the
    # Claude helper's iteration-order discrepancy list).
    stats.samples.sort(key=lambda s: -s.calculated_cost)
    return stats


def _render_codex_cost_report(stats, sample_limit):
    """Return the codex --debug report as a list of stderr lines (issue #92).

    Structurally parallel to ``_render_pricing_mismatch_report`` but with
    no match/mismatch framing (codex has no recorded cost):

      - Early-return ``"No Codex usage data found to analyze."`` when
        ``total_entries == 0``.
      - Totals header: entries processed, models seen (count desc, ties
        by name asc; fallback models tagged ``(N, fallback→gpt-5)``),
        total computed cost.
      - ``Command: cctally <label>`` self-identifier when set (parity
        with the Claude report's one non-upstream line).
      - Sample block omitted when ``sample_limit == 0`` or no samples;
        header prints the requested ``sample_limit`` (upstream parity).
        Each sample carries ``Recorded cost: (none)`` and a
        ``(fallback→gpt-5)`` model-line marker when applicable.
    """
    c = _cctally()
    out = []
    if stats.total_entries == 0:
        out.append("No Codex usage data found to analyze.")
        return out

    fallback = c.CODEX_LEGACY_FALLBACK_MODEL
    parts = []
    for model, count in sorted(
        stats.model_counts.items(), key=lambda kv: (-kv[1], kv[0]),
    ):
        if model in stats.fallback_models:
            parts.append(f"{model} ({count:,}, fallback→{fallback})")
        else:
            parts.append(f"{model} ({count:,})")

    out.append("")
    out.append("=== Codex Pricing Debug Report ===")
    if stats.command_label:
        out.append(f"Command: cctally {stats.command_label}")
    out.append(f"Total entries processed: {stats.total_entries:,}")
    out.append(f"Models seen: {', '.join(parts)}")
    out.append(f"Total computed cost: ${stats.total_cost:.6f}")

    if stats.samples and sample_limit > 0:
        out.append("")
        out.append(f"=== Sample Top Entries (first {sample_limit}) ===")
        for s in stats.samples[:sample_limit]:
            model_line = (
                f"{s.model} (fallback→{fallback})"
                if s.is_fallback else s.model
            )
            out.append(f"File: {s.file}")
            out.append(f"Timestamp: {s.timestamp}")
            out.append(f"Model: {model_line}")
            out.append("Recorded cost: (none)")
            out.append(f"Calculated cost: ${s.calculated_cost:.6f}")
            out.append(f"Tokens: {json.dumps(s.usage)}")
            out.append("---")
    return out


def _emit_codex_debug_samples_if_set(
    args,
    entries,
    *,
    command_label: str,
    speed: str = "auto",
) -> None:
    """Emit the codex --debug report once per process when ``args.debug``
    is True (issue #92).

    ``entries`` is an eager ``list[CodexEntry]`` — each ``cmd_codex_*`` body
    already loads them via ``get_codex_entries`` before this call, so unlike
    the Claude helper there is no deferred-loader variant. Shares the
    process-wide ``_DEBUG_REPORT_EMITTED`` guard with
    ``_emit_debug_samples_if_set`` so a single CLI invocation emits one
    report regardless of family.
    """
    c = _cctally()
    if c._DEBUG_REPORT_EMITTED:
        return
    if not getattr(args, "debug", False):
        return
    sample_limit = int(getattr(args, "debug_samples", 5))
    stats = _compute_codex_cost_stats(entries, speed=speed)
    stats.command_label = command_label
    for line in _render_codex_cost_report(stats, sample_limit):
        eprint(line)
    c._DEBUG_REPORT_EMITTED = True


def _codex_report_entries(c, range_start, range_end, *, speed, account_key=None):
    """A Codex report's ``get_codex_entries`` read, of one account with an
    ``account_key`` (#1278; it then refuses rather than degrade to a read that
    knows no accounts). #1106 6.7: an ingest that
    found cache.db write-locked past the busy timeout becomes
    ``CodexTotalsBusy`` (exit 3 with the busy sentence), before any debug
    sample or render."""
    # #1195 6.14: also a Claude busy met by the sync's own post-unlock quota
    # reconciliation (a replayed Claude operation), raised directly or
    # wrapped by the correction-recovery retry; the reads are report-owned.
    with c.codex_busy_boundary(c.CodexTotalsBusy):
        return c.get_codex_entries(
            range_start, range_end, speed=speed,
            **({} if account_key is None else {"account_key": account_key}))


def _codex_entries_of_session(c, entries, wanted: str):
    """The entries of the rollout files whose row `codex session` identifies
    as ``wanted``: by the UUID of the row, which is its first entry's, or by
    the JSON's ``sessionId`` (#1278). A session that continued in another
    file keeps both rows."""
    uuids = {}
    for entry in entries:
        uuids.setdefault(entry.source_path, entry.session_id)
    kept = {path for path, uuid in uuids.items()
            if wanted in (uuid, c._session_path_parts(path)[0])}
    return [entry for entry in entries if entry.source_path in kept]


def _top_codex_sessions(c, view, sessions, top_n: int):
    """``(view, rows)`` of an artifact's ``top_n`` most expensive sessions,
    the totals being theirs; equal costs keep the order of ``sessions``."""
    rows = sorted(sessions, key=lambda row: -row.cost_usd)[:top_n]
    cost, tokens = c._load_sibling("_lib_view_models")._codex_bucket_totals(rows)
    return replace(view, rows=tuple(rows), total_sessions=len(rows),
                   total_cost_usd=cost, total_tokens=tokens), rows


def _resolve_codex_tz_name(args: argparse.Namespace,
                           config: "dict | None") -> "str | None":
    """Resolve the IANA tz NAME (or None for host-local) used by Codex
    aggregators (`codex-{daily,monthly,weekly,session}`).

    Precedence (F2 fix):
      1. Explicit `--tz <anything>` flag → use it (None on canonical "local").
      2. Explicit `display.tz` set in config → use it (None on "local").
      3. Else fall back to upstream's `--timezone` (drop-in parity).
      4. Else None (host local).

    Steps 1+2 funnel through `resolve_display_tz`; step 3+4 are the
    pre-existing fallback path. The bug `resolve_display_tz` could not
    fix on its own: it returns None for both "explicit local" AND
    "implicit local fallback when no config exists", which collapsed the
    two semantically distinct cases. We disambiguate by inspecting
    `args.tz` and `config["display"]["tz"]` directly.
    """
    c = _cctally()
    flag_set = (
        getattr(args, "tz", None) is not None
        and str(getattr(args, "tz")).strip() != ""
    )
    if flag_set or c._config_has_explicit_display_tz(config):
        tz_obj = c.resolve_display_tz(args, config)
        return tz_obj.key if tz_obj is not None else None
    # No explicit display tz pin → defer to upstream's --timezone, then
    # host-local as the final default.
    return getattr(args, "timezone", None)


def _resolve_codex_speed(requested: str) -> str:
    """Retain the selector until the pricing boundary sees each request."""
    return requested


def _codex_floored_percent(used_percent: float) -> int:
    """The integer percent a person reads (snap up by 1e-9 before floor)."""
    return math.floor(used_percent + 1e-9)


def _build_codex_current_window_share_snapshot(lib, view, rows):
    """`codex weekly --current-window` artifact (spec §5.8).

    One concrete zone serves the label and every time: the effective tz name
    verbatim, else the host zone's resolved name. The period is the real
    instant range window start → ``as_of``; the ``Window`` cell is the start
    date recomputed in that zone; no root, logical-key or account identifier
    enters the artifact."""
    c = _cctally()
    facts = view.current_window
    share_zone_name = facts.zone_name or resolve_display_tz_name(None)
    share_zone = ZoneInfo(share_zone_name)

    def when(value):
        return format_display_dt(
            value, share_zone, fmt="%b %d, %Y %H:%M", suffix=False)

    start, end = facts.start_at, facts.as_of
    note = (
        f"Window: {when(start)} → now ({when(end)}), {share_zone_name}"
        f" · resets {when(facts.resets_at)}"
        f" · {_codex_floored_percent(facts.used_percent)}% used"
    )
    cell = start.astimezone(share_zone).date().isoformat()
    period_label = (
        f"{cell} → {end.astimezone(share_zone).date().isoformat()}"
        f" ({share_zone_name})"
    )
    columns = (
        lib.ColumnSpec(key="bucket", label="Window"),
        lib.ColumnSpec(key="tokens", label="Tokens", align="right"),
        lib.ColumnSpec(key="cost", label="$ Cost", align="right"),
    )
    table_rows = tuple(
        lib.Row(cells={
            "bucket": lib.TextCell(cell),
            "tokens": lib.TextCell(f"{int(getattr(row, 'total_tokens', 0)):,}"),
            "cost": lib.MoneyCell(float(getattr(row, "cost_usd", 0.0))),
        })
        for row in rows
    )
    return lib.ShareSnapshot(
        cmd="codex-weekly",
        title="Codex Token Usage — Current Reset Window",
        subtitle=None,
        period=lib.PeriodSpec(
            start=start, end=end, display_tz=share_zone_name, label=period_label),
        columns=columns,
        rows=table_rows,
        chart=None,
        totals=(
            lib.Totalled(label="Total", value=f"${float(getattr(view, 'total_cost_usd', 0.0)):,.2f}"),
        ),
        notes=(note,),
        generated_at=end,
        version=c._share_resolve_version(),
        source="codex",
        source_label="Codex",
        availability="empty" if not rows else "ok",
    )


def _build_codex_share_snapshot(command: str, view, rows):
    """Build the four established Codex report artifacts without path fields."""
    c = _cctally()
    lib = c._share_load_lib()
    if getattr(view, "current_window", None) is not None:
        return _build_codex_current_window_share_snapshot(lib, view, rows)
    end = getattr(view, "period_end", None) or _command_as_of()
    view_start = getattr(view, "period_start", None)
    start = view_start or end
    if end < start:
        start = end
    # RESOLVED, not passed through (#503 S2 D7). The view's label comes
    # from `_lib_view_models._codex_tz_label`, which returns whatever
    # `--timezone` was given verbatim and otherwise falls back to
    # `_local_tz_name()` — so it can carry a bare `UTC`, which is not a
    # loadable ZoneInfo key on a case-sensitive filesystem, or a non-IANA
    # abbreviation such as `IST`. Either would leave one artifact reading
    # `(UTC)` beside a sibling reading `(Etc/UTC)`. Resolving here makes
    # the label a concrete IANA zone whatever the view carried.
    display_tz = resolve_display_tz_name(
        getattr(view, "display_tz_label", None) or None)
    # `period_start` on a bucketed Codex view is a CALENDAR LABEL — the
    # oldest visible `YYYY-MM-DD` / `YYYY-MM` bucket, which
    # `_lib_view_models` lifts with `datetime.combine(..., tzinfo=UTC)`.
    # `period_end` is a real instant (`now_utc`), so the two boundaries
    # are of different kinds and the per-period `civil_bucket` flag
    # cannot express them. Ground the label at midnight in the zone the
    # artifact names instead, which makes `period_civil_dates` recover
    # the same bucket in every zone while the end still converts
    # (#503 S2 D7). The VIEW declares which it carries through
    # `period_civil_bucket`, because the value alone cannot say: an empty
    # view's `period_start` is a real instant that happens to sit at
    # whatever time "now" is, and `codex-session`'s is the earliest
    # `last_activity`. A view without the field (the dashboard's adapter
    # namespace, whose bounds are already grounded) is left alone.
    if getattr(view, "period_civil_bucket", False) and view_start is not None:
        start = c._share_ground_civil_date(
            view_start.date(), _resolve_tz(display_tz, fallback=None))
        if end < start:
            start = end
    period_label = f"{start.date().isoformat()} → {end.date().isoformat()} ({display_tz})"
    titles = {
        "codex-daily": "Codex Token Usage — Daily",
        "codex-monthly": "Codex Token Usage — Monthly",
        "codex-weekly": "Codex Token Usage — Weekly",
        "codex-session": "Codex Token Usage — Sessions",
    }
    if command not in titles:
        raise ValueError(f"unknown Codex share command: {command}")
    if command == "codex-session":
        columns = (
            lib.ColumnSpec(key="session", label="Session"),
            lib.ColumnSpec(key="last", label="Last Activity"),
            lib.ColumnSpec(key="tokens", label="Tokens", align="right"),
            lib.ColumnSpec(key="cost", label="$ Cost", align="right"),
        )
        table_rows = tuple(
            lib.Row(cells={
                "session": lib.TextCell(f"Session {index + 1}"),
                "last": lib.TextCell(getattr(row, "last_activity").astimezone(UTC).date().isoformat()),
                "tokens": lib.TextCell(f"{int(getattr(row, 'total_tokens', 0)):,}"),
                "cost": lib.MoneyCell(float(getattr(row, "cost_usd", 0.0))),
            })
            for index, row in enumerate(rows)
        )
    else:
        first_label = {
            "codex-daily": "Date",
            "codex-monthly": "Month",
            "codex-weekly": "Week",
        }[command]
        columns = (
            lib.ColumnSpec(key="bucket", label=first_label),
            lib.ColumnSpec(key="tokens", label="Tokens", align="right"),
            lib.ColumnSpec(key="cost", label="$ Cost", align="right"),
        )
        table_rows = tuple(
            lib.Row(cells={
                "bucket": lib.TextCell(str(getattr(row, "bucket", "—"))),
                "tokens": lib.TextCell(f"{int(getattr(row, 'total_tokens', 0)):,}"),
                "cost": lib.MoneyCell(float(getattr(row, "cost_usd", 0.0))),
            })
            for row in rows
        )
    return lib.ShareSnapshot(
        cmd=command,
        title=titles[command],
        # #503 S2 D5 — the facts strip states this period, so a
        # subtitle repeating it is duplicate chrome.
        subtitle=None,
        period=lib.PeriodSpec(start=start, end=end, display_tz=display_tz, label=period_label),
        columns=columns,
        rows=table_rows,
        chart=None,
        totals=(
            lib.Totalled(label="Total", value=f"${float(getattr(view, 'total_cost_usd', 0.0)):,.2f}"),
        ),
        notes=(),
        generated_at=end,
        version=c._share_resolve_version(),
        source="codex",
        source_label="Codex",
        availability="empty" if not rows else "ok",
    )


def cmd_codex_daily(args: argparse.Namespace) -> int:
    """Show Codex usage report grouped by date (display tz, --tz, or --timezone)."""
    c = _cctally()
    c._share_validate_args(args)
    config = c.load_config(getattr(args, "config", None))
    tz_obj = c.resolve_display_tz(args, config)
    args._resolved_tz = tz_obj
    # Codex aggregators take a tz_name string. F2 fix: precedence is
    # `--tz` flag > config.display.tz > `--timezone` > host-local. Without
    # this, an explicit "--tz local" silently falls through to --timezone
    # (because resolve_display_tz returns None for canonical "local").
    tz_name = _resolve_codex_tz_name(args, config)
    force_compact = bool(getattr(args, "compact", False))
    range = c._parse_cli_date_range(
        args, tz_name=tz_name, now_utc=_command_as_of(),
    )
    if isinstance(range, int):
        return range
    range_start, range_end = range

    account_key, account_exit = c.resolve_account_filter(
        args, "codex", full_key_first=True)
    if account_exit is not None:
        return account_exit

    speed = _resolve_codex_speed(args.speed)
    entries = _codex_report_entries(
        c, range_start, range_end, speed=speed, account_key=account_key)
    _emit_codex_debug_samples_if_set(args, entries, command_label="codex-daily", speed=speed)
    # Route through ``build_codex_daily_view`` (issue #58). The View
    # wraps ``_aggregate_codex_daily`` without changing it — preserves
    # LiteLLM token semantics, intentional dedup vs upstream, and
    # ``CODEX_LEGACY_FALLBACK_MODEL`` warning end-to-end.
    view = c.build_codex_daily_view(
        entries, now_utc=_command_as_of(), tz_name=tz_name, speed=speed,
    )
    days = list(view.rows)                  # asc — matches aggregator default
    if args.order == "desc":
        days = list(reversed(days))

    if getattr(args, "format", None):
        c._share_render_and_emit(
            _build_codex_share_snapshot("codex-daily", view, days), args,
        )
        return 0

    if not days:
        # Match upstream's no-data sentinel (see _emit_codex_no_data docstring).
        c._emit_codex_no_data(
            args, "daily", extra=c.account_json_fields(account_key),
            filtered=account_key is not None)
        return 0

    if args.json:
        # Upstream daily --json uses "Dec 25, 2025" style for the date key.
        print(c._codex_bucket_to_json(
            days, list_key="daily", date_key="date",
            display_fn=c._codex_daily_bucket_display,
            extra=c.account_json_fields(account_key),
        ))
        return 0

    # Wide-mode table Date cell: two-line "Dec 25,\n2025"
    def daily_table_display(bucket: str) -> str:
        y, m, d = bucket.split("-")
        return f"{c._CODEX_MONTHS[int(m) - 1]} {int(d):02d},\n{y}"

    tz_label = view.display_tz_label
    title = f"Codex Token Usage Report - Daily (Timezone: {tz_label})"
    print(c._render_codex_bucket_table(
        days,
        first_col_name="Date",
        title=title,
        compact_split_fn=c._daily_compact_split,  # reuse existing helper (YYYY-MM-DD split)
        bucket_display_fn=daily_table_display,
        breakdown=args.breakdown,
        force_compact=force_compact,
    ))
    return 0


def cmd_codex_monthly(args: argparse.Namespace) -> int:
    """Show Codex usage report grouped by calendar month (display tz, --tz, or --timezone)."""
    c = _cctally()
    c._share_validate_args(args)
    config = c.load_config(getattr(args, "config", None))
    tz_obj = c.resolve_display_tz(args, config)
    args._resolved_tz = tz_obj
    # F2 fix: see cmd_codex_daily.
    tz_name = _resolve_codex_tz_name(args, config)
    force_compact = bool(getattr(args, "compact", False))
    range = c._parse_cli_date_range(
        args, tz_name=tz_name, now_utc=_command_as_of(),
    )
    if isinstance(range, int):
        return range
    range_start, range_end = range

    account_key, account_exit = c.resolve_account_filter(
        args, "codex", full_key_first=True)
    if account_exit is not None:
        return account_exit

    speed = _resolve_codex_speed(args.speed)
    entries = _codex_report_entries(
        c, range_start, range_end, speed=speed, account_key=account_key)
    _emit_codex_debug_samples_if_set(args, entries, command_label="codex-monthly", speed=speed)
    # Route through ``build_codex_monthly_view`` (issue #58).
    view = c.build_codex_monthly_view(
        entries, now_utc=_command_as_of(), tz_name=tz_name, speed=speed,
    )
    months = list(view.rows)
    if args.order == "desc":
        months = list(reversed(months))

    if getattr(args, "format", None):
        c._share_render_and_emit(
            _build_codex_share_snapshot("codex-monthly", view, months), args,
        )
        return 0

    if not months:
        # Match upstream's no-data sentinel (see _emit_codex_no_data docstring).
        c._emit_codex_no_data(
            args, "monthly", extra=c.account_json_fields(account_key),
            filtered=account_key is not None)
        return 0

    if args.json:
        # Upstream monthly --json uses "Dec 2025" style for the month key.
        print(c._codex_bucket_to_json(
            months, list_key="monthly", date_key="month",
            display_fn=c._codex_monthly_bucket_display,
            extra=c.account_json_fields(account_key),
        ))
        return 0

    # Wide-mode table Month cell: two-line "Dec\n2025"
    def monthly_table_display(bucket: str) -> str:
        y, m = bucket.split("-")
        return f"{c._CODEX_MONTHS[int(m) - 1]}\n{y}"

    tz_label = view.display_tz_label
    title = f"Codex Token Usage Report - Monthly (Timezone: {tz_label})"
    print(c._render_codex_bucket_table(
        months,
        first_col_name="Month",
        title=title,
        compact_split_fn=c._monthly_compact_split,  # reuse existing Claude helper (YYYY-MM split)
        bucket_display_fn=monthly_table_display,
        breakdown=args.breakdown,
        force_compact=force_compact,
    ))
    return 0


_CODEX_WEEKLY_CALENDAR_ONLY = (
    "cctally codex weekly: --calendar-weeks can't be combined with "
    "--current-window, --root-key, --limit-key or --account."
)
_CODEX_WEEKLY_WINDOW_NO_DATES = (
    "cctally codex weekly: --current-window reports the whole current quota "
    "window, so it can't be combined with --since or --until."
)
_CODEX_WEEKLY_CALENDAR_HINT = (
    "cctally codex weekly: --calendar-weeks shows calendar weeks, which need "
    "no quota history."
)
_NO_WEEK = "No week"


def _codex_weekly_bucket_display(bucket: str) -> str:
    """`MMM DD, YYYY` for a `YYYY-MM-DD` week key (the JSON `week` field)."""
    c = _cctally()
    y, m, d = bucket.split("-")
    return f"{c._CODEX_MONTHS[int(m) - 1]} {int(d):02d}, {y}"


def _codex_weekly_table_display(bucket: str) -> str:
    """Two-line `Apr 13,\n2026` table cell for a `YYYY-MM-DD` week key, with
    the time of a `YYYY-MM-DD HH:MM` key after the year."""
    if bucket == _NO_WEEK:
        return bucket
    date, _, time = bucket.partition(" ")
    day, year = _codex_weekly_bucket_display(date).rsplit(" ", 1)
    return f"{day}\n{year} {time}".rstrip()


def _codex_week_rows(section, *, zone, order: str) -> list:
    """``(bucket, percent, rate)`` of each printed row of a section, the
    bucket named as the row is: weeks in ``order``, usage outside them last."""
    import _lib_weekly_periods as weekly
    labels = weekly.week_start_labels([week.start for week in section.weeks], zone)
    rows = [(replace(week.bucket, bucket=label), week.used_percent, week.rate)
            for week, label in zip(section.weeks, labels)]
    if order == "desc":
        rows.reverse()
    if section.outside is not None:
        rows.append((replace(section.outside, bucket=_NO_WEEK), None, None))
    return rows


def _codex_tokens_and_cost(bucket) -> str:
    return (f"{bucket.input_tokens + bucket.output_tokens:,} tokens"
            f" · ${bucket.cost_usd:,.2f}")


def _codex_week_notes(section, *, when, arguments: "str | None") -> "list[str]":
    """What a section's rows do not say, one sentence each. ``arguments`` are
    the selectors that come before ``--limit-key``; an artifact has none,
    because it may not name a root, an account or a limit."""
    import _cctally_codex_weeks as weeks
    import _lib_weekly_periods as weekly
    notes = []
    if section.state == "no_history":
        notes.append("No quota history for this usage: these are calendar weeks.")
    lent = [entry for entry in section.withheld
            if entry[2] == weeks.BOUNDS_USED_BY_ACCOUNT]
    if lent:
        notes.append(
            f"Not shown: {len(lent)} quota week{'s' if len(lent) > 1 else ''} "
            f"from {when(lent[0][0])} that no account was recorded for. "
            "All usage in them names one account, which shows them.")
    for start, reset, reason, _percent in section.withheld:
        if reason == weeks.BOUNDS_USED_BY_ACCOUNT:
            continue
        why = ("starts inside the current week"
               if reason == weekly.WITHHELD_INSIDE_CURRENT
               else "can't be told apart from another one")
        notes.append(f"Not shown: a quota week {when(start)} → {when(reset)} that {why}.")
    reasons = {week.rate_withheld for week in section.weeks}
    if weeks.OVERLAPPING_WINDOWS in reasons:
        notes.append("$/1% is blank where two quota weeks ran at the same time.")
    if weeks.UNATTRIBUTED_WINDOW in reasons:
        notes.append("Used % is blank where the recorded quota week names no account.")
    for reading in section.other_limits:
        if arguments is None:
            notes.append("Codex also reported weeks of another weekly limit that "
                         "are not shown here.")
            break
        name = reading.identity.limit_name or reading.identity.limit_id
        notes.append(
            f"Codex also reported the weekly limit {name}. Show all its weeks with "
            f"{arguments} --limit-key {shlex.quote(reading.identity.logical_limit_key)}")
    whole = section.current_window
    if whole is not None:
        notes.append(
            f"Whole window: {when(whole['start'])} → {when(whole['resets_at'])}"
            f" · {_codex_floored_percent(whole['used_percent'])}% used"
            f" · {_codex_tokens_and_cost(whole['bucket'])}")
    return notes


def _codex_weeks_payload(report, *, order: str) -> dict:
    """Version 2 of the `codex weekly` JSON (#1267 §8)."""
    c = _cctally()
    instant = c._load_sibling("_cctally_quota").codex_exact_iso_z
    figures = c.codex_bucket_figures
    rows, sections = [], []
    for section in report.sections:
        rows += [{
            "week": _codex_weekly_bucket_display(week.bucket.bucket),
            **figures(week.bucket),
            "models": c._codex_models_dict(week.bucket.model_breakdowns),
            "section": section.key,
            "weekStartAt": instant(week.start),
            "weekEndAt": instant(week.end),
            "resetsAt": instant(week.resets_at) if week.resets_at else None,
            "weekSource": week.source,
            "usedPct": week.used_percent,
            "dollarsPerPercent": week.rate,
            "dollarsPerPercentWithheldReason": week.rate_withheld,
            "figuresWithheldReason": None,
        } for week in (section.weeks if order == "asc"
                       else reversed(section.weeks))]
        whole = section.current_window
        sections.append({
            "key": section.key,
            "label": section.label,
            "state": section.state,
            "pool": section.pool,
            "sourceRootKey": section.source_root_key or None,
            "logicalLimitKey": section.logical_limit_key,
            **({"accountKey": section.account_key} if report.decorated else {}),
            "totals": figures(section.totals),
            "outside": figures(section.outside) if section.outside else None,
            "withheld": [
                {"startAt": instant(start), "resetsAt": instant(reset),
                 "reason": reason, "usedPercent": percent}
                for start, reset, reason, percent in section.withheld],
            "otherLimits": [
                {"limitId": reading.identity.limit_id,
                 "limitName": reading.identity.limit_name,
                 "logicalLimitKey": reading.identity.logical_limit_key,
                 "resetsAt": instant(reading.resets_at),
                 "usedPercent": reading.used_percent}
                for reading in section.other_limits],
            "currentWindow": {
                "startAt": instant(whole["start"]),
                "resetsAt": instant(whole["resets_at"]),
                "usedPercent": whole["used_percent"],
                **figures(whole["bucket"]),
            } if whole else None,
        })
    return {"weekly": rows, "totals": figures(report.totals),
            "weekBasis": "reset", "sections": sections}


def _print_codex_weeks(args, report, *, zone, tz_label: str) -> None:
    c = _cctally()

    def when(value) -> str:
        return format_display_dt(value, zone, fmt="%b %d %H:%M", suffix=False)

    title = f"Codex Token Usage Report - Weekly (Timezone: {tz_label})"
    several = len(report.sections) > 1
    for index, section in enumerate(report.sections):
        rows = _codex_week_rows(section, zone=zone, order=args.order)
        if index:
            print()
        print(c._render_codex_bucket_table(
            [bucket for bucket, _percent, _rate in rows],
            first_col_name="Week",
            title=None if index else title,
            compact_split_fn=c._daily_compact_split,
            bucket_display_fn=_codex_weekly_table_display,
            breakdown=args.breakdown,
            force_compact=bool(getattr(args, "compact", False)),
            banner_note=section.label if several else None,
            quota_columns=[(percent, rate) for _bucket, percent, rate in rows],
        ))
        selectors = [f"--account {shlex.quote(section.account_key)}"
                     ] if report.decorated else []
        arguments = " ".join(
            [f"--root-key {shlex.quote(section.source_root_key)}", *selectors])
        for note in _codex_week_notes(section, when=when, arguments=arguments):
            print(f" {note}")
    if several:
        print(f"\n All sections: {_codex_tokens_and_cost(report.totals)}")


def _codex_share_week_labels(sections) -> "list[str]":
    """What tells sections apart in an artifact: accounts and roots by their
    position, never by name or key (#1267 S1)."""
    import _lib_accounts
    roots = list(dict.fromkeys(
        s.source_root_key for s in sections if s.source_root_key))
    accounts = list(dict.fromkeys(
        s.account_key for s in sections
        if s.account_key != _lib_accounts.UNATTRIBUTED))
    labels = []
    for section in sections:
        parts = []
        if section.source_root_key not in roots:
            parts.append("No recorded root")
        elif len(roots) > 1:
            parts.append(f"Root {roots.index(section.source_root_key) + 1}")
        if section.account_key not in accounts:
            parts += ["No recorded account"] if accounts else []
        elif len(accounts) > 1:
            parts.append(f"Account {accounts.index(section.account_key) + 1}")
        if section.pool:
            parts.append(section.pool)
        labels.append(" · ".join(parts) or "Weekly limit")
    return labels


def _build_codex_weeks_share_snapshot(
    section, *, label: "str | None", zone_name: str, cut, as_of, order: str,
    closing: "str | None" = None,
):
    """One section as an artifact, over the real instants it counts (S2).
    ``section`` is ``None`` for a report without anything to show."""
    import _lib_weekly_periods as weekly
    c = _cctally()
    lib = c._share_load_lib()
    zone = ZoneInfo(zone_name)

    def when(value) -> str:
        return format_display_dt(value, zone, fmt="%b %d, %Y %H:%M", suffix=False)

    start, rows, notes, cost = cut, [], [], 0.0
    if section is not None:
        rows = _codex_week_rows(section, zone=zone, order=order)
        notes = _codex_week_notes(section, when=when, arguments=None)
        cost = section.totals.cost_usd
        # Without usage, the weeks that the notes name are what it is about.
        start = min([week.start for week in section.weeks]
                    + [value for value in (section.outside_from,) if value]
                    or [entry[0] for entry in section.withheld]
                    + [reading.resets_at - weekly.WEEK
                       for reading in section.other_limits],
                    default=section.counted_from)
    title = "Codex Token Usage — Weekly"
    return lib.ShareSnapshot(
        cmd="codex-weekly",
        title=f"{title} — {label}" if label else title,
        subtitle=None,
        period=lib.PeriodSpec(
            start=start, end=cut, display_tz=zone_name,
            label=f"{start.astimezone(zone).date().isoformat()} → "
                  f"{cut.astimezone(zone).date().isoformat()} ({zone_name})"),
        columns=(
            lib.ColumnSpec(key="bucket", label="Week"),
            lib.ColumnSpec(key="tokens", label="Tokens", align="right"),
            lib.ColumnSpec(key="cost", label="$ Cost", align="right"),
            lib.ColumnSpec(key="used", label="Used %", align="right"),
            lib.ColumnSpec(key="rate", label="$/1%", align="right"),
        ),
        rows=tuple(
            lib.Row(cells={
                "bucket": lib.TextCell(bucket.bucket),
                "tokens": lib.TextCell(f"{bucket.total_tokens:,}"),
                "cost": lib.MoneyCell(bucket.cost_usd),
                "used": lib.TextCell("—" if percent is None else f"{percent:.1f}%"),
                "rate": lib.TextCell("—" if rate is None else f"{rate:.3f}"),
            })
            for bucket, percent, rate in rows),
        chart=None,
        totals=(lib.Totalled(label="Total", value=f"${cost:,.2f}"),),
        notes=(*notes, *([closing] if closing else [])),
        generated_at=as_of,
        version=c._share_resolve_version(),
        source="codex",
        source_label="Codex",
        availability="ok" if rows else "empty",
    )


def _share_codex_weeks(args, report, *, tz_name: "str | None", as_of) -> None:
    c = _cctally()
    common = {"zone_name": tz_name or resolve_display_tz_name(None),
              "cut": report.cut, "as_of": as_of, "order": args.order}
    if len(report.sections) < 2:
        c._share_render_and_emit(_build_codex_weeks_share_snapshot(
            next(iter(report.sections), None), label=None, **common), args)
        return
    total = f"All sections: {_codex_tokens_and_cost(report.totals)}"
    c._share_compose_and_emit(
        [_build_codex_weeks_share_snapshot(
            section, label=label,
            closing=total if section is report.sections[-1] else None, **common)
         for section, label in zip(
             report.sections, _codex_share_week_labels(report.sections))],
        args, title="Codex Token Usage — Weekly", cmd="codex-weekly",
        generated_at=as_of)


def _cmd_codex_weekly_by_quota(
    args: argparse.Namespace, *, config, tz_name: "str | None", as_of,
    date_range,
) -> int:
    """`codex weekly` by quota week (#1267)."""
    c = _cctally()
    quota = c._load_sibling("_cctally_quota")
    speed = _resolve_codex_speed(args.speed)
    try:
        report = c._load_sibling("_cctally_codex_weeks").load_codex_weeks_report(
            args, as_of=as_of, range_start=date_range[0], range_end=date_range[1],
            speed=speed, tz_name=tz_name,
            week_start_idx=WEEKDAY_MAP[get_week_start_name(config)])
    except quota.QuotaCLIError as exc:
        eprint(f"cctally codex weekly: {exc}")
        return 2
    except quota.CodexCurrentWindowReadError as exc:
        eprint(f"cctally codex weekly: Codex data could not be read: {exc.reason}")
        eprint(_CODEX_WEEKLY_CALENDAR_HINT)
        return 3
    except (c.AccountAttributionUnavailable, c.StatsRebuildDeferred) as exc:
        eprint(f"cctally: {exc}")
        eprint(_CODEX_WEEKLY_CALENDAR_HINT)
        return 3
    if isinstance(report, int):
        return report  # `--account` resolution failed (already printed)
    _emit_codex_debug_samples_if_set(
        args, list(report.entries), command_label="codex-weekly", speed=speed)
    if getattr(args, "format", None):
        _share_codex_weeks(args, report, tz_name=tz_name, as_of=as_of)
    elif not report.sections:
        c._emit_codex_no_data(args, "weekly", version=2, extra={
            "weekBasis": "reset", "sections": []})
    elif args.json:
        print(json.dumps(c.stamp_schema_version(
            _codex_weeks_payload(report, order=args.order), version=2), indent=2))
    else:
        _print_codex_weeks(
            args, report, zone=ZoneInfo(tz_name) if tz_name else None,
            tz_label=tz_name or c._local_tz_name())
    return 0


def _cmd_codex_weekly_current_window(
    args: argparse.Namespace, *, tz_name: "str | None", as_of,
) -> int:
    """`codex weekly --current-window` (spec 2026-12-04 §5.2 step 6–§5.9)."""
    c = _cctally()
    if tz_name:
        try:
            zone = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            eprint(f"Error: --timezone must be a valid IANA zone, got {tz_name!r}")
            return 1
    else:
        zone = None
    quota = c._load_sibling("_cctally_quota")
    speed = _resolve_codex_speed(args.speed)
    try:
        report = quota.load_codex_current_window_report(
            args, as_of=as_of, speed=speed)
    except (quota.CodexNoCurrentWindow, quota.CodexAmbiguousCurrentWindow) as exc:
        eprint(str(exc))
        return 2
    except quota.QuotaCLIError as exc:
        eprint(f"cctally codex weekly: {exc}")
        return 2
    except quota.CodexCurrentWindowReadError as exc:
        eprint(f"cctally codex weekly: Codex data could not be read: {exc.reason}")
        return 3
    if isinstance(report, int):
        return report  # `--account` resolution failed (already printed)
    entries = list(report.entries)
    _emit_codex_debug_samples_if_set(
        args, entries, command_label="codex-weekly", speed=speed)
    window = report.window
    view = c.build_codex_current_window_view(
        entries, window=window, as_of=as_of, zone_name=tz_name, speed=speed)
    rows = list(view.rows)

    if getattr(args, "format", None):
        c._share_render_and_emit(
            _build_codex_share_snapshot("codex-weekly", view, rows), args,
        )
        return 0

    if args.json:
        identity = quota._identity_wire(window.baseline.identity)
        if quota._codex_accounts_decorated():
            identity["accountKey"] = window.identity.account_key
        window_payload = {
            "startAt": quota.codex_exact_iso_z(window.block.nominal_start_at),
            "resetsAt": quota.codex_exact_iso_z(window.block.resets_at),
            "asOf": quota.codex_exact_iso_z(as_of),
            "usedPercent": window.baseline.used_percent,
            "capturedAt": quota.codex_exact_iso_z(window.baseline.captured_at),
            "freshness": window.freshness,
            "identity": identity,
        }
        print(c._codex_bucket_to_json(
            rows, list_key="weekly", date_key="week",
            display_fn=_codex_weekly_bucket_display,
            extra={"window": window_payload},
        ))
        return 0

    def when(value) -> str:
        return format_display_dt(value, zone, fmt="%b %d %H:%M", suffix=False)

    facts = view.current_window
    note = (
        f"Window: {when(facts.start_at)} → {when(facts.resets_at)}"
        f" · {_codex_floored_percent(facts.used_percent)}% used"
    )
    if facts.stale:
        note += f" (as of {when(facts.captured_at)})"
    title = (
        "Codex Token Usage Report - Current Reset Window "
        f"(Timezone: {view.display_tz_label})"
    )
    print(c._render_codex_bucket_table(
        rows,
        first_col_name="Window",
        title=title,
        compact_split_fn=c._daily_compact_split,
        bucket_display_fn=_codex_weekly_table_display,
        breakdown=args.breakdown,
        force_compact=bool(getattr(args, "compact", False)),
        banner_note=note,
    ))
    return 0


def cmd_codex_weekly(args: argparse.Namespace) -> int:
    """Show Codex usage by 7-day quota week (#1267), by calendar week
    (``--calendar-weeks``) or in the current window (``--current-window``)."""
    c = _cctally()
    now_utc = _command_as_of()
    c._share_validate_args(args)
    # Every refusal runs before any config load, sync or read. Namespaces
    # built elsewhere may lack these.
    current_window = bool(getattr(args, "current_window", False))
    calendar_weeks = bool(getattr(args, "calendar_weeks", False))
    if calendar_weeks and (current_window or any(
            getattr(args, name, None) is not None
            for name in ("root_key", "limit_key", "account"))):
        eprint(_CODEX_WEEKLY_CALENDAR_ONLY)
        return 2
    if current_window and (getattr(args, "since", None) is not None
                           or getattr(args, "until", None) is not None):
        eprint(_CODEX_WEEKLY_WINDOW_NO_DATES)
        return 2
    config = c.load_config(getattr(args, "config", None))
    tz_obj = c.resolve_display_tz(args, config)
    args._resolved_tz = tz_obj
    # F2 fix: see cmd_codex_daily.
    tz_name = _resolve_codex_tz_name(args, config)
    if current_window:
        return _cmd_codex_weekly_current_window(
            args, tz_name=tz_name, as_of=now_utc)
    force_compact = bool(getattr(args, "compact", False))
    range = c._parse_cli_date_range(args, tz_name=tz_name, now_utc=now_utc)
    if isinstance(range, int):
        return range
    if not calendar_weeks:
        return _cmd_codex_weekly_by_quota(
            args, config=config, tz_name=tz_name, as_of=now_utc, date_range=range)
    range_start, range_end = range

    # Resolve week-start from config (Monday default; reuse already-loaded config).
    week_start_name = get_week_start_name(config)
    week_start_idx = WEEKDAY_MAP[week_start_name]
    basis = c.calendar_basis_fields(week_start_name)

    speed = _resolve_codex_speed(args.speed)
    entries = _codex_report_entries(c, range_start, range_end, speed=speed)
    _emit_codex_debug_samples_if_set(args, entries, command_label="codex-weekly", speed=speed)
    # Route through ``build_codex_weekly_view`` (issue #58).
    view = c.build_codex_weekly_view(
        entries, now_utc=now_utc, tz_name=tz_name,
        week_start_idx=week_start_idx, speed=speed,
    )
    weeks = list(view.rows)
    if args.order == "desc":
        weeks = list(reversed(weeks))

    if getattr(args, "format", None):
        c._share_render_and_emit(
            _build_codex_share_snapshot("codex-weekly", view, weeks), args,
        )
        return 0

    if not weeks:
        # Match upstream's no-data sentinel (same string daily/monthly use).
        c._emit_codex_no_data(args, "weekly", extra=basis)
        return 0

    if args.json:
        # No upstream codex weekly JSON exists — use MMM DD, YYYY style matching codex-daily.
        print(c._codex_bucket_to_json(
            weeks, list_key="weekly", date_key="week",
            display_fn=_codex_weekly_bucket_display, extra=basis,
        ))
        return 0

    tz_label = view.display_tz_label
    title = f"Codex Token Usage Report - Weekly (Timezone: {tz_label})"
    print(c._render_codex_bucket_table(
        weeks,
        first_col_name="Week",
        title=title,
        compact_split_fn=c._daily_compact_split,  # two-line split of "YYYY-MM-DD" — same shape as daily
        bucket_display_fn=_codex_weekly_table_display,
        breakdown=args.breakdown,
        force_compact=force_compact,
    ))
    return 0


def cmd_codex_session(args: argparse.Namespace) -> int:
    """Show Codex usage report grouped by session (sorted by last activity)."""
    c = _cctally()
    c._share_validate_args(args)
    config = c.load_config(getattr(args, "config", None))
    tz_obj = c.resolve_display_tz(args, config)
    args._resolved_tz = tz_obj
    # F2 fix: see cmd_codex_daily.
    tz_name = _resolve_codex_tz_name(args, config)
    force_compact = bool(getattr(args, "compact", False))
    range = c._parse_cli_date_range(
        args, tz_name=tz_name, now_utc=_command_as_of(),
    )
    if isinstance(range, int):
        return range
    range_start, range_end = range

    account_key, account_exit = c.resolve_account_filter(
        args, "codex", full_key_first=True)
    if account_exit is not None:
        return account_exit

    speed = _resolve_codex_speed(args.speed)
    entries = _codex_report_entries(
        c, range_start, range_end, speed=speed, account_key=account_key)
    wanted = getattr(args, "id", None)
    if wanted is not None:  # an explicit '' still filters
        entries = _codex_entries_of_session(c, entries, wanted)
    _emit_codex_debug_samples_if_set(args, entries, command_label="codex-session", speed=speed)
    # Route through ``build_codex_session_view`` (issue #58). View rows
    # come descending by last_activity (aggregator default + upstream
    # parity); --order asc reverses.
    view = c.build_codex_session_view(
        entries, now_utc=_command_as_of(), tz_name=tz_name, speed=speed,
    )
    sessions = list(view.rows)
    if args.order == "asc":
        sessions = list(reversed(sessions))

    if getattr(args, "format", None):
        top_n, count = getattr(args, "top_n", None), len(sessions)
        if top_n is not None:
            view, sessions = _top_codex_sessions(c, view, sessions, top_n)
        snap = _build_codex_share_snapshot("codex-session", view, sessions)
        if len(sessions) < count:
            snap = replace(snap, title=(
                f"Codex Token Usage — Top {top_n} Session{'s' if top_n > 1 else ''}"))
        c._share_render_and_emit(snap, args)
        return 0

    if not sessions:
        # Match upstream's no-data sentinel (plural "sessions" matches upstream
        # — confirmed in @ccusage/codex@18.0.8 dist/index.js around line 7962).
        c._emit_codex_no_data(
            args, "sessions", extra=c.account_json_fields(account_key),
            filtered=account_key is not None or wanted is not None)
        return 0

    if args.json:
        print(c._codex_sessions_to_json(
            sessions, extra=c.account_json_fields(account_key)))
        return 0

    tz_label = view.display_tz_label
    # Upstream uses "Sessions" (plural) in the session banner title.
    title = f"Codex Token Usage Report - Sessions (Timezone: {tz_label})"
    print(c._render_codex_session_table(
        sessions, title=title,
        force_compact=force_compact, tz_name=tz_name,
        breakdown=bool(getattr(args, "breakdown", False)),
    ))
    return 0
