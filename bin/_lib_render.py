"""Render kernel for cctally reporting subcommands.

Pure-fn layer (no I/O at import time): holds every ANSI-table renderer
and JSON shaper used by the ``daily`` / ``monthly`` / ``weekly`` /
``session`` / ``blocks`` / ``project`` / ``codex-{daily,monthly,session}`` /
``five-hour-blocks`` subcommands. Two contiguous source regions
collapse into one sibling here:

  * Region A (was bin/cctally L2175-L4661, ~2,486 LOC): block /
    bucket / weekly / codex-bucket / codex-session / claude-session /
    project renderers and their JSON-shape siblings, plus the
    ``_CODEX_MONTHS`` table and the project-row label disambiguator.
  * Region B (was bin/cctally L14350-L14507, ~158 LOC): the
    5h-blocks-table render pair (``_five_hour_blocks_to_json`` +
    ``_render_five_hour_blocks_table``).

Sibling dependencies (loaded at module-load time via ``_load_lib``):

  * ``_lib_blocks`` — ``Block`` (typing for ``_render_blocks_table``)
    and ``BLOCK_DURATION`` (block-duration fallback).
  * ``_lib_aggregators`` — the four bucket / session dataclasses
    consumed by the bucket / weekly / codex / claude-session renderers
    (``BucketUsage``, ``CodexBucketUsage``, ``CodexSessionUsage``,
    ``ClaudeSessionUsage``).
  * ``_lib_subscription_weeks`` — ``SubWeek`` (typing + runtime field
    access in ``_weekly_to_json`` / ``_render_weekly_table``).
  * ``_lib_pricing`` — ``_short_model_name`` (model-name shortener
    used across every breakdown-aware table).
  * ``_lib_display_tz`` — ``_resolve_tz`` (IANA tz resolution for the
    Codex session-table date columns).
  * ``_lib_share`` — ``disambiguate_basenames`` (the single project-label
    collision algorithm shared with artifact preparation).

``bin/cctally`` back-references via module-level callable shims
(spec §5.5; same precedent as ``bin/_cctally_record.py``'s 34 shims):

  * ``_supports_color_stdout`` / ``_supports_unicode_stdout`` /
    ``_style_ansi`` — ANSI capability + style primitives.
  * ``_fmt_num`` / ``_truncate_num`` — numeric formatting helpers
    used by every render path.
  * ``_boxed_table`` — generic boxed-table renderer reused by
    ``_render_five_hour_blocks_table``.
  * ``_format_block_start`` — 5h-block Block-Start cell formatter
    (consumed only by the 5h-blocks renderer).

Each shim resolves ``sys.modules['cctally'].X`` at CALL TIME (not
bind time), so monkeypatches on cctally's namespace propagate into the
moved code unchanged.

``bin/cctally`` eager-re-exports every public symbol below so the ~25
internal call sites + SourceFileLoader-based tests resolve unchanged.

Spec: docs/superpowers/specs/2026-05-13-bin-cctally-split-design.md
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import pathlib
import re
import sys
from typing import Any, Callable


def _cctally():
    """Resolve the current ``cctally`` module at call-time (spec §5.5)."""
    return sys.modules["cctally"]


def _load_lib(name: str):
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    import importlib.util as _ilu
    p = pathlib.Path(__file__).resolve().parent / f"{name}.py"
    spec = _ilu.spec_from_file_location(name, p)
    mod = _ilu.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_lib_blocks = _load_lib("_lib_blocks")
Block = _lib_blocks.Block
BLOCK_DURATION = _lib_blocks.BLOCK_DURATION

_lib_aggregators = _load_lib("_lib_aggregators")
BucketUsage = _lib_aggregators.BucketUsage
CodexBucketUsage = _lib_aggregators.CodexBucketUsage
CodexSessionUsage = _lib_aggregators.CodexSessionUsage
ClaudeSessionUsage = _lib_aggregators.ClaudeSessionUsage

_lib_subscription_weeks = _load_lib("_lib_subscription_weeks")
SubWeek = _lib_subscription_weeks.SubWeek

_lib_pricing = _load_lib("_lib_pricing")
_short_model_name = _lib_pricing._short_model_name

_lib_display_tz = _load_lib("_lib_display_tz")
_lib_share = _load_lib("_lib_share")
_resolve_tz = _lib_display_tz._resolve_tz

# JSON wire-format kernel — the additive camelCase schemaVersion stamp
# (#279 S6 W1; convention docs/cli-contract.md).
_lib_json_envelope = _load_lib("_lib_json_envelope")
stamp_schema_version = _lib_json_envelope.stamp_schema_version

# fmt/color/table primitives honest-imported from _lib_fmt (#126 C11)
_lib_fmt = _load_lib("_lib_fmt")
_supports_color_stdout = _lib_fmt._supports_color_stdout
_supports_unicode_stdout = _lib_fmt._supports_unicode_stdout
_style_ansi = _lib_fmt._style_ansi
_fmt_num = _lib_fmt._fmt_num
_truncate_num = _lib_fmt._truncate_num
_boxed_table = _lib_fmt._boxed_table
stable_sum = _lib_fmt.stable_sum
widen_model_column = _lib_fmt.widen_model_column


# Module-level back-ref shims. Each shim resolves
# ``sys.modules['cctally'].X`` at CALL TIME (not bind time), so
# monkeypatches on cctally's namespace propagate into the moved code
# unchanged. Mirrors the precedent established in
# ``bin/_cctally_record.py`` / ``bin/_cctally_cache.py``.
def _format_block_start(*args, **kwargs):
    return sys.modules["cctally"]._format_block_start(*args, **kwargs)


def _ellipsize(content: str, width: int, unicode_ok: bool) -> str:
    """Truncate ``content`` to ``width`` cells, marking the cut with an
    ellipsis. Returns ``content`` unchanged when it already fits.

    Used for BOTH header and (text) data cells so a column scaled below
    its header-label width stays aligned with the border row (issue #102
    (a)) — the header render previously padded without truncating, so a
    label wider than its scaled column overflowed the box."""
    if len(content) <= width:
        return content
    ell = "…" if unicode_ok else "..."
    return content[: max(0, width - len(ell))] + ell


def _scale_down_col_widths(
    nat_widths: list[int],
    aligns: list[str],
    data_widths: list[int],
    available: int,
    *,
    grow_idx: int,
    min_text: int = 4,
) -> list[int]:
    """Allocate the per-column widths for the ``--compact`` / auto-overflow
    scale-down branch of the project + Claude-session renderers.

    Policy (issue #102 — recommendation (a) + (b)):

      * **Numeric (right-aligned) columns are protected.** Their hard floor
        is the widest DATA value (``data_widths[i]``), so the full number
        always shows; the row render must never ellipsis-truncate a
        right-aligned cell. A silently-wrong figure (``12,345,…``) is worse
        than honest overflow.
      * **Text (left-aligned) columns absorb the squeeze** and may truncate
        — including their header label, which the header render ellipsizes
        the same way (so a column may drop below header width while staying
        box-aligned).
      * When the natural widths fit, they are used verbatim and the slack
        goes to ``grow_idx``. When shrinking is required, widths scale
        proportionally, clamped to ``[floor, natural]``; any residual after
        reclaiming all text slack is accepted as honest overflow rather than
        corrupting a number.

    ``data_widths[i]`` is the widest cell EXCLUDING the header, so a numeric
    column is sized to its number — its (possibly wider, truncatable) header
    label does not inflate the protected floor.
    """
    num_cols = len(nat_widths)
    floors = [
        min(max(data_widths[i], 1), nat_widths[i]) if aligns[i] == "right"
        else min(min_text, nat_widths[i])
        for i in range(num_cols)
    ]
    total_nat = sum(nat_widths)
    if total_nat <= available:
        widths = list(nat_widths)
        slack = available - total_nat
        if slack > 0 and 0 <= grow_idx < num_cols:
            widths[grow_idx] += slack
        return widths

    scale = available / total_nat if total_nat > 0 else 1.0
    widths = [
        min(nat_widths[i], max(int(nat_widths[i] * scale), floors[i]))
        for i in range(num_cols)
    ]
    overflow = sum(widths) - available
    if overflow > 0:
        # Reclaim from text columns (most slack above floor first); numeric
        # columns are immovable. Residual overflow is honest (issue #102 (b)).
        text_idx = sorted(
            (i for i in range(num_cols) if aligns[i] != "right"),
            key=lambda i: widths[i] - floors[i],
            reverse=True,
        )
        for i in text_idx:
            if overflow <= 0:
                break
            take = min(widths[i] - floors[i], overflow)
            widths[i] -= take
            overflow -= take
    else:
        slack = available - sum(widths)
        if slack > 0 and 0 <= grow_idx < num_cols:
            widths[grow_idx] += slack
    return widths


# Optional dependency: zoneinfo.ZoneInfo is referenced only as a string
# annotation in moved code; no runtime import needed.


def _render_title_banner(title: str, *, unicode_ok: bool, color: bool) -> str:
    """ccusage-style rounded title banner (the box around a report title).

    Returns the multi-line banner WITHOUT a trailing blank line; callers add
    spacing. Shared by `_render_blocks_table` and `_render_active_block_box`.
    """
    def _bold(s: str) -> str:
        return _style_ansi(s, "1", color)
    title_padded = f"  {title}  "
    tw = len(title_padded)
    dash = "─" if unicode_ok else "-"
    vb = "│" if unicode_ok else "|"
    if unicode_ok:
        top = f" ╭{dash * tw}╮"
        bot = f" ╰{dash * tw}╯"
    else:
        top = f" +{'-' * tw}+"
        bot = f" +{'-' * tw}+"
    return "\n".join([
        top,
        f" {vb}" + " " * tw + vb,
        f" {vb}" + _bold(title_padded) + vb,
        f" {vb}" + " " * tw + vb,
        bot,
    ])


def _fmt_block_time_local(ts: dt.datetime, tz: "ZoneInfo | None") -> str:
    """Block-start timestamp in display tz, ccusage `toLocaleString`-style.

    ``ts`` is always a 5h-block boundary (start_time / end_time — every
    caller passes one), so it is rounded to the nearest 10-minute boundary
    to normalize Anthropic's reset-capture jitter (e.g. 4:39:59 → 4:40:00)
    before rendering.
    """
    ts = _cctally()._round_to_ten_minutes(ts)
    local = ts.astimezone(tz)
    hour_12 = local.hour % 12 or 12
    ampm = "a.m." if local.hour < 12 else "p.m."
    return (
        f"{local.year}-{local.month:02d}-{local.day:02d}, "
        f"{hour_12}:{local.minute:02d}:{local.second:02d} {ampm}"
    )


def _fmt_block_duration_hm(total_seconds: float) -> str:
    total_minutes = int(total_seconds / 60)
    return f"{total_minutes // 60}h {total_minutes % 60:02d}m"


def _render_active_block_box(
    block: "Block",
    *,
    now: dt.datetime,
    tz: "ZoneInfo | None",
    token_limit_explicit: int | None,
    color: bool,
    unicode_ok: bool,
) -> str:
    """ccusage `-a` 'Current Session Block Status' box (#86 Session F).

    Token Limit Status sub-block appears only when `-t` was explicitly passed
    (`token_limit_explicit` not None and > 0). Heuristic-anchored active blocks
    get a `~`-prefixed start + approximate-start legend (Codex F2).
    """
    def _b(s: str) -> str:
        return _style_ansi(s, "1", color)

    lines: list[str] = [
        _render_title_banner("Current Session Block Status",
                             unicode_ok=unicode_ok, color=color),
    ]
    started = _fmt_block_time_local(block.start_time, tz)
    approx = block.anchor == "heuristic"
    if approx:
        started = f"~{started}"
    elapsed = max((now - block.start_time).total_seconds(), 0)
    remaining = max((block.end_time - now).total_seconds(), 0)
    lines.append(f"Block Started: {started} "
                 f"({_fmt_block_duration_hm(elapsed)} ago)")
    lines.append(f"Time Remaining: {_fmt_block_duration_hm(remaining)}")
    if approx:
        # Keep this wording in sync with the table footer legend below.
        lines.append("~ = approximate start "
                     "(no recorded Anthropic reset for this window)")

    lines += ["", _b("Current Usage:"),
              f"  Input Tokens:     {_fmt_num(block.input_tokens)}",
              f"  Output Tokens:    {_fmt_num(block.output_tokens)}",
              f"  Total Cost:       ${block.cost_usd:.2f}"]

    if block.burn_rate:
        lines += ["", _b("Burn Rate:"),
                  f"  Tokens/minute:    "
                  f"{_fmt_num(int(block.burn_rate['tokensPerMinute']))}",
                  f"  Cost/hour:        ${block.burn_rate['costPerHour']:.2f}"]

    if block.projection:
        proj = block.projection
        lines += ["", _b("Projected Usage (if current rate continues):"),
                  f"  Total Tokens:     {_fmt_num(proj['totalTokens'])}",
                  f"  Total Cost:       ${proj['totalCost']:.2f}"]
        if token_limit_explicit is not None and token_limit_explicit > 0:
            limit = token_limit_explicit
            current = block.total_tokens
            remaining_tokens = max(limit - current, 0)
            pct_used = (proj["totalTokens"] / limit) * 100.0
            cur_pct = (current / limit) * 100.0
            # Keep the EXCEEDS/WARNING/OK thresholds (>100 / >80) in sync with
            # the JSON status ladder in _lib_blocks._blocks_to_json.
            if pct_used > 100:
                status = _style_ansi("EXCEEDS LIMIT", "31", color)
            elif pct_used > 80:
                status = _style_ansi("WARNING", "33", color)
            else:
                status = _style_ansi("OK", "32", color)
            lines += ["", _b("Token Limit Status:"),
                      f"  Limit:            {_fmt_num(limit)} tokens",
                      f"  Current Usage:    {_fmt_num(current)} ({cur_pct:.1f}%)",
                      f"  Remaining:        {_fmt_num(remaining_tokens)} tokens",
                      f"  Projected Usage:  {pct_used:.1f}% {status}"]
    return "\n".join(lines)


def _render_blocks_table(
    blocks: list[Block],
    breakdown: bool = False,
    *,
    now: dt.datetime | None = None,
    tz: "ZoneInfo | None" = None,
    compact: bool = False,
    token_limit: int | None = None,
) -> str:
    """Render blocks as a ccusage-style ANSI table with box-drawing borders.

    Uses a two-pass approach matching upstream ccusage's ResponsiveTable:
      Pass 1 - Build all cell content as plain strings (no ANSI, no padding).
      Pass 2 - Compute column widths from content, then render with borders,
               padding, and ANSI colors.

    ``now`` pins the current instant for ACTIVE-row elapsed/remaining
    calculations (typically via ``_command_as_of()``). Defaults to wall-
    clock UTC so production behavior is unchanged; fixture-based tests
    pass a pinned value so goldens stay byte-stable.

    ``tz`` is the resolved display zone (``None`` means host local).
    Block-start cells are rendered in this zone.

    ``compact`` forces the scale-down code path regardless of the actual
    terminal width (Session A ``--compact`` flag; spec §7.6.1). Mirrors
    the same kwarg on ``_render_bucket_table``. Auto-detected
    width-overflow continues to trigger the same path as before.
    """
    if not blocks:
        return "No session blocks found in the specified date range."
    color = _supports_color_stdout()
    unicode_ok = _supports_unicode_stdout()
    if now is None:
        now = dt.datetime.now(dt.timezone.utc)

    # ── ANSI helpers ────────────────────────────────────────────────────

    def _dim(s: str) -> str:
        return _style_ansi(s, "90", color)

    def _cyan(s: str) -> str:
        return _style_ansi(s, "36", color)

    def _green(s: str) -> str:
        return _style_ansi(s, "32", color)

    def _blue(s: str) -> str:
        return _style_ansi(s, "34", color)

    def _yellow(s: str) -> str:
        return _style_ansi(s, "33", color)

    # ── time formatting ─────────────────────────────────────────────────

    def _fmt_time_local(ts: dt.datetime) -> str:
        return _fmt_block_time_local(ts, tz)

    def _fmt_duration_hm(total_seconds: float) -> str:
        return _fmt_block_duration_hm(total_seconds)

    def _fmt_gap_duration(total_seconds: float) -> str:
        total_minutes = int(total_seconds / 60)
        if total_minutes < 60:
            return f"{max(total_minutes, 1)}m gap"
        h, m = divmod(total_minutes, 60)
        return f"{h}h {m:02d}m gap" if m else f"{h}h gap"

    # ── determine if % column is needed ─────────────────────────────────
    max_completed_tokens = _lib_blocks._max_completed_block_tokens(blocks)
    active_block: Block | None = None
    for b in blocks:
        if b.is_active and not b.is_gap:
            active_block = b
    # ``token_limit`` param (#86 Session F): when caller passes an explicit
    # limit, honor it directly (forces the %/REMAINING/PROJECTED surface even
    # with no completed history, suppressed only when <= 0). When None, fall
    # back to the internal auto-max recompute so the renderer stays
    # standalone-callable and the default ``cmd_blocks`` path (which passes the
    # resolved auto-max) is byte-identical.
    if token_limit is not None:
        show_pct = token_limit > 0
        eff_limit = token_limit if token_limit > 0 else 0
    else:
        show_pct = max_completed_tokens > 0
        eff_limit = max_completed_tokens if show_pct else 0

    # ── column layout ───────────────────────────────────────────────────
    headers = ["Block Start", "Duration/\u2026", "Models", "Tokens"]
    aligns = ["left", "left", "left", "right"]
    if show_pct:
        headers.append("%")
        aligns.append("right")
    headers.append("Cost")
    aligns.append("right")
    num_cols = len(headers)

    def _empty_cells() -> list[str]:
        return [""] * num_cols

    # ── Pass 1: build all row data as plain strings ─────────────────────
    # Each "row" is a list of display lines, each line is a list[str] of
    # cells.  We also track per-row metadata for colorizing in pass 2.

    ROW_NORMAL = "normal"
    ROW_GAP = "gap"
    ROW_ACTIVE = "active"
    ROW_REMAINING = "remaining"
    ROW_PROJECTED = "projected"

    # (lines, row_type)
    all_rows: list[tuple[list[list[str]], str]] = []

    for block in blocks:
        if block.is_gap:
            gap_seconds = (block.end_time - block.start_time).total_seconds()
            gap_dur = _fmt_gap_duration(gap_seconds)
            # Build gap text as single string; wrapping happens later if needed
            gap_text = (
                f"{_fmt_time_local(block.start_time)} - "
                f"{_fmt_time_local(block.end_time)} ({gap_dur})"
            )

            cells1 = _empty_cells()
            cells1[0] = gap_text
            cells1[1] = "(inactive)"
            cells1[2] = "-"
            cells1[3] = "-"
            if show_pct:
                cells1[4] = "-"
                cells1[-1] = "-"
            else:
                cells1[-1] = "-"

            all_rows.append(([cells1], ROW_GAP))

        else:
            if block.is_active:
                elapsed_secs = (now - block.start_time).total_seconds()
                remaining_secs = max(
                    (block.end_time - now).total_seconds(), 0
                )
                dur_str = (
                    f"{_fmt_duration_hm(elapsed_secs)} "
                    f"elapsed, {_fmt_duration_hm(remaining_secs)} remaining)"
                )
                duration_col = "ACTIVE"
                row_type = ROW_ACTIVE
            else:
                if block.actual_end_time:
                    elapsed_secs = (
                        block.actual_end_time - block.start_time
                    ).total_seconds()
                else:
                    elapsed_secs = BLOCK_DURATION.total_seconds()
                dur_str = f"{_fmt_duration_hm(elapsed_secs)})"
                duration_col = ""
                row_type = ROW_NORMAL

            time_str = _fmt_time_local(block.start_time)
            if not block.is_gap and block.anchor == "heuristic":
                time_str = f"~{time_str}"
            start_text = f"{time_str} ({dur_str}"

            short_models = [
                f"- {_short_model_name(m)}" for m in block.models
            ]
            if not short_models:
                short_models = [""]

            pct_str = ""
            if show_pct and eff_limit > 0:
                pct_val = (block.total_tokens / eff_limit) * 100.0
                pct_str = f"{pct_val:.1f}%"

            tokens_str = _fmt_num(block.total_tokens)
            cost_str = f"${block.cost_usd:.2f}"

            # First line
            cells1 = _empty_cells()
            cells1[0] = start_text  # may overflow; wrapping handled later
            cells1[1] = duration_col
            cells1[2] = short_models[0]
            cells1[3] = tokens_str
            ci = 4
            if show_pct:
                cells1[ci] = pct_str
                ci += 1
            cells1[ci] = cost_str

            display_lines: list[list[str]] = [cells1]

            # Continuation lines for remaining models
            for mi in range(1, len(short_models)):
                cont = _empty_cells()
                cont[2] = short_models[mi]
                display_lines.append(cont)

            all_rows.append((display_lines, row_type))

    # Footer rows (REMAINING, PROJECTED)
    footer_rows: list[tuple[list[list[str]], str]] = []
    if show_pct and eff_limit > 0:
        active_tokens = active_block.total_tokens if active_block else 0
        remaining_tokens = max(eff_limit - active_tokens, 0)
        remaining_pct = (remaining_tokens / eff_limit) * 100.0
        rem_label = f"(assuming {_fmt_num(eff_limit)} token limit)"

        rem_cells = _empty_cells()
        rem_cells[0] = rem_label
        rem_cells[1] = "REMAINING"
        rem_cells[3] = _fmt_num(remaining_tokens)
        ci = 4
        if show_pct:
            rem_cells[ci] = f"{remaining_pct:.1f}%"
            ci += 1
        footer_rows.append(([rem_cells], ROW_REMAINING))

        if active_block and active_block.projection:
            proj = active_block.projection
            proj_tokens = proj.get("totalTokens", 0)
            proj_pct = (
                (proj_tokens / eff_limit) * 100.0 if eff_limit > 0 else 0
            )
            proj_cost = proj.get("totalCost", 0.0)

            proj_cells = _empty_cells()
            proj_cells[0] = "(assuming current burn rate)"
            proj_cells[1] = "PROJECTED"
            proj_cells[3] = _fmt_num(proj_tokens)
            ci = 4
            if show_pct:
                proj_cells[ci] = f"{proj_pct:.1f}%"
                ci += 1
            proj_cells[ci] = f"${proj_cost:.2f}"
            footer_rows.append(([proj_cells], ROW_PROJECTED))

    # ── Pass 2: compute column widths from content ──────────────────────

    # Measure max content width per column from headers + all cell data.
    content_widths = [len(h) for h in headers]

    def _measure_rows(
        rows: list[tuple[list[list[str]], str]],
        skip_col0: bool = False,
    ) -> None:
        for display_lines, _ in rows:
            for line_cells in display_lines:
                for i, cell in enumerate(line_cells):
                    if skip_col0 and i == 0:
                        continue
                    content_widths[i] = max(content_widths[i], len(cell))

    _measure_rows(all_rows)
    # Footer labels (col 0) are right-justified into whatever width col 0
    # gets — they should not inflate it.
    _measure_rows(footer_rows, skip_col0=True)

    # Add padding matching upstream ccusage's ResponsiveTable.
    col_widths: list[int] = []
    for i, cw in enumerate(content_widths):
        if aligns[i] == "right":
            col_widths.append(max(cw + 3, 11))
        elif i == 1:  # Duration column
            col_widths.append(max(cw + 2, 15))
        else:
            col_widths.append(max(cw + 2, 10))

    # Get terminal width (matches ccusage's ResponsiveTable.toString()).
    try:
        term_width = os.get_terminal_size().columns
    except (OSError, ValueError):
        term_width = int(os.environ.get("COLUMNS", "120"))

    # Scale down only when table exceeds terminal width.
    # ccusage does NOT expand columns when the table fits — it uses the
    # padded content widths as-is. Session A (spec §7.6.1): the
    # ``compact`` kwarg forces this branch regardless of terminal width
    # (Review-A P2-B; mirrors ``_render_bucket_table`` semantics).
    table_overhead = 3 * num_cols + 1
    available_width = term_width - table_overhead
    if compact or (sum(col_widths) + table_overhead > term_width):
        scale_factor = available_width / sum(col_widths)
        col_widths = [
            max(
                math.floor(w * scale_factor),
                10 if aligns[i] == "right"
                else 10 if i == 0
                else 12 if i == 1
                else 8,
            )
            for i, w in enumerate(col_widths)
        ]

    # ── box-drawing characters ──────────────────────────────────────────
    if unicode_ok:
        ch = {
            "tl": "\u250c", "tm": "\u252c", "tr": "\u2510",
            "ml": "\u251c", "mm": "\u253c", "mr": "\u2524",
            "bl": "\u2514", "bm": "\u2534", "br": "\u2518",
            "h": "\u2500", "v": "\u2502",
        }
    else:
        ch = {k: c for k, c in zip(
            ["tl", "tm", "tr", "ml", "mm", "mr", "bl", "bm", "br", "h", "v"],
            "+++++++++-|",
        )}

    def hline(left: str, mid: str, right: str) -> str:
        segs = [ch["h"] * (col_widths[i] + 2) for i in range(num_cols)]
        return _dim(left + mid.join(segs) + right)

    def padcell(text: str, width: int, align: str) -> str:
        """Pad cell content to width. Text may contain ANSI codes, so we
        compute visible length by stripping escape sequences."""
        vis_len = len(re.sub(r"\033\[[0-9;]*m", "", text))
        pad_needed = width - vis_len
        if pad_needed <= 0:
            return text
        if align == "right":
            return " " * pad_needed + text
        return text + " " * pad_needed

    def make_row(cells: list[str]) -> str:
        parts: list[str] = []
        for i, cell_text in enumerate(cells):
            padded = padcell(cell_text, col_widths[i], aligns[i])
            parts.append(f" {padded} ")
        v = _dim(ch["v"])
        return v + v.join(parts) + v

    # ── Wrap + colorize helpers ─────────────────────────────────────────

    def _wrap_col0(text: str, width: int) -> list[str]:
        """Wrap column-0 text to fit *width*, breaking at word boundaries."""
        if len(text) <= width:
            return [text]
        # Try to break at a word boundary.
        split_at = width
        space_idx = text.rfind(" ", 0, width + 1)
        if space_idx > width // 2:
            split_at = space_idx + 1
        part1 = text[:split_at].rstrip()
        part2 = text[split_at:].lstrip()
        lines_out = [part1]
        if part2:
            lines_out.extend(_wrap_col0(part2, width))
        return lines_out

    def _colorize_cell(text: str, col_idx: int, row_type: str) -> str:
        """Apply ANSI color to a cell based on row type and column."""
        if row_type == ROW_GAP:
            return _dim(text) if text else text
        if col_idx == 1:
            if row_type == ROW_ACTIVE:
                return _green(text) if text == "ACTIVE" else text
            if row_type == ROW_REMAINING:
                return _blue(text) if text == "REMAINING" else text
            if row_type == ROW_PROJECTED:
                return _yellow(text) if text == "PROJECTED" else text
        return text

    # ── Render output ───────────────────────────────────────────────────

    # Title banner
    title = "Claude Code Token Usage Report - Session Blocks"
    lines: list[str] = []
    lines.append(_render_title_banner(title, unicode_ok=unicode_ok, color=color))
    lines.append("")

    # Header
    lines.append(hline(ch["tl"], ch["tm"], ch["tr"]))
    header_cells = [_cyan(h) for h in headers]
    lines.append(make_row(header_cells))
    lines.append(hline(ch["ml"], ch["mm"], ch["mr"]))

    # Data rows
    col0_w = col_widths[0]

    def _render_block_row(
        display_lines: list[list[str]], row_type: str
    ) -> None:
        """Render one block's display lines, wrapping col 0 and truncating
        the Tokens column as needed."""
        for li, line_cells in enumerate(display_lines):
            # Wrap column 0 if it overflows.
            col0_text = line_cells[0]
            col0_parts = _wrap_col0(col0_text, col0_w) if col0_text else [""]

            for wi, c0_part in enumerate(col0_parts):
                cells = _empty_cells()
                cells[0] = _colorize_cell(c0_part, 0, row_type)
                if wi == 0:
                    # First wrap-line carries the real cell data.
                    for ci in range(1, num_cols):
                        raw = line_cells[ci]
                        # Truncate tokens column if needed.
                        if ci == 3 and raw and raw != "-":
                            raw = _truncate_num(raw, col_widths[ci])
                        cells[ci] = _colorize_cell(raw, ci, row_type)
                lines.append(make_row(cells))

    for idx, (display_lines, row_type) in enumerate(all_rows):
        _render_block_row(display_lines, row_type)
        if idx < len(all_rows) - 1:
            lines.append(hline(ch["ml"], ch["mm"], ch["mr"]))

    # Footer rows
    for fi, (display_lines, row_type) in enumerate(footer_rows):
        lines.append(hline(ch["ml"], ch["mm"], ch["mr"]))
        # Right-align the label in column 0 for footer rows.
        for line_cells in display_lines:
            line_cells[0] = line_cells[0].rjust(col0_w)
        _render_block_row(display_lines, row_type)

    # Bottom border
    lines.append(hline(ch["bl"], ch["bm"], ch["br"]))

    rendered = "\n".join(lines)
    has_heuristic = any(
        (not b.is_gap) and b.anchor == "heuristic" for b in blocks
    )
    if has_heuristic:
        legend = _dim(
            "~ = approximate start "
            "(no recorded Anthropic reset for this window)"
        )
        rendered = f"{rendered}\n{legend}"
    return rendered


def _daily_row_dict(d: BucketUsage, *, date_key: str) -> dict[str, Any]:
    """Single bucket → upstream-shaped row dict.

    Shared by `_bucket_to_json` and `_bucket_by_project_to_json` so the per-row
    shape (field set + order) can never drift. Key order matches ccusage:
      date_key, inputTokens, outputTokens, cacheCreationTokens,
      cacheReadTokens, totalTokens, totalCost, modelsUsed, modelBreakdowns.
    """
    return {
        date_key: d.bucket,
        "inputTokens": d.input_tokens,
        "outputTokens": d.output_tokens,
        "cacheCreationTokens": d.cache_creation_tokens,
        "cacheReadTokens": d.cache_read_tokens,
        "totalTokens": d.total_tokens,
        "totalCost": d.cost_usd,
        "modelsUsed": list(d.models),
        "modelBreakdowns": list(d.model_breakdowns),
    }


def _bucket_totals_dict(buckets) -> dict[str, Any]:
    """Aggregate totals across buckets (key order matches ccusage; note
    totalCost BEFORE totalTokens)."""
    return {
        "inputTokens": sum(b.input_tokens for b in buckets),
        "outputTokens": sum(b.output_tokens for b in buckets),
        "cacheCreationTokens": sum(b.cache_creation_tokens for b in buckets),
        "cacheReadTokens": sum(b.cache_read_tokens for b in buckets),
        "totalCost": stable_sum(b.cost_usd for b in buckets),
        "totalTokens": sum(b.total_tokens for b in buckets),
    }


def _bucket_to_json(
    buckets: list[BucketUsage],
    *,
    list_key: str,
    date_key: str,
    extra: "dict | None" = None,
) -> str:
    """Serialize bucket aggregates to JSON matching upstream ccusage's shape.

    `list_key`  is the top-level array name ("daily" or "monthly").
    `date_key`  is the per-item bucket field name ("date" or "month").

    Key order inside each item matches ccusage:
      date_key, inputTokens, outputTokens, cacheCreationTokens,
      cacheReadTokens, totalTokens, totalCost, modelsUsed, modelBreakdowns.
    Totals key order (note: totalCost BEFORE totalTokens, per ccusage).
    """
    bucket_list = [_daily_row_dict(d, date_key=date_key) for d in buckets]
    totals = _bucket_totals_dict(buckets)
    body = {list_key: bucket_list, "totals": totals}
    if extra:  # #341 R8 decoration (accountKey/accountLabel; empty unless --account)
        body.update(extra)
    payload = stamp_schema_version(body)
    return json.dumps(payload, indent=2)


def _bucket_by_project_to_json(project_groups, *, date_key: str = "date",
                               extra: "dict | None" = None) -> str:
    """Serialize ``[(label, [BucketUsage]), ...]`` to ``{projects:{label:[rows]},
    totals}`` (upstream ccusage daily --instances shape). Caller passes the
    disambiguated (unique, non-aliased) label per group; insertion order is
    preserved as the JSON key order."""
    projects: dict[str, Any] = {}
    all_buckets: list = []
    for label, buckets in project_groups:
        projects[label] = [_daily_row_dict(b, date_key=date_key) for b in buckets]
        all_buckets.extend(buckets)
    body = {"projects": projects, "totals": _bucket_totals_dict(all_buckets)}
    if extra:  # #341 R8 decoration (accountKey/accountLabel; empty unless --account)
        body.update(extra)
    payload = stamp_schema_version(body)
    return json.dumps(payload, indent=2)


def calendar_basis_fields(week_start_name: str) -> dict:
    """What every weekly command adds to its JSON under `--calendar-weeks`
    (#1267), after the keys it always had."""
    return {"weekBasis": "calendar", "weekStartDay": week_start_name}


def _weekly_to_json(
    buckets: list[BucketUsage],
    weeks: list[SubWeek],
    week_pct_overlay: list[tuple[float | None, float | None]],
    *,
    extra: "dict | None" = None,
) -> str:
    """Serialize weekly rollup to JSON.

    Shape:
      {
        "weekly": [
          {
            "week": "YYYY-MM-DD",          # API-derived week_start_date (stable contract / lookup key)
            "displayWeek": "YYYY-MM-DD",   # effective post-reset start; equals `week` for non-reset weeks
            "weekStartAt": "...ISO...",
            "weekEndAt": "...ISO...",
            "weekSource": "snapshot" | "extrapolated",
            "inputTokens": int, "cacheCreationTokens": int, "cacheReadTokens": int,
            "outputTokens": int, "totalTokens": int, "totalCost": float,
            "usedPct": float | null, "dollarsPerPercent": float | null,
            "modelsUsed": [...], "modelBreakdowns": [...]
          }, ...
        ],
        "totals": { inputTokens, cacheCreationTokens, cacheReadTokens,
                    outputTokens, totalTokens, totalCost }
      }
    """
    assert len(week_pct_overlay) == len(buckets), (
        f"week_pct_overlay length {len(week_pct_overlay)} does not match "
        f"buckets length {len(buckets)} — caller contract violated"
    )
    # Build dict lookup from segment key → SubWeek for metadata. NOT
    # `start_date`: the two billing cycles of an in-place-credited week share
    # it, and both legitimately emit the same `"week"` value below.
    week_by_key = {w.segment_key: w for w in weeks}

    weekly_list: list[dict[str, Any]] = []
    tot_input = tot_cache_c = tot_cache_r = tot_output = tot_total = 0
    tot_cost = 0.0
    for i, bucket in enumerate(buckets):
        w = week_by_key.get(bucket.bucket)
        if w is None:
            # Defensive: bucket key should always match a SubWeek (_aggregate_weekly
            # only emits keys derived from the provided weeks list). Raise loud
            # rather than silently emit partial data.
            raise ValueError(
                f"bucket key {bucket.bucket!r} has no matching SubWeek in `weeks`"
            )
        pct, dpc = week_pct_overlay[i]
        weekly_list.append({
            # `week` stays the SubWeek's `start_date` — the billing-cycle join
            # key into `weekly_usage_snapshots.week_start_date`, which a credit
            # never moves. Sourced from the SubWeek now that `bucket.bucket` is
            # the segment key. Row identity is the pair (week, weekStartAt).
            "week": w.start_date.isoformat(),
            "displayWeek": w.display_start_date.isoformat(),
            "weekStartAt": w.start_ts,
            "weekEndAt": w.end_ts,
            "weekSource": w.source,
            "inputTokens": bucket.input_tokens,
            "cacheCreationTokens": bucket.cache_creation_tokens,
            "cacheReadTokens": bucket.cache_read_tokens,
            "outputTokens": bucket.output_tokens,
            "totalTokens": bucket.total_tokens,
            "totalCost": bucket.cost_usd,
            "usedPct": pct,
            "dollarsPerPercent": dpc,
            "modelsUsed": bucket.models,
            "modelBreakdowns": bucket.model_breakdowns,
        })
        tot_input += bucket.input_tokens
        tot_cache_c += bucket.cache_creation_tokens
        tot_cache_r += bucket.cache_read_tokens
        tot_output += bucket.output_tokens
        tot_total += bucket.total_tokens
        tot_cost += bucket.cost_usd

    payload = {
        "weekly": weekly_list,
        "totals": {
            "inputTokens": tot_input,
            "cacheCreationTokens": tot_cache_c,
            "cacheReadTokens": tot_cache_r,
            "outputTokens": tot_output,
            "totalTokens": tot_total,
            "totalCost": tot_cost,
        },
    }
    if extra:  # #341 R8 decoration (accountKey/accountLabel; empty unless --account)
        payload.update(extra)
    return json.dumps(stamp_schema_version(payload), indent=2)


def _daily_compact_split(bucket: str) -> str:
    """YYYY-MM-DD → "YYYY\\nMM-DD" for compact-mode Date column."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", bucket)
    return f"{m.group(1)}\n{m.group(2)}-{m.group(3)}" if m else bucket


def _monthly_compact_split(bucket: str) -> str:
    """YYYY-MM → "YYYY\\nMM" for compact-mode Month column.

    Deliberate deviation from ccusage: upstream renders a synthetic "-01"
    day component in compact mode because its formatter is daily-oriented.
    We omit it — same information, less visual noise.
    """
    m = re.match(r"^(\d{4})-(\d{2})$", bucket)
    return f"{m.group(1)}\n{m.group(2)}" if m else bucket

_CODEX_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                 "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _codex_daily_bucket_display(bucket: str) -> str:
    """YYYY-MM-DD → "Mon DD, YYYY" (e.g. "Dec 25, 2025"). Upstream shape."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", bucket)
    if not m:
        return bucket
    return f"{_CODEX_MONTHS[int(m.group(2)) - 1]} {int(m.group(3)):02d}, {m.group(1)}"


def _codex_monthly_bucket_display(bucket: str) -> str:
    """YYYY-MM → "Mon YYYY" (e.g. "Dec 2025"). Upstream shape."""
    m = re.match(r"^(\d{4})-(\d{2})$", bucket)
    if not m:
        return bucket
    return f"{_CODEX_MONTHS[int(m.group(2)) - 1]} {m.group(1)}"


def _codex_last_activity_iso(ts: dt.datetime) -> str:
    """ISO-8601 UTC with milliseconds and Z suffix (e.g. "2025-12-25T10:03:52.375Z").

    Matches upstream ccusage-codex's session `lastActivity` format byte-exactly.
    """
    utc = ts.astimezone(dt.timezone.utc)
    # Python's .isoformat() defaults to microseconds (6 digits); upstream uses
    # milliseconds (3 digits). Truncate and append Z.
    return utc.strftime("%Y-%m-%dT%H:%M:%S") + f".{utc.microsecond // 1000:03d}Z"


def _emit_codex_no_data(
    args: argparse.Namespace, list_key: str, *, version: int = 1,
    extra: "dict[str, Any] | None" = None, filtered: bool = False,
) -> None:
    """Print upstream's empty-result sentinel for codex-{daily,monthly,session}.

    Matches ccusage-codex byte-exactly:
      - JSON: ``{"<list_key>":[],"totals":null}`` (compact separators, no
        whitespace — upstream uses ``JSON.stringify(...)`` with no indent
        argument for the empty case, even though the happy-path uses indent=2).
      - Text: ``"No Codex usage data found."`` when no filters are in effect,
        or ``"No Codex usage data found for provided filters."`` when --since
        or --until is set (matching upstream's filter-aware messaging).

    ``codex weekly`` states its ``extra`` keys and its ``version`` (#1267).
    ``filtered``: a filter of cctally's own applied (#1278).
    """
    filter_applied = filtered or bool(
        getattr(args, "since", None) or getattr(args, "until", None))
    if getattr(args, "json", False):
        # Compact separators to match Node's `JSON.stringify(obj)` output exactly.
        print(json.dumps(stamp_schema_version(
            {list_key: [], "totals": None, **(extra or {})}, version=version),
            separators=(",", ":")))
    else:
        if filter_applied:
            print("No Codex usage data found for provided filters.")
        else:
            print("No Codex usage data found.")


def _codex_models_dict(
    model_breakdowns: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Convert our internal list-of-breakdowns into upstream's models dict.

    Input: list of {modelName, inputTokens, cachedInputTokens, outputTokens,
                    reasoningOutputTokens, totalTokens, cost, isFallback}.
    Output: {<modelName>: {inputTokens, cachedInputTokens, outputTokens,
                            reasoningOutputTokens, totalTokens, isFallback}}
    Insertion order: whatever the caller passed (aggregators sort by cost desc).
    Note: the per-model `cost` / `modelName` keys from the list are dropped
    — upstream's dict doesn't include them at the per-model level.
    """
    out: dict[str, dict[str, Any]] = {}
    for mb in model_breakdowns:
        out[mb["modelName"]] = {
            "inputTokens": mb["inputTokens"],
            "cachedInputTokens": mb["cachedInputTokens"],
            "outputTokens": mb["outputTokens"],
            "reasoningOutputTokens": mb["reasoningOutputTokens"],
            "totalTokens": mb["totalTokens"],
            "isFallback": mb["isFallback"],
        }
    return out


def codex_bucket_figures(b: CodexBucketUsage) -> dict[str, Any]:
    """The six usage figures of one Codex bucket, as every Codex JSON has them."""
    return {
        "inputTokens": b.input_tokens,
        "cachedInputTokens": b.cached_input_tokens,
        "outputTokens": b.output_tokens,
        "reasoningOutputTokens": b.reasoning_output_tokens,
        "totalTokens": b.input_tokens + b.output_tokens,
        "costUSD": b.cost_usd,
    }


def _codex_bucket_to_json(
    buckets: list[CodexBucketUsage],
    *,
    list_key: str,          # "daily" or "monthly"
    date_key: str,          # "date" or "month"
    display_fn: Callable[[str], str],  # maps bucket key → human display
    extra: "dict[str, Any] | None" = None,
) -> str:
    """Serialize Codex bucket aggregates to JSON matching upstream exactly.

    ``extra`` keys (``codex weekly --current-window``'s ``window``) follow
    ``totals``; ``None`` leaves the payload unchanged.

    Per-entry shape:
      {<date_key>, inputTokens, cachedInputTokens, outputTokens,
       reasoningOutputTokens, totalTokens, costUSD, models}
    Totals:
      {inputTokens, cachedInputTokens, outputTokens,
       reasoningOutputTokens, totalTokens, costUSD}
    """
    bucket_list: list[dict[str, Any]] = []
    tot_input = tot_cached = tot_output = tot_reasoning = tot_tokens = 0
    tot_cost = 0.0
    for b in buckets:
        bucket_total = b.input_tokens + b.output_tokens
        bucket_list.append({
            date_key: display_fn(b.bucket),
            **codex_bucket_figures(b),
            "models": _codex_models_dict(b.model_breakdowns),
        })
        tot_input += b.input_tokens
        tot_cached += b.cached_input_tokens
        tot_output += b.output_tokens
        tot_reasoning += b.reasoning_output_tokens
        tot_tokens += bucket_total
        tot_cost += b.cost_usd

    totals = {
        "inputTokens": tot_input,
        "cachedInputTokens": tot_cached,
        "outputTokens": tot_output,
        "reasoningOutputTokens": tot_reasoning,
        "totalTokens": tot_tokens,
        "costUSD": tot_cost,
    }
    body: dict[str, Any] = {list_key: bucket_list, "totals": totals}
    if extra:
        body.update(extra)
    payload = stamp_schema_version(body)
    return json.dumps(payload, indent=2)


def _codex_root_short_labels(roots: list[str]) -> list[str]:
    """Given >=2 distinct root paths, return a short distinguishing label per
    root: the first path segment after their longest common ancestor — e.g.
    {".../rootA/.codex", ".../rootB/.codex"} -> ["rootA", "rootB"]. If a single
    segment isn't unique, fall back to the full post-ancestor tail, then to the
    whole path, so the returned labels are always pairwise distinct.

    Order-preserving: labels[i] corresponds to roots[i].
    """
    parts = [pathlib.PurePosixPath(r).parts for r in roots]
    common = 0
    for seg in zip(*parts):
        if len(set(seg)) == 1:
            common += 1
        else:
            break
    singles = [pr[common] if common < len(pr) else (pr[-1] if pr else "")
               for pr in parts]
    if len(set(singles)) == len(singles):
        return singles
    tails = ["/".join(pr[common:]) or (pr[-1] if pr else "") for pr in parts]
    if len(set(tails)) == len(tails):
        return tails
    return list(roots)


def _codex_session_disambiguate(sessions: list[CodexSessionUsage]) -> dict[int, str]:
    """Return ``{row_index: " (label)"}`` for codex-session rows whose
    ``session_id_path`` collides with another row's — a genuine
    cross-$CODEX_HOME-root collision (issue #110). Non-colliding rows are absent
    from the dict; callers render them byte-identically (single-root data never
    collides, so this returns ``{}`` and output is unchanged).

    ``label`` is a short distinguishing segment of the matched $CODEX_HOME root
    (see ``_codex_root_short_labels``). Mirrors ``_project_disambiguate_labels``.
    """
    path_counts: dict[str, int] = {}
    for s in sessions:
        path_counts[s.session_id_path] = path_counts.get(s.session_id_path, 0) + 1
    groups: dict[str, list[int]] = {}
    for idx, s in enumerate(sessions):
        if path_counts[s.session_id_path] > 1:
            groups.setdefault(s.session_id_path, []).append(idx)
    out: dict[int, str] = {}
    for idxs in groups.values():
        labels = _codex_root_short_labels([sessions[i].codex_root for i in idxs])
        for i, label in zip(idxs, labels):
            out[i] = f" ({label})"
    return out


def _codex_sessions_to_json(
    sessions: list[CodexSessionUsage], *,
    extra: "dict[str, Any] | None" = None,
) -> str:
    """Serialize Codex session aggregates to JSON matching upstream exactly.
    ``extra`` keys (``--account``) follow ``totals``.

    Per-session shape:
      {sessionId, lastActivity, sessionFile, directory,
       inputTokens, cachedInputTokens, outputTokens,
       reasoningOutputTokens, totalTokens, costUSD, models}
    """
    session_list: list[dict[str, Any]] = []
    tot_input = tot_cached = tot_output = tot_reasoning = tot_tokens = 0
    tot_cost = 0.0
    # Issue #110: only when two cross-root sessions share `sessionId` (the
    # relative path) does this map a colliding row to a label; otherwise empty,
    # so the per-session shape stays upstream-byte-identical (no `codexRoot`).
    disambig = _codex_session_disambiguate(sessions)
    for idx, s in enumerate(sessions):
        session_total = s.input_tokens + s.output_tokens
        entry = {
            "sessionId": s.session_id_path,
            "lastActivity": _codex_last_activity_iso(s.last_activity),
            "sessionFile": s.session_file,
            "directory": s.directory,
            "inputTokens": s.input_tokens,
            "cachedInputTokens": s.cached_input_tokens,
            "outputTokens": s.output_tokens,
            "reasoningOutputTokens": s.reasoning_output_tokens,
            "totalTokens": session_total,
            "costUSD": s.cost_usd,
            "models": _codex_models_dict(s.model_breakdowns),
        }
        if idx in disambig:
            # Additive disambiguator — `sessionId` keeps its upstream-compatible
            # relative-path value; consumers key off `codexRoot` to tell the
            # (correctly separate) colliding rows apart.
            entry["codexRoot"] = s.codex_root
        session_list.append(entry)
        tot_input += s.input_tokens
        tot_cached += s.cached_input_tokens
        tot_output += s.output_tokens
        tot_reasoning += s.reasoning_output_tokens
        tot_tokens += session_total
        tot_cost += s.cost_usd

    totals = {
        "inputTokens": tot_input,
        "cachedInputTokens": tot_cached,
        "outputTokens": tot_output,
        "reasoningOutputTokens": tot_reasoning,
        "totalTokens": tot_tokens,
        "costUSD": tot_cost,
    }
    payload = stamp_schema_version(
        {"sessions": session_list, "totals": totals, **(extra or {})})
    return json.dumps(payload, indent=2)


def _claude_sessions_to_json(sessions: list[ClaudeSessionUsage], *,
                             extra: "dict | None" = None) -> str:
    """Serialize Claude sessions to JSON (spec A2.8, amended by issue #104).

    Per-session: sessionId, projectPath, sourcePaths (list), firstActivity
    / lastActivity ISO strings, modelsUsed, token counts
    (input/cacheCreation/cacheRead/output/total), totalCost, modelBreakdowns
    (camelCased token field names, cost).

    `totalTokens` (per-session + totals) sums ALL four token components
    (input + output + cacheCreation + cacheRead) per issue #104 — matching
    `daily`/`monthly` and ccusage v20. (The field name/shape is unchanged;
    only the value definition widened to include cache.)

    totals: same 6 numeric fields aggregated across sessions.
    """
    sess_list: list[dict[str, Any]] = []
    tot_i = tot_cc = tot_cr = tot_o = tot_t = 0
    tot_cost = 0.0

    for s in sessions:
        sess_list.append({
            "sessionId": s.session_id,
            "projectPath": s.project_path,
            "sourcePaths": list(s.source_paths),
            "firstActivity": s.first_activity.isoformat(),
            "lastActivity": s.last_activity.isoformat(),
            "modelsUsed": list(s.models),
            "inputTokens": s.input_tokens,
            "cacheCreationTokens": s.cache_creation_tokens,
            "cacheReadTokens": s.cache_read_tokens,
            "outputTokens": s.output_tokens,
            "totalTokens": s.total_tokens,
            "totalCost": s.cost_usd,
            "modelBreakdowns": [
                {
                    "model": mb["model"],
                    "inputTokens": mb["input"],
                    "cacheCreationTokens": mb["cache_create"],
                    "cacheReadTokens": mb["cache_read"],
                    "outputTokens": mb["output"],
                    "cost": mb["cost"],
                }
                for mb in s.model_breakdowns
            ],
        })
        tot_i += s.input_tokens
        tot_cc += s.cache_creation_tokens
        tot_cr += s.cache_read_tokens
        tot_o += s.output_tokens
        tot_t += s.total_tokens
        tot_cost += s.cost_usd

    payload = {
        "sessions": sess_list,
        "totals": {
            "inputTokens": tot_i,
            "cacheCreationTokens": tot_cc,
            "cacheReadTokens": tot_cr,
            "outputTokens": tot_o,
            "totalTokens": tot_t,
            "totalCost": tot_cost,
        },
    }
    if extra:  # #341 R8 decoration (accountKey/accountLabel; empty unless --account)
        payload.update(extra)
    return json.dumps(stamp_schema_version(payload), indent=2)


def _render_bucket_table(
    buckets: list[BucketUsage],
    *,
    first_col_name: str,
    title_suffix: str,
    compact_split_fn: Callable[[str], str],
    breakdown: bool = False,
    compact: bool = False,
    project_groups=None,
) -> str:
    """Render bucket aggregates as a ccusage-style ANSI table.

    Shared between `daily` and `monthly` subcommands.  Parameters:
      first_col_name  — header for the bucket column ("Date" or "Month").
      title_suffix    — banner text suffix ("Daily" or "Monthly").
      compact_split_fn — function that splits a bucket string into
                         "YYYY\\n..." for compact-mode two-line display.
      compact         — force compact layout regardless of terminal width
                        (Session A `--compact` flag; spec §7.6.1).
      project_groups  — when provided as ``[(label, [BucketUsage]), ...]``,
                        render section layout: a ``Project: <label>`` header
                        per group with one global Total footer summed across
                        all groups (`daily -i/--instances`; issue #86 Session
                        E). Default ``None`` = today's flat single-table
                        behavior driven by ``buckets``.

    Mirrors ccusage's ResponsiveTable behavior: single-line headers and dates
    when content fits the terminal; falls back to two-line compact headers
    ("Cache"/"Create") and dates ("YYYY"/"MM-DD") with numeric truncation when
    scaling is needed. Breakdown rows are a single line ("  └─ model") in
    gray; the Total row is colored yellow.
    """
    color = _supports_color_stdout()
    unicode_ok = _supports_unicode_stdout()

    def _dim(s: str) -> str:
        return _style_ansi(s, "90", color)

    def _cyan(s: str) -> str:
        return _style_ansi(s, "36", color)

    def _bold(s: str) -> str:
        return _style_ansi(s, "1", color)

    def _yellow(s: str) -> str:
        return _style_ansi(s, "33", color)

    def _gray(s: str) -> str:
        return _style_ansi(s, "90", color)

    headers = [
        first_col_name, "Models", "Input", "Output",
        "Cache Create", "Cache Read", "Total Tokens", "Cost (USD)",
    ]
    aligns = ["left", "left", "right", "right", "right", "right", "right", "right"]
    num_cols = len(headers)

    arrow = "  \u2514\u2500" if unicode_ok else "  |_"

    # ── Build raw rows: each is (cells, row_type) where a cell is the
    #    tuple (text, color_fn_or_none). `text` may contain '\n' for
    #    multi-line cells (Models list, compact Date).
    ROW_DATA, ROW_BREAKDOWN, ROW_FOOTER, ROW_PROJECT = "data", "breakdown", "footer", "project"
    raw_rows: list[tuple[list[tuple[str, Any]], str]] = []

    def _emit_data_and_breakdown(d):
        # ccusage formatModelsDisplayMultiline: uniq → sort alphabetical
        short_models = sorted({_short_model_name(m) for m in d.models})
        models_text = "\n".join(f"- {m}" for m in short_models) if short_models else ""
        data_cells = [
            (d.bucket, None),
            (models_text, None),
            (_fmt_num(d.input_tokens), None),
            (_fmt_num(d.output_tokens), None),
            (_fmt_num(d.cache_creation_tokens), None),
            (_fmt_num(d.cache_read_tokens), None),
            (_fmt_num(d.total_tokens), None),
            (f"${d.cost_usd:.2f}", None),
        ]
        raw_rows.append((data_cells, ROW_DATA))

        if breakdown:
            for mb in d.model_breakdowns:
                short = _short_model_name(mb["modelName"])
                mb_input = int(mb["inputTokens"])
                mb_output = int(mb["outputTokens"])
                mb_cc = int(mb["cacheCreationTokens"])
                mb_cr = int(mb["cacheReadTokens"])
                mb_total = mb_input + mb_output + mb_cc + mb_cr
                mb_cost = float(mb["cost"])
                bd_cells = [
                    (f"{arrow} {short}", _gray),
                    ("", None),
                    (_fmt_num(mb_input), _gray),
                    (_fmt_num(mb_output), _gray),
                    (_fmt_num(mb_cc), _gray),
                    (_fmt_num(mb_cr), _gray),
                    (_fmt_num(mb_total), _gray),
                    (f"${mb_cost:.2f}", _gray),
                ]
                raw_rows.append((bd_cells, ROW_BREAKDOWN))

    if project_groups is not None:
        # Project-aware section layout (daily --instances): one cyan
        # `Project: <label>` header per group, then that group's normal
        # ROW_DATA (+ ROW_BREAKDOWN children); the single footer is computed
        # by flattening all groups' buckets.
        footer_buckets: list = []
        for label, group_buckets in project_groups:
            header_cells = [(f"Project: {label}", _cyan)] + [("", None)] * (num_cols - 1)
            raw_rows.append((header_cells, ROW_PROJECT))
            for d in group_buckets:
                _emit_data_and_breakdown(d)
                footer_buckets.append(d)
    else:
        for d in buckets:
            _emit_data_and_breakdown(d)
        footer_buckets = buckets

    # Total footer row — yellow on all populated cells.
    tot_input = sum(d.input_tokens for d in footer_buckets)
    tot_output = sum(d.output_tokens for d in footer_buckets)
    tot_cc = sum(d.cache_creation_tokens for d in footer_buckets)
    tot_cr = sum(d.cache_read_tokens for d in footer_buckets)
    tot_tokens = sum(d.total_tokens for d in footer_buckets)
    tot_cost = stable_sum(d.cost_usd for d in footer_buckets)
    footer_cells = [
        ("Total", _yellow),
        ("", None),
        (_fmt_num(tot_input), _yellow),
        (_fmt_num(tot_output), _yellow),
        (_fmt_num(tot_cc), _yellow),
        (_fmt_num(tot_cr), _yellow),
        (_fmt_num(tot_tokens), _yellow),
        (f"${tot_cost:.2f}", _yellow),
    ]
    raw_rows.append((footer_cells, ROW_FOOTER))

    # ── Compute content widths (single-line form: header as-is, dates
    #    single-line). Multi-line cell width = longest line.
    def _max_line_width(s: str) -> int:
        if not s:
            return 0
        return max(len(line) for line in s.split("\n"))

    content_widths = [len(h) for h in headers]
    for cells, _rt in raw_rows:
        for i, (text, _c) in enumerate(cells):
            content_widths[i] = max(content_widths[i], _max_line_width(text))

    # ── Wide-mode column widths (ccusage formula) ───────────────────────
    def _wide_width(i: int, content: int) -> int:
        if aligns[i] == "right":
            return max(content + 3, 11)
        if i == 1:           # Models
            return max(content + 2, 15)
        return max(content + 2, 10)

    col_widths = [_wide_width(i, content_widths[i]) for i in range(num_cols)]

    try:
        term_width = os.get_terminal_size().columns
    except (OSError, ValueError):
        term_width = int(os.environ.get("COLUMNS", "120"))

    border_overhead = 3 * num_cols + 1
    # Session A (spec §7.6.1): `compact=True` (set by `--compact` flag on
    # daily/monthly/weekly/blocks/...) forces compact-mode regardless of
    # the actual terminal width. Auto-detected width-overflow continues to
    # trigger compact mode as before.
    compact_mode = compact or (sum(col_widths) + border_overhead > term_width)

    if compact_mode:
        # Scale down proportionally with narrow minimums.
        available = term_width - border_overhead
        total_col = sum(col_widths)
        scale = available / total_col if total_col > 0 else 1.0

        def _narrow_min(i: int) -> int:
            if aligns[i] == "right":
                return 10
            if i == 0:       # Date
                return 10
            if i == 1:       # Models
                return 12
            return 8

        col_widths = [
            max(int(w * scale), _narrow_min(i))
            for i, w in enumerate(col_widths)
        ]
        remainder = available - sum(col_widths)
        if remainder > 0:
            col_widths[1] += remainder

    # ── Choose header presentation: single-line in wide mode;
    #    split multi-word headers to 2 lines when compact.
    if compact_mode:
        header_display = [h.replace(" ", "\n") for h in headers]
    else:
        header_display = headers[:]

    # ── Convert raw rows to multi-line display rows. In compact mode
    #    dates split to 2 lines ("YYYY" / "MM-DD").
    def _split_cell(text: str) -> list[str]:
        return text.split("\n") if text else [""]

    def _split_bucket_if_compact(text: str) -> str:
        if compact_mode:
            return compact_split_fn(text)
        return text

    display_rows: list[tuple[list[list[tuple[str, Any]]], str]] = []
    for cells, row_type in raw_rows:
        processed: list[tuple[str, Any]] = []
        for i, (text, cfn) in enumerate(cells):
            t = _split_bucket_if_compact(text) if i == 0 else text
            processed.append((t, cfn))
        line_counts = [len(_split_cell(t)) for t, _ in processed]
        n_lines = max(line_counts) if line_counts else 1
        row_lines: list[list[tuple[str, Any]]] = []
        for li in range(n_lines):
            row_cells: list[tuple[str, Any]] = []
            for (text, cfn) in processed:
                parts = _split_cell(text)
                row_cells.append((parts[li] if li < len(parts) else "", cfn))
            row_lines.append(row_cells)
        display_rows.append((row_lines, row_type))

    # Header display lines (multi-line in compact mode).
    header_line_counts = [len(_split_cell(h)) for h in header_display]
    header_n_lines = max(header_line_counts) if header_line_counts else 1
    header_lines: list[list[str]] = []
    for li in range(header_n_lines):
        line = []
        for h in header_display:
            parts = _split_cell(h)
            line.append(parts[li] if li < len(parts) else "")
        header_lines.append(line)

    # ── Box-drawing chars ───────────────────────────────────────────────
    if unicode_ok:
        ch = {
            "tl": "\u250c", "tm": "\u252c", "tr": "\u2510",
            "ml": "\u251c", "mm": "\u253c", "mr": "\u2524",
            "bl": "\u2514", "bm": "\u2534", "br": "\u2518",
            "h": "\u2500", "v": "\u2502",
        }
    else:
        ch = {k: c for k, c in zip(
            ["tl", "tm", "tr", "ml", "mm", "mr", "bl", "bm", "br", "h", "v"],
            "+++++++++-|",
        )}

    def hline(left: str, mid: str, right: str) -> str:
        segs = [ch["h"] * (col_widths[i] + 2) for i in range(num_cols)]
        return _dim(left + mid.join(segs) + right)

    def padcell(text: str, width: int, align: str) -> str:
        vis_len = len(re.sub(r"\033\[[0-9;]*m", "", text))
        pad_needed = width - vis_len
        if pad_needed <= 0:
            return text
        if align == "right":
            return " " * pad_needed + text
        return text + " " * pad_needed

    def make_row(cells: list[str]) -> str:
        parts: list[str] = []
        for i, cell_text in enumerate(cells):
            padded = padcell(cell_text, col_widths[i], aligns[i])
            parts.append(f" {padded} ")
        v = _dim(ch["v"])
        return v + v.join(parts) + v

    # ── Title banner ────────────────────────────────────────────────────
    lines: list[str] = []
    lines.append("")
    title = f"Claude Code Token Usage Report - {title_suffix}"
    title_padded = f"  {title}  "
    tw = len(title_padded)
    dash = "\u2500" if unicode_ok else "-"
    vb = "\u2502" if unicode_ok else "|"
    if unicode_ok:
        banner_top = f" \u256d{dash * tw}\u256e"
        banner_bot = f" \u2570{dash * tw}\u256f"
    else:
        banner_top = f" +{'-' * tw}+"
        banner_bot = f" +{'-' * tw}+"
    lines.append(banner_top)
    lines.append(f" {vb}" + " " * tw + vb)
    lines.append(f" {vb}" + _bold(title_padded) + vb)
    lines.append(f" {vb}" + " " * tw + vb)
    lines.append(banner_bot)
    lines.append("")

    # ── Header ──────────────────────────────────────────────────────────
    lines.append(hline(ch["tl"], ch["tm"], ch["tr"]))
    for line_cells in header_lines:
        lines.append(make_row([_cyan(c) for c in line_cells]))
    lines.append(hline(ch["ml"], ch["mm"], ch["mr"]))

    # ── Data + footer rows, with separators between every row ──────────
    numeric_cols = (2, 3, 4, 5, 6, 7)  # Input, Output, CacheC, CacheR, Total, Cost

    def _render_display_row(row_lines: list[list[tuple[str, Any]]]) -> None:
        for line_cells in row_lines:
            rendered: list[str] = []
            for ci, (text, cfn) in enumerate(line_cells):
                out = text
                if compact_mode and ci in numeric_cols and out:
                    out = _truncate_num(out, col_widths[ci])
                if cfn is not None and out:
                    out = cfn(out)
                rendered.append(out)
            lines.append(make_row(rendered))

    for idx, (row_lines, _rt) in enumerate(display_rows):
        _render_display_row(row_lines)
        if idx < len(display_rows) - 1:
            lines.append(hline(ch["ml"], ch["mm"], ch["mr"]))

    lines.append(hline(ch["bl"], ch["bm"], ch["br"]))
    return "\n".join(lines)


def _render_weekly_table(
    buckets: list[BucketUsage],
    week_pct_overlay: list[tuple[float | None, float | None]],
    *,
    weeks: list["SubWeek"],
    compact_split_fn: Callable[[str], str],
    breakdown: bool = False,
    compact: bool = False,
) -> str:
    """Render weekly bucket aggregates as a ccusage-style ANSI table.

    `weeks` is the parallel `SubWeek` metadata list \u2014 each `bucket.bucket`
    key (`SubWeek.segment_key`) maps to one `SubWeek` via a local
    lookup. The Week column is rendered from `display_start_date` so that
    post-early-reset weeks show their effective start (e.g., 2026-04-13)
    rather than the API-derived backdated `start_date` (e.g., 2026-04-11);
    for non-reset weeks the two are equal and the rendering is unchanged.

    Near-clone of `_render_bucket_table` with two additional right-edge
    columns, `Used %` and `$/1%`, whose per-week values are supplied by
    the caller as a parallel list `week_pct_overlay[i] = (used_pct, dpc)`.
    Missing overlay values render as "\u2014" (em-dash). Breakdown sub-rows
    emit empty cells in the new columns (they are per-model, not per-week).
    The Total footer emits "\u2014" in both (summing percentages is not
    meaningful).

    `first_col_name` and `title_suffix` are hardcoded to "Week" and
    "Weekly" respectively.

    `compact` forces compact layout regardless of terminal width
    (Session A `--compact` flag; spec \u00a77.6.1). Mirrors the same kwarg
    on `_render_bucket_table` (Review-A P3-1).
    """
    assert len(week_pct_overlay) == len(buckets), (
        f"week_pct_overlay length {len(week_pct_overlay)} does not match "
        f"buckets length {len(buckets)} — caller contract violated"
    )
    # Lookup map for the Week-cell label: bucket key (= the segment's
    # `segment_key`) → SubWeek, so we can read display_start_date. Keying on
    # `start_date` would collapse the two billing cycles of an
    # in-place-credited week onto one another.
    week_by_key = {w.segment_key: w for w in weeks}
    first_col_name = "Week"
    title_suffix = "Weekly"

    color = _supports_color_stdout()
    unicode_ok = _supports_unicode_stdout()

    def _dim(s: str) -> str:
        return _style_ansi(s, "90", color)

    def _cyan(s: str) -> str:
        return _style_ansi(s, "36", color)

    def _bold(s: str) -> str:
        return _style_ansi(s, "1", color)

    def _yellow(s: str) -> str:
        return _style_ansi(s, "33", color)

    def _gray(s: str) -> str:
        return _style_ansi(s, "90", color)

    headers = [
        first_col_name, "Models", "Input", "Output",
        "Cache Create", "Cache Read", "Total Tokens", "Cost (USD)",
        "Used %", "$/1%",
    ]
    aligns = [
        "left", "left", "right", "right", "right", "right", "right", "right",
        "right", "right",
    ]
    num_cols = len(headers)

    arrow = "  \u2514\u2500" if unicode_ok else "  |_"
    em_dash = "\u2014" if unicode_ok else "-"

    # ── Build raw rows: each is (cells, row_type) where a cell is the
    #    tuple (text, color_fn_or_none). `text` may contain '\n' for
    #    multi-line cells (Models list, compact Date).
    ROW_DATA, ROW_BREAKDOWN, ROW_FOOTER = "data", "breakdown", "footer"
    raw_rows: list[tuple[list[tuple[str, Any]], str]] = []

    for i, d in enumerate(buckets):
        # ccusage formatModelsDisplayMultiline: uniq → sort alphabetical
        short_models = sorted({_short_model_name(m) for m in d.models})
        models_text = "\n".join(f"- {m}" for m in short_models) if short_models else ""
        used_pct, dpc = week_pct_overlay[i]
        used_pct_text = f"{used_pct:.1f}%" if used_pct is not None else em_dash
        dpc_text = f"{dpc:.3f}" if dpc is not None else em_dash
        # Render the Week column from display_start_date — equals d.bucket
        # for non-reset weeks; shifted forward for post-early-reset weeks.
        # The bucket-aggregation contract guarantees a SubWeek for every
        # bucket key, so a missing key here is a contract violation; raise
        # KeyError loudly to mirror the dashboard's `next(...)`-raises-
        # StopIteration call site at _dashboard_build_weekly_periods.
        sw = week_by_key[d.bucket]
        display_label = sw.display_start_date.isoformat()
        data_cells = [
            (display_label, None),
            (models_text, None),
            (_fmt_num(d.input_tokens), None),
            (_fmt_num(d.output_tokens), None),
            (_fmt_num(d.cache_creation_tokens), None),
            (_fmt_num(d.cache_read_tokens), None),
            (_fmt_num(d.total_tokens), None),
            (f"${d.cost_usd:.2f}", None),
            (used_pct_text, None),
            (dpc_text, None),
        ]
        raw_rows.append((data_cells, ROW_DATA))

        if breakdown:
            for mb in d.model_breakdowns:
                short = _short_model_name(mb["modelName"])
                mb_input = int(mb["inputTokens"])
                mb_output = int(mb["outputTokens"])
                mb_cc = int(mb["cacheCreationTokens"])
                mb_cr = int(mb["cacheReadTokens"])
                mb_total = mb_input + mb_output + mb_cc + mb_cr
                mb_cost = float(mb["cost"])
                bd_cells = [
                    (f"{arrow} {short}", _gray),
                    ("", None),
                    (_fmt_num(mb_input), _gray),
                    (_fmt_num(mb_output), _gray),
                    (_fmt_num(mb_cc), _gray),
                    (_fmt_num(mb_cr), _gray),
                    (_fmt_num(mb_total), _gray),
                    (f"${mb_cost:.2f}", _gray),
                    ("", None),
                    ("", None),
                ]
                raw_rows.append((bd_cells, ROW_BREAKDOWN))

    # Total footer row — yellow on all populated cells.
    tot_input = sum(d.input_tokens for d in buckets)
    tot_output = sum(d.output_tokens for d in buckets)
    tot_cc = sum(d.cache_creation_tokens for d in buckets)
    tot_cr = sum(d.cache_read_tokens for d in buckets)
    tot_tokens = sum(d.total_tokens for d in buckets)
    tot_cost = stable_sum(d.cost_usd for d in buckets)
    footer_cells = [
        ("Total", _yellow),
        ("", None),
        (_fmt_num(tot_input), _yellow),
        (_fmt_num(tot_output), _yellow),
        (_fmt_num(tot_cc), _yellow),
        (_fmt_num(tot_cr), _yellow),
        (_fmt_num(tot_tokens), _yellow),
        (f"${tot_cost:.2f}", _yellow),
        (em_dash, _yellow),
        (em_dash, _yellow),
    ]
    raw_rows.append((footer_cells, ROW_FOOTER))

    # ── Compute content widths (single-line form: header as-is, dates
    #    single-line). Multi-line cell width = longest line.
    def _max_line_width(s: str) -> int:
        if not s:
            return 0
        return max(len(line) for line in s.split("\n"))

    content_widths = [len(h) for h in headers]
    for cells, _rt in raw_rows:
        for i, (text, _c) in enumerate(cells):
            content_widths[i] = max(content_widths[i], _max_line_width(text))

    # ── Wide-mode column widths (ccusage formula) ───────────────────────
    def _wide_width(i: int, content: int) -> int:
        if aligns[i] == "right":
            return max(content + 3, 11)
        if i == 1:           # Models
            return max(content + 2, 15)
        return max(content + 2, 10)

    col_widths = [_wide_width(i, content_widths[i]) for i in range(num_cols)]

    try:
        term_width = os.get_terminal_size().columns
    except (OSError, ValueError):
        term_width = int(os.environ.get("COLUMNS", "120"))

    border_overhead = 3 * num_cols + 1
    # Session A (spec §7.6.1): `compact=True` (set by `--compact` flag on
    # daily/monthly/weekly/blocks/...) forces compact-mode regardless of
    # the actual terminal width. Auto-detected width-overflow continues to
    # trigger compact mode as before.
    compact_mode = compact or (sum(col_widths) + border_overhead > term_width)

    if compact_mode:
        # Scale down proportionally with narrow minimums.
        available = term_width - border_overhead
        total_col = sum(col_widths)
        scale = available / total_col if total_col > 0 else 1.0

        def _narrow_min(i: int) -> int:
            if aligns[i] == "right":
                return 10
            if i == 0:       # Week
                return 10
            if i == 1:       # Models
                return 12
            return 8

        col_widths = [
            max(int(w * scale), _narrow_min(i))
            for i, w in enumerate(col_widths)
        ]
        remainder = available - sum(col_widths)
        if remainder > 0:
            col_widths[1] += remainder

    # ── Choose header presentation: single-line in wide mode;
    #    split multi-word headers to 2 lines when compact.
    if compact_mode:
        header_display = [h.replace(" ", "\n") for h in headers]
    else:
        header_display = headers[:]

    # ── Convert raw rows to multi-line display rows. In compact mode
    #    dates split to 2 lines ("YYYY" / "MM-DD").
    def _split_cell(text: str) -> list[str]:
        return text.split("\n") if text else [""]

    def _split_bucket_if_compact(text: str) -> str:
        if compact_mode:
            return compact_split_fn(text)
        return text

    display_rows: list[tuple[list[list[tuple[str, Any]]], str]] = []
    for cells, row_type in raw_rows:
        processed: list[tuple[str, Any]] = []
        for i, (text, cfn) in enumerate(cells):
            t = _split_bucket_if_compact(text) if i == 0 else text
            processed.append((t, cfn))
        line_counts = [len(_split_cell(t)) for t, _ in processed]
        n_lines = max(line_counts) if line_counts else 1
        row_lines: list[list[tuple[str, Any]]] = []
        for li in range(n_lines):
            row_cells: list[tuple[str, Any]] = []
            for (text, cfn) in processed:
                parts = _split_cell(text)
                row_cells.append((parts[li] if li < len(parts) else "", cfn))
            row_lines.append(row_cells)
        display_rows.append((row_lines, row_type))

    # Header display lines (multi-line in compact mode).
    header_line_counts = [len(_split_cell(h)) for h in header_display]
    header_n_lines = max(header_line_counts) if header_line_counts else 1
    header_lines: list[list[str]] = []
    for li in range(header_n_lines):
        line = []
        for h in header_display:
            parts = _split_cell(h)
            line.append(parts[li] if li < len(parts) else "")
        header_lines.append(line)

    # ── Box-drawing chars ───────────────────────────────────────────────
    if unicode_ok:
        ch = {
            "tl": "\u250c", "tm": "\u252c", "tr": "\u2510",
            "ml": "\u251c", "mm": "\u253c", "mr": "\u2524",
            "bl": "\u2514", "bm": "\u2534", "br": "\u2518",
            "h": "\u2500", "v": "\u2502",
        }
    else:
        ch = {k: c for k, c in zip(
            ["tl", "tm", "tr", "ml", "mm", "mr", "bl", "bm", "br", "h", "v"],
            "+++++++++-|",
        )}

    def hline(left: str, mid: str, right: str) -> str:
        segs = [ch["h"] * (col_widths[i] + 2) for i in range(num_cols)]
        return _dim(left + mid.join(segs) + right)

    def padcell(text: str, width: int, align: str) -> str:
        vis_len = len(re.sub(r"\033\[[0-9;]*m", "", text))
        pad_needed = width - vis_len
        if pad_needed <= 0:
            return text
        if align == "right":
            return " " * pad_needed + text
        return text + " " * pad_needed

    def make_row(cells: list[str]) -> str:
        parts: list[str] = []
        for i, cell_text in enumerate(cells):
            padded = padcell(cell_text, col_widths[i], aligns[i])
            parts.append(f" {padded} ")
        v = _dim(ch["v"])
        return v + v.join(parts) + v

    # ── Title banner ────────────────────────────────────────────────────
    lines: list[str] = []
    lines.append("")
    title = f"Claude Code Token Usage Report - {title_suffix}"
    title_padded = f"  {title}  "
    tw = len(title_padded)
    dash = "\u2500" if unicode_ok else "-"
    vb = "\u2502" if unicode_ok else "|"
    if unicode_ok:
        banner_top = f" \u256d{dash * tw}\u256e"
        banner_bot = f" \u2570{dash * tw}\u256f"
    else:
        banner_top = f" +{'-' * tw}+"
        banner_bot = f" +{'-' * tw}+"
    lines.append(banner_top)
    lines.append(f" {vb}" + " " * tw + vb)
    lines.append(f" {vb}" + _bold(title_padded) + vb)
    lines.append(f" {vb}" + " " * tw + vb)
    lines.append(banner_bot)
    lines.append("")

    # ── Header ──────────────────────────────────────────────────────────
    lines.append(hline(ch["tl"], ch["tm"], ch["tr"]))
    for line_cells in header_lines:
        lines.append(make_row([_cyan(c) for c in line_cells]))
    lines.append(hline(ch["ml"], ch["mm"], ch["mr"]))

    # ── Data + footer rows, with separators between every row ──────────
    # Input, Output, CacheC, CacheR, Total, Cost, Used %, $/1%
    numeric_cols = (2, 3, 4, 5, 6, 7, 8, 9)

    def _render_display_row(row_lines: list[list[tuple[str, Any]]]) -> None:
        for line_cells in row_lines:
            rendered: list[str] = []
            for ci, (text, cfn) in enumerate(line_cells):
                out = text
                if compact_mode and ci in numeric_cols and out:
                    out = _truncate_num(out, col_widths[ci])
                if cfn is not None and out:
                    out = cfn(out)
                rendered.append(out)
            lines.append(make_row(rendered))

    for idx, (row_lines, _rt) in enumerate(display_rows):
        _render_display_row(row_lines)
        if idx < len(display_rows) - 1:
            lines.append(hline(ch["ml"], ch["mm"], ch["mr"]))

    lines.append(hline(ch["bl"], ch["bm"], ch["br"]))
    return "\n".join(lines)


def _render_codex_bucket_table(
    buckets: list[CodexBucketUsage],
    *,
    first_col_name: str,             # "Date" or "Month"
    title: "str | None",             # banner title text
    compact_split_fn: Callable[[str], str],
    bucket_display_fn: Callable[[str], str],
    breakdown: bool = False,
    force_compact: bool = False,
    banner_note: "str | None" = None,
    quota_columns: "list[tuple[float | None, float | None]] | None" = None,
) -> str:
    """Render Codex bucket aggregates matching upstream ccusage-codex daily/monthly tables.

    ``banner_note`` (``codex weekly --current-window``) is printed on its own
    line directly after the banner; ``None`` leaves the output unchanged.
    Without a ``title`` there is no banner, for a second table of one report.

    ``quota_columns`` (``codex weekly``, #1267) adds ``Used %`` and ``$/1%``
    at the end, one ``(percent, rate)`` per bucket in `weekly`'s formats.

    Byte-parity-targeted against upstream `ccusage-codex daily|monthly`:
      - banner indented by 1 space; 2-space padding around title text
      - inter-row separator (├┼...┤) between every data row AND between
        last data row and footer
      - 8 columns: <Date|Month> | Models | Input | Output | Reasoning |
                   Cache Read | Total Tokens | Cost (USD)
      - Input column = input_tokens - cached_input_tokens (non-cached)
      - Total Tokens column = input_tokens + output_tokens (derived)
    """
    color = _supports_color_stdout()
    unicode_ok = _supports_unicode_stdout()

    def _dim(s: str) -> str:  return _style_ansi(s, "90", color)
    def _cyan(s: str) -> str: return _style_ansi(s, "36", color)
    def _yellow(s: str) -> str: return _style_ansi(s, "33", color)
    def _gray(s: str) -> str: return _style_ansi(s, "90", color)

    headers = [
        first_col_name, "Models", "Input", "Output",
        "Reasoning", "Cache Read", "Total Tokens", "Cost (USD)",
    ]
    aligns = ["left", "left", "right", "right", "right", "right", "right", "right"]
    if quota_columns is not None:
        headers += ["Used %", "$/1%"]
        aligns += ["right", "right"]
    num_cols = len(headers)

    arrow = "  \u2514\u2500" if unicode_ok else "  |_"
    em_dash = "\u2014" if unicode_ok else "-"

    def _quota_cells(index: "int | None", color_fn=None) -> list[tuple[str, Any]]:
        if quota_columns is None:
            return []
        used, rate = (None, None) if index is None else quota_columns[index]
        return [(em_dash if used is None else f"{used:.1f}%", color_fn),
                (em_dash if rate is None else f"{rate:.3f}", color_fn)]

    ROW_DATA, ROW_BREAKDOWN, ROW_FOOTER = "data", "breakdown", "footer"
    raw_rows: list[tuple[list[tuple[str, Any]], str]] = []

    for index, b in enumerate(buckets):
        models_text = "\n".join(f"- {m}" for m in b.models) if b.models else ""
        non_cached = max(0, b.input_tokens - b.cached_input_tokens)
        bucket_total = b.input_tokens + b.output_tokens
        data_cells = [
            (bucket_display_fn(b.bucket), None),
            (models_text, None),
            (_fmt_num(non_cached), None),
            (_fmt_num(b.output_tokens), None),
            (_fmt_num(b.reasoning_output_tokens), None),
            (_fmt_num(b.cached_input_tokens), None),
            (_fmt_num(bucket_total), None),
            (f"${b.cost_usd:.2f}", None),
            *_quota_cells(index),
        ]
        raw_rows.append((data_cells, ROW_DATA))

        if breakdown:
            for mb in b.model_breakdowns:
                name = mb["modelName"]
                mb_input_inclusive = int(mb["inputTokens"])
                mb_cached = int(mb["cachedInputTokens"])
                mb_output = int(mb["outputTokens"])
                mb_reasoning = int(mb["reasoningOutputTokens"])
                mb_non_cached = max(0, mb_input_inclusive - mb_cached)
                mb_total = mb_input_inclusive + mb_output
                mb_cost = float(mb["cost"])
                bd_cells = [
                    (f"{arrow} {name}", _gray),
                    ("", None),
                    (_fmt_num(mb_non_cached), _gray),
                    (_fmt_num(mb_output), _gray),
                    (_fmt_num(mb_reasoning), _gray),
                    (_fmt_num(mb_cached), _gray),
                    (_fmt_num(mb_total), _gray),
                    (f"${mb_cost:.2f}", _gray),
                    *([("", None)] * (num_cols - 8)),
                ]
                raw_rows.append((bd_cells, ROW_BREAKDOWN))

    tot_input_inclusive = sum(b.input_tokens for b in buckets)
    tot_cached = sum(b.cached_input_tokens for b in buckets)
    tot_output = sum(b.output_tokens for b in buckets)
    tot_reasoning = sum(b.reasoning_output_tokens for b in buckets)
    tot_non_cached = max(0, tot_input_inclusive - tot_cached)
    tot_tokens = tot_input_inclusive + tot_output
    tot_cost = stable_sum(b.cost_usd for b in buckets)
    footer_cells = [
        ("Total", _yellow),
        ("", None),
        (_fmt_num(tot_non_cached), _yellow),
        (_fmt_num(tot_output), _yellow),
        (_fmt_num(tot_reasoning), _yellow),
        (_fmt_num(tot_cached), _yellow),
        (_fmt_num(tot_tokens), _yellow),
        (f"${tot_cost:.2f}", _yellow),
        *_quota_cells(None, _yellow),
    ]
    raw_rows.append((footer_cells, ROW_FOOTER))

    def _max_line_width(s: str) -> int:
        if not s:
            return 0
        return max(len(line) for line in s.split("\n"))

    content_widths = [len(h) for h in headers]
    for cells, _rt in raw_rows:
        for i, (text, _c) in enumerate(cells):
            content_widths[i] = max(content_widths[i], _max_line_width(text))

    def _wide_width(i: int, content: int) -> int:
        if aligns[i] == "right":
            return max(content + 3, 11)
        if i == 1:
            return max(content + 2, 15)
        return max(content + 2, 10)

    col_widths = [_wide_width(i, content_widths[i]) for i in range(num_cols)]

    try:
        term_width = os.get_terminal_size().columns
    except (OSError, ValueError):
        term_width = int(os.environ.get("COLUMNS", "120"))

    border_overhead = 3 * num_cols + 1
    # `force_compact` (from --compact) short-circuits the width-based
    # auto-detect. Matches upstream's `--compact` behavior of always
    # rendering the narrow layout regardless of terminal width.
    compact_mode = force_compact or (sum(col_widths) + border_overhead > term_width)

    if compact_mode:
        available = term_width - border_overhead
        total_col = sum(col_widths)
        scale = available / total_col if total_col > 0 else 1.0

        def _narrow_min(i: int) -> int:
            if aligns[i] == "right":
                return 10
            if i == 0:
                return 10
            if i == 1:
                return 12
            return 8

        col_widths = [
            max(int(w * scale), _narrow_min(i))
            for i, w in enumerate(col_widths)
        ]
        remainder = available - sum(col_widths)
        if remainder > 0:
            col_widths[1] += remainder

    if compact_mode:
        header_display = [h.replace(" ", "\n") for h in headers]
    else:
        header_display = headers[:]

    def _split_cell(text: str) -> list[str]:
        return text.split("\n") if text else [""]

    def _split_bucket_if_compact(text: str) -> str:
        if compact_mode:
            return compact_split_fn(text)
        return text

    display_rows: list[tuple[list[list[str]], str, list[Any]]] = []
    for cells, rt in raw_rows:
        display_cells: list[list[str]] = []
        colors: list[Any] = []
        for i, (text, cfn) in enumerate(cells):
            if rt == ROW_DATA and i == 0:
                text = _split_bucket_if_compact(text)
            lines = _split_cell(text)
            w = col_widths[i]
            truncated: list[str] = []
            for ln in lines:
                if len(ln) <= w:
                    truncated.append(ln)
                else:
                    ell = "\u2026" if unicode_ok else "..."
                    truncated.append(ln[: max(0, w - len(ell))] + ell)
            display_cells.append(truncated)
            colors.append(cfn)
        display_rows.append((display_cells, rt, colors))

    # Box-drawing
    if unicode_ok:
        TL, TR, BL, BR = "\u250c", "\u2510", "\u2514", "\u2518"
        H, V = "\u2500", "\u2502"
        T_DOWN, T_UP, T_LEFT, T_RIGHT, CROSS = "\u252c", "\u2534", "\u2524", "\u251c", "\u253c"
        RTL, RTR, RBL, RBR = "\u256d", "\u256e", "\u2570", "\u256f"
    else:
        TL = TR = BL = BR = "+"
        H, V = "-", "|"
        T_DOWN = T_UP = T_LEFT = T_RIGHT = CROSS = "+"
        RTL = RTR = RBL = RBR = "+"

    def _border_row(left: str, mid: str, right: str) -> str:
        parts = [left]
        for i, w in enumerate(col_widths):
            parts.append(H * (w + 2))
            parts.append(mid if i < num_cols - 1 else right)
        return _dim("".join(parts))

    def _pad_cell(text: str, w: int, align: str) -> str:
        if align == "right":
            return text.rjust(w)
        return text.ljust(w)

    def _render_row(display_cells: list[list[str]], colors: list[Any]) -> list[str]:
        max_h = max(len(c) for c in display_cells) if display_cells else 1
        out_lines: list[str] = []
        for li in range(max_h):
            parts: list[str] = [_dim(V)]
            for i, cell in enumerate(display_cells):
                content = cell[li] if li < len(cell) else ""
                padded = _pad_cell(content, col_widths[i], aligns[i])
                if colors[i] is not None:
                    padded = colors[i](padded)
                parts.append(f" {padded} ")
                parts.append(_dim(V))
            out_lines.append("".join(parts))
        return out_lines

    # Banner — 1-space leading indent on each line, 2-space padding around title
    banner_inner_width = max(len(title or "") + 4, 60)
    left_pad = 2
    right_pad = banner_inner_width - len(title or "") - left_pad
    indent = " "  # upstream banner indents by 1 space
    top    = indent + RTL + H * banner_inner_width + RTR
    blank  = indent + V   + " " * banner_inner_width + V
    text_line = indent + V + " " * left_pad + (title or "") + " " * right_pad + V
    bottom = indent + RBL + H * banner_inner_width + RBR
    banner_lines = [_dim(top), _dim(blank), _dim(text_line), _dim(blank), _dim(bottom)]

    # Assemble
    out: list[str] = []
    if title is not None:
        out.extend(banner_lines)
    if banner_note is not None:
        out.append(indent + banner_note)
    out.append("")  # blank line between banner and table (matches upstream)
    out.append(_border_row(TL, T_DOWN, TR))

    # Header row (cyan per cell)
    header_display_cells = [_split_cell(h) for h in header_display]
    max_h = max(len(c) for c in header_display_cells)
    for li in range(max_h):
        parts: list[str] = [_dim(V)]
        for i, cell in enumerate(header_display_cells):
            content = cell[li] if li < len(cell) else ""
            padded = _pad_cell(content, col_widths[i], aligns[i])
            parts.append(f" {_cyan(padded)} ")
            parts.append(_dim(V))
        out.append("".join(parts))
    out.append(_border_row(T_RIGHT, CROSS, T_LEFT))

    # Data + breakdown + footer, with inter-row separators
    sep = _border_row(T_RIGHT, CROSS, T_LEFT)
    for idx, (display_cells, rt, colors) in enumerate(display_rows):
        for ln in _render_row(display_cells, colors):
            out.append(ln)
        if idx < len(display_rows) - 1:
            # Separator between every row (data, breakdown, and between last
            # data row and footer) — matches upstream.
            out.append(sep)

    out.append(_border_row(BL, T_UP, BR))
    return "\n".join(out)


def _render_codex_session_table(
    sessions: list[CodexSessionUsage],
    *,
    title: str,
    force_compact: bool = False,
    tz_name: str | None = None,
    breakdown: bool = False,
) -> str:
    """Render Codex session aggregates matching upstream ccusage-codex session (11 cols).

    Columns:
      Date | Directory | Session | Models | Input | Output | Reasoning |
      Cache Read | Total Tokens | Cost (USD) | Last Activity

    Structural parity with Task 8's _render_codex_bucket_table:
      - banner with 1-space leading indent + 2-space title padding
      - inter-row separators (├┼...┤) between every row and before footer
      - Input column = non_cached_input (derived)
      - Total Tokens column = input + output (derived)

    ``force_compact`` honors upstream's ``--compact`` flag by always
    rendering the narrow layout. ``tz_name`` (from upstream's
    ``--timezone``) selects the IANA zone used to format Date /
    Last Activity cells; default falls back to local OS tz. ``breakdown``
    adds a row per model under each session, as the bucket table draws them.
    """
    color = _supports_color_stdout()
    unicode_ok = _supports_unicode_stdout()
    arrow = "  \u2514\u2500" if unicode_ok else "  |_"

    def _dim(s: str) -> str:  return _style_ansi(s, "90", color)
    def _cyan(s: str) -> str: return _style_ansi(s, "36", color)
    def _yellow(s: str) -> str: return _style_ansi(s, "33", color)

    headers = [
        "Date", "Directory", "Session", "Models",
        "Input", "Output", "Reasoning", "Cache Read",
        "Total Tokens", "Cost (USD)", "Last Activity",
    ]
    aligns = [
        "left", "left", "left", "left",
        "right", "right", "right", "right",
        "right", "right", "left",
    ]
    num_cols = len(headers)

    _display_tz = _resolve_tz(tz_name)

    def _to_display_tz(ts: dt.datetime) -> dt.datetime:
        # internal fallback: host-local intentional (AM/PM render via attribute access)
        return ts.astimezone(_display_tz) if _display_tz is not None else ts.astimezone()

    def _date_cell(ts: dt.datetime) -> str:
        local = _to_display_tz(ts)
        return f"{_CODEX_MONTHS[local.month - 1]} {local.day:02d},\n{local.year}"

    def _last_activity_cell(ts: dt.datetime) -> str:
        local = _to_display_tz(ts)
        hour_12 = local.hour % 12
        if hour_12 == 0:
            hour_12 = 12
        ampm = "a.m." if local.hour < 12 else "p.m."
        return f"{local.year}-{local.month:02d}-{local.day:02d}\n{hour_12}:{local.minute:02d}\n{ampm}"

    def _session_cell(session_id: str) -> str:
        if not session_id:
            return ""
        tail = session_id.split("-")[-1][-4:] if "-" in session_id else session_id[-4:]
        return f"\u2026{tail}\u2026" if unicode_ok else f"...{tail}..."

    ROW_DATA, ROW_FOOTER = "data", "footer"
    raw_rows: list[tuple[list[tuple[str, Any]], str]] = []

    # Issue #110: suffix the Session cell with the matched $CODEX_HOME root
    # ONLY for cross-root collisions (two rows sharing session_id_path); empty
    # for single-root data, so the table stays byte-identical.
    disambig = _codex_session_disambiguate(sessions)
    for idx, s in enumerate(sessions):
        models_text = "\n".join(f"- {m}" for m in s.models) if s.models else ""
        non_cached = max(0, s.input_tokens - s.cached_input_tokens)
        session_total = s.input_tokens + s.output_tokens
        data_cells = [
            (_date_cell(s.last_activity), None),
            (s.directory, None),
            (_session_cell(s.session_id) + disambig.get(idx, ""), None),
            (models_text, None),
            (_fmt_num(non_cached), None),
            (_fmt_num(s.output_tokens), None),
            (_fmt_num(s.reasoning_output_tokens), None),
            (_fmt_num(s.cached_input_tokens), None),
            (_fmt_num(session_total), None),
            (f"${s.cost_usd:.2f}", None),
            (_last_activity_cell(s.last_activity), None),
        ]
        raw_rows.append((data_cells, ROW_DATA))
        for mb in s.model_breakdowns if breakdown else ():
            raw_rows.append(([
                (f"{arrow} {mb['modelName']}", _dim),
                ("", None), ("", None), ("", None),
                (_fmt_num(max(0, mb["inputTokens"] - mb["cachedInputTokens"])), _dim),
                (_fmt_num(mb["outputTokens"]), _dim),
                (_fmt_num(mb["reasoningOutputTokens"]), _dim),
                (_fmt_num(mb["cachedInputTokens"]), _dim),
                (_fmt_num(mb["totalTokens"]), _dim),
                (f"${mb['cost']:.2f}", _dim),
                ("", None),
            ], ROW_DATA))

    tot_input_inclusive = sum(s.input_tokens for s in sessions)
    tot_cached = sum(s.cached_input_tokens for s in sessions)
    tot_output = sum(s.output_tokens for s in sessions)
    tot_reasoning = sum(s.reasoning_output_tokens for s in sessions)
    tot_non_cached = max(0, tot_input_inclusive - tot_cached)
    tot_tokens = tot_input_inclusive + tot_output
    tot_cost = stable_sum(s.cost_usd for s in sessions)
    footer_cells = [
        ("Total", _yellow),
        ("", None), ("", None), ("", None),
        (_fmt_num(tot_non_cached), _yellow),
        (_fmt_num(tot_output), _yellow),
        (_fmt_num(tot_reasoning), _yellow),
        (_fmt_num(tot_cached), _yellow),
        (_fmt_num(tot_tokens), _yellow),
        (f"${tot_cost:.2f}", _yellow),
        ("", None),
    ]
    raw_rows.append((footer_cells, ROW_FOOTER))

    def _max_line_width(s: str) -> int:
        if not s:
            return 0
        return max(len(line) for line in s.split("\n"))

    content_widths = [len(h) for h in headers]
    for cells, _rt in raw_rows:
        for i, (text, _c) in enumerate(cells):
            content_widths[i] = max(content_widths[i], _max_line_width(text))

    def _wide_width(i: int, content: int) -> int:
        if aligns[i] == "right":
            return max(content + 3, 11)
        if i == 0:
            return max(content + 2, 12)
        if i == 1:
            return max(content + 2, 15)
        return max(content + 2, 12)

    col_widths = [_wide_width(i, content_widths[i]) for i in range(num_cols)]

    try:
        term_width = os.get_terminal_size().columns
    except (OSError, ValueError):
        term_width = int(os.environ.get("COLUMNS", "120"))

    border_overhead = 3 * num_cols + 1
    # `force_compact` (from --compact) short-circuits the width-based
    # auto-detect so the narrow layout renders regardless of terminal width.
    if force_compact or (sum(col_widths) + border_overhead > term_width):
        available = term_width - border_overhead
        # Issue #99 / #102: the prior bare-`8` floor could scale a column
        # below its header label, and headers are padded (never truncated)
        # in the header render — so the header row grew wider than the box
        # border and the grid misaligned on narrow terminals. Mirror the
        # sibling renderers (`_render_claude_session_table` + the project
        # renderer) via the shared `_scale_down_col_widths` chokepoint:
        # numeric columns are protected at their widest DATA value while
        # text columns (incl. header labels) absorb the squeeze and may
        # truncate, keeping every box line the same width. Grows the Models
        # column (index 3) with any slack, preserving prior behavior.
        data_widths = [0] * num_cols
        for cells, _rt in raw_rows:
            for i, (text, _c) in enumerate(cells):
                data_widths[i] = max(data_widths[i], _max_line_width(text))
        col_widths = _scale_down_col_widths(
            col_widths, aligns, data_widths, available, grow_idx=3,
        )
        if breakdown:
            col_widths = widen_model_column(col_widths, aligns, [
                f"{arrow} {mb['modelName']}"
                for row in sessions for mb in row.model_breakdowns], floor=4)

    def _split_cell(text: str) -> list[str]:
        return text.split("\n") if text else [""]

    def _pad_cell(text: str, w: int, align: str) -> str:
        if align == "right":
            return text.rjust(w)
        return text.ljust(w)

    if unicode_ok:
        TL, TR, BL, BR = "\u250c", "\u2510", "\u2514", "\u2518"
        H, V = "\u2500", "\u2502"
        T_DOWN, T_UP, T_LEFT, T_RIGHT, CROSS = "\u252c", "\u2534", "\u2524", "\u251c", "\u253c"
        RTL, RTR, RBL, RBR = "\u256d", "\u256e", "\u2570", "\u256f"
    else:
        TL = TR = BL = BR = "+"
        H, V = "-", "|"
        T_DOWN = T_UP = T_LEFT = T_RIGHT = CROSS = "+"
        RTL = RTR = RBL = RBR = "+"

    def _border_row(left: str, mid: str, right: str) -> str:
        parts = [left]
        for i, w in enumerate(col_widths):
            parts.append(H * (w + 2))
            parts.append(mid if i < num_cols - 1 else right)
        return _dim("".join(parts))

    # Banner — 1-space leading indent + 2-space title padding
    banner_inner_width = max(len(title) + 4, 60)
    left_pad = 2
    right_pad = banner_inner_width - len(title) - left_pad
    indent = " "
    top    = indent + RTL + H * banner_inner_width + RTR
    blank  = indent + V   + " " * banner_inner_width + V
    text_line = indent + V + " " * left_pad + title + " " * right_pad + V
    bottom = indent + RBL + H * banner_inner_width + RBR
    out: list[str] = [_dim(top), _dim(blank), _dim(text_line), _dim(blank), _dim(bottom)]
    out.append("")  # blank line between banner and table

    out.append(_border_row(TL, T_DOWN, TR))

    # Header — labels ellipsize like data cells so a column scaled below
    # its header width stays box-aligned (issue #99 / #102 (a)). Previously
    # the header padded without truncating, so a label wider than its
    # scaled column overflowed the box border.
    header_cells = [_split_cell(h) for h in headers]
    max_h = max(len(c) for c in header_cells)
    for li in range(max_h):
        parts = [_dim(V)]
        for i, cell in enumerate(header_cells):
            content = cell[li] if li < len(cell) else ""
            content = _ellipsize(content, col_widths[i], unicode_ok)
            parts.append(f" {_cyan(_pad_cell(content, col_widths[i], aligns[i]))} ")
            parts.append(_dim(V))
        out.append("".join(parts))
    out.append(_border_row(T_RIGHT, CROSS, T_LEFT))

    # Data + footer with inter-row separators
    sep = _border_row(T_RIGHT, CROSS, T_LEFT)
    display_rows = list(raw_rows)
    for idx, (cells, rt) in enumerate(display_rows):
        split_cells = [_split_cell(t) for t, _c in cells]
        max_h = max(len(c) for c in split_cells) if split_cells else 1
        for li in range(max_h):
            parts = [_dim(V)]
            for i, (text, cfn) in enumerate(cells):
                content = split_cells[i][li] if li < len(split_cells[i]) else ""
                # Ellipsis-truncate only TEXT cells. Numeric (right-aligned)
                # cells are NEVER truncated \u2014 a wrong number is worse than
                # honest overflow (issue #102 (b)); _scale_down_col_widths
                # floors numeric columns at their full number width so this
                # normally never overflows. Mirrors the sibling renderers.
                w = col_widths[i]
                if aligns[i] != "right":
                    content = _ellipsize(content, w, unicode_ok)
                padded = _pad_cell(content, w, aligns[i])
                if cfn is not None:
                    padded = cfn(padded)
                parts.append(f" {padded} ")
                parts.append(_dim(V))
            out.append("".join(parts))
        if idx < len(display_rows) - 1:
            out.append(sep)

    out.append(_border_row(BL, T_UP, BR))
    return "\n".join(out)


def _render_claude_session_table(
    sessions: list[ClaudeSessionUsage],
    *,
    title: str = "Claude Token Usage Report - Sessions",
    breakdown: bool = False,
    tz: "ZoneInfo | None" = None,
    compact: bool = False,
) -> str:
    """Render Claude session aggregates matching upstream ccusage session view (11 cols).

    Columns:
      Date | Directory | Session | Models | Input | Cache Create |
      Cache Read | Output | Total Tokens | Cost (USD) | Last Activity

    Structural clone of `_render_codex_session_table` with:
      - ``Reasoning`` column replaced by ``Cache Create`` (sourced from
        ``cache_creation_tokens`` instead of ``reasoning_output_tokens``).
      - ``Session`` cell shows first 8 chars of ``session_id`` (full UUID
        lives in --json).

    ``breakdown`` toggles per-model sub-rows beneath each session row.

    ``compact`` forces the proportional scale-down code path regardless
    of the actual terminal width (Session A ``--compact`` flag; spec
    §7.6.1; Review-A P2-B). Mirrors ``_render_codex_session_table``'s
    ``force_compact`` semantics. Auto-detected width overflow continues
    to trigger the same path.
    """
    color = _supports_color_stdout()
    unicode_ok = _supports_unicode_stdout()

    def _dim(s: str) -> str:  return _style_ansi(s, "90", color)
    def _cyan(s: str) -> str: return _style_ansi(s, "36", color)
    def _yellow(s: str) -> str: return _style_ansi(s, "33", color)
    def _gray(s: str) -> str: return _style_ansi(s, "90", color)

    headers = [
        "Date", "Directory", "Session", "Models",
        "Input", "Cache Create", "Cache Read", "Output",
        "Total Tokens", "Cost (USD)", "Last Activity",
    ]
    aligns = [
        "left", "left", "left", "left",
        "right", "right", "right", "right",
        "right", "right", "left",
    ]
    num_cols = len(headers)

    def _to_display_tz(ts: dt.datetime) -> dt.datetime:
        return ts.astimezone(tz)

    def _date_cell(ts: dt.datetime) -> str:
        local = _to_display_tz(ts)
        return f"{_CODEX_MONTHS[local.month - 1]} {local.day:02d},\n{local.year}"

    def _last_activity_cell(ts: dt.datetime) -> str:
        local = _to_display_tz(ts)
        hour_12 = local.hour % 12
        if hour_12 == 0:
            hour_12 = 12
        ampm = "a.m." if local.hour < 12 else "p.m."
        return f"{local.year}-{local.month:02d}-{local.day:02d}\n{hour_12}:{local.minute:02d}\n{ampm}"

    def _session_cell(session_id: str) -> str:
        if not session_id:
            return ""
        return session_id[:8]

    arrow = "  \u2514\u2500" if unicode_ok else "  |_"

    ROW_DATA, ROW_BREAKDOWN, ROW_FOOTER = "data", "breakdown", "footer"
    raw_rows: list[tuple[list[tuple[str, Any]], str]] = []

    for s in sessions:
        short_models = sorted({_short_model_name(m) for m in s.models})
        models_text = "\n".join(f"- {m}" for m in short_models) if short_models else ""
        # Issue #104: Total Tokens = all four components (input + output +
        # cache), matching daily/monthly + ccusage v20. Read the single
        # source of truth on the aggregate rather than recomputing.
        session_total = s.total_tokens
        data_cells = [
            (_date_cell(s.last_activity), None),
            (s.project_path, None),
            (_session_cell(s.session_id), None),
            (models_text, None),
            (_fmt_num(s.input_tokens), None),
            (_fmt_num(s.cache_creation_tokens), None),
            (_fmt_num(s.cache_read_tokens), None),
            (_fmt_num(s.output_tokens), None),
            (_fmt_num(session_total), None),
            (f"${s.cost_usd:.2f}", None),
            (_last_activity_cell(s.last_activity), None),
        ]
        raw_rows.append((data_cells, ROW_DATA))

        if breakdown:
            for mb in s.model_breakdowns:
                name = _short_model_name(mb["model"])
                mb_input = int(mb["input"])
                mb_cc = int(mb["cache_create"])
                mb_cr = int(mb["cache_read"])
                mb_output = int(mb["output"])
                # Issue #104: per-model Total Tokens sums all four components.
                mb_total = mb_input + mb_output + mb_cc + mb_cr
                mb_cost = float(mb["cost"])
                bd_cells = [
                    (f"{arrow} {name}", _gray),
                    ("", None),
                    ("", None),
                    ("", None),
                    (_fmt_num(mb_input), _gray),
                    (_fmt_num(mb_cc), _gray),
                    (_fmt_num(mb_cr), _gray),
                    (_fmt_num(mb_output), _gray),
                    (_fmt_num(mb_total), _gray),
                    (f"${mb_cost:.2f}", _gray),
                    ("", None),
                ]
                raw_rows.append((bd_cells, ROW_BREAKDOWN))

    tot_input = sum(s.input_tokens for s in sessions)
    tot_cc = sum(s.cache_creation_tokens for s in sessions)
    tot_cr = sum(s.cache_read_tokens for s in sessions)
    tot_output = sum(s.output_tokens for s in sessions)
    # Issue #104: Total Tokens footer sums all four components.
    tot_tokens = sum(s.total_tokens for s in sessions)
    tot_cost = stable_sum(s.cost_usd for s in sessions)
    footer_cells = [
        ("Total", _yellow),
        ("", None), ("", None), ("", None),
        (_fmt_num(tot_input), _yellow),
        (_fmt_num(tot_cc), _yellow),
        (_fmt_num(tot_cr), _yellow),
        (_fmt_num(tot_output), _yellow),
        (_fmt_num(tot_tokens), _yellow),
        (f"${tot_cost:.2f}", _yellow),
        ("", None),
    ]
    raw_rows.append((footer_cells, ROW_FOOTER))

    def _max_line_width(s: str) -> int:
        if not s:
            return 0
        return max(len(line) for line in s.split("\n"))

    content_widths = [len(h) for h in headers]
    for cells, _rt in raw_rows:
        for i, (text, _c) in enumerate(cells):
            content_widths[i] = max(content_widths[i], _max_line_width(text))

    def _wide_width(i: int, content: int) -> int:
        if aligns[i] == "right":
            return max(content + 3, 11)
        if i == 0:
            return max(content + 2, 12)
        if i == 1:
            return max(content + 2, 15)
        return max(content + 2, 12)

    col_widths = [_wide_width(i, content_widths[i]) for i in range(num_cols)]

    try:
        term_width = os.get_terminal_size().columns
    except (OSError, ValueError):
        term_width = int(os.environ.get("COLUMNS", "120"))

    border_overhead = 3 * num_cols + 1
    # Session A (spec \u00a77.6.1; Review-A P2-B): the scale-down branch
    # fires ONLY under explicit ``compact=True``. Pre-Session-A
    # ``_render_claude_session_table`` had no auto-overflow branch
    # (wide-by-default was the existing contract; 6 golden fixtures
    # in tests/fixtures/session/ encode that contract). The
    # Cross-Branch Reviewer flagged the gratuitous auto-detect arm
    # added in fdfee047; this restores the pre-Session-A behavior
    # while preserving the explicit-compact override.
    if compact:
        available = term_width - border_overhead
        # Per-column widest DATA value (excludes the header row), so numeric
        # columns are protected at their number width while header labels may
        # truncate (issue #102). data_cells/footer carry the values; the
        # header is added separately below.
        data_widths = [0] * num_cols
        for cells, _rt in raw_rows:
            for i, (text, _c) in enumerate(cells):
                data_widths[i] = max(data_widths[i], _max_line_width(text))
        col_widths = _scale_down_col_widths(
            col_widths, aligns, data_widths, available, grow_idx=1,
        )

    def _split_cell(text: str) -> list[str]:
        return text.split("\n") if text else [""]

    def _pad_cell(text: str, w: int, align: str) -> str:
        if align == "right":
            return text.rjust(w)
        return text.ljust(w)

    if unicode_ok:
        TL, TR, BL, BR = "\u250c", "\u2510", "\u2514", "\u2518"
        H, V = "\u2500", "\u2502"
        T_DOWN, T_UP, T_LEFT, T_RIGHT, CROSS = "\u252c", "\u2534", "\u2524", "\u251c", "\u253c"
        RTL, RTR, RBL, RBR = "\u256d", "\u256e", "\u2570", "\u256f"
    else:
        TL = TR = BL = BR = "+"
        H, V = "-", "|"
        T_DOWN = T_UP = T_LEFT = T_RIGHT = CROSS = "+"
        RTL = RTR = RBL = RBR = "+"

    def _border_row(left: str, mid: str, right: str) -> str:
        parts = [left]
        for i, w in enumerate(col_widths):
            parts.append(H * (w + 2))
            parts.append(mid if i < num_cols - 1 else right)
        return _dim("".join(parts))

    # Banner — 1-space leading indent + 2-space title padding
    banner_inner_width = max(len(title) + 4, 60)
    left_pad = 2
    right_pad = banner_inner_width - len(title) - left_pad
    indent = " "
    top    = indent + RTL + H * banner_inner_width + RTR
    blank  = indent + V   + " " * banner_inner_width + V
    text_line = indent + V + " " * left_pad + title + " " * right_pad + V
    bottom = indent + RBL + H * banner_inner_width + RBR
    out: list[str] = [_dim(top), _dim(blank), _dim(text_line), _dim(blank), _dim(bottom)]
    out.append("")  # blank line between banner and table

    out.append(_border_row(TL, T_DOWN, TR))

    # Header — labels ellipsize like data cells so a column scaled below
    # its header width stays box-aligned (issue #102 (a)).
    header_cells = [_split_cell(h) for h in headers]
    max_h = max(len(c) for c in header_cells)
    for li in range(max_h):
        parts = [_dim(V)]
        for i, cell in enumerate(header_cells):
            content = cell[li] if li < len(cell) else ""
            content = _ellipsize(content, col_widths[i], unicode_ok)
            parts.append(f" {_cyan(_pad_cell(content, col_widths[i], aligns[i]))} ")
            parts.append(_dim(V))
        out.append("".join(parts))
    out.append(_border_row(T_RIGHT, CROSS, T_LEFT))

    # Data + footer with inter-row separators
    sep = _border_row(T_RIGHT, CROSS, T_LEFT)
    display_rows = list(raw_rows)
    for idx, (cells, rt) in enumerate(display_rows):
        split_cells = [_split_cell(t) for t, _c in cells]
        max_h = max(len(c) for c in split_cells) if split_cells else 1
        for li in range(max_h):
            parts = [_dim(V)]
            for i, (text, cfn) in enumerate(cells):
                content = split_cells[i][li] if li < len(split_cells[i]) else ""
                # Ellipsis-truncate only TEXT cells under --compact. Numeric
                # (right-aligned) cells are NEVER truncated — a wrong number
                # is worse than honest overflow (issue #102 (b)); the column
                # is floored at its full number width so this normally never
                # overflows. Mirrors _render_codex_session_table.
                w = col_widths[i]
                if aligns[i] != "right":
                    content = _ellipsize(content, w, unicode_ok)
                padded = _pad_cell(content, w, aligns[i])
                if cfn is not None:
                    padded = cfn(padded)
                parts.append(f" {padded} ")
                parts.append(_dim(V))
            out.append("".join(parts))
        if idx < len(display_rows) - 1:
            out.append(sep)

    out.append(_border_row(BL, T_UP, BR))
    return "\n".join(out)


def _project_disambiguate_labels(rows: list[dict]) -> dict[int, str]:
    """Return ``{row_index: disambiguated_label}`` for project rows whose
    bare ``display_key`` collides with another row's basename.

    ``_lib_share.disambiguate_basenames`` owns the collision algorithm. This
    adapter identifies the colliding project identities in the row-shaped
    renderer input, deduplicates repeated rows for one canonical bucket, and
    fans the kernel labels back out. Prefer ``key.git_root`` as the kernel
    path when present; fall back to ``key.bucket_path`` for no-git rows.

    Used by:
      - ``_render_project_table`` (terminal table render).
      - ``_build_project_snapshot`` (share artifact table + chart) — without
        this, two same-basename projects collapse to a single anonymous
        ``project-N`` after scrub, losing rank meaning AND uniqueness.

    Rows that do not collide are absent from the returned dict; callers
    fall back to ``key.display_key`` for those.
    """
    identity_to_unique: dict[str, int] = {}
    unique_projects: list[tuple[str, str]] = []
    row_unique_indices: list[int] = []
    display_groups: dict[str, list[int]] = {}

    for row in rows:
        key = row["key"]
        identity = key.bucket_path
        unique_idx = identity_to_unique.get(identity)
        if unique_idx is None:
            unique_idx = len(unique_projects)
            identity_to_unique[identity] = unique_idx
            source_path = key.git_root or key.bucket_path
            unique_projects.append((key.display_key, source_path))
            display_groups.setdefault(key.display_key, []).append(unique_idx)
        row_unique_indices.append(unique_idx)

    colliding_unique = {
        unique_idx
        for unique_indices in display_groups.values()
        if len(unique_indices) > 1
        for unique_idx in unique_indices
    }
    if not colliding_unique:
        return {}

    ordered_unique = sorted(colliding_unique)
    kernel_labels = _lib_share.disambiguate_basenames(
        [unique_projects[unique_idx][1] for unique_idx in ordered_unique]
    )
    labels_by_unique = {
        unique_idx: kernel_labels[kernel_idx]
        for kernel_idx, unique_idx in enumerate(ordered_unique)
    }
    return {
        row_idx: labels_by_unique[unique_idx]
        for row_idx, unique_idx in enumerate(row_unique_indices)
        if unique_idx in labels_by_unique
    }


def _render_project_table(
    rows: list[dict],
    *,
    title: str,
    breakdown: bool = False,
    weeks_missing_snapshot: int = 0,
    weeks_in_range: int = 1,
    no_color: bool = False,
    color: "bool | None" = None,
    compact: bool = False,
    attribution_footer: "list[str] | None" = None,
) -> str:
    """Render project rollup as a ccusage-style ANSI table.

    Columns: Project | Sessions | First Seen | Last Seen | Input |
             Cache Create | Cache Read | Output | Cost (USD) |
             Cost Share | Used % | $/1%

    Parent rows show all columns; breakdown child rows show per-model
    aggregates with blank Sessions/Used%/$/1% cells (those only make
    sense at the project level). Structural clone of
    `_render_claude_session_table` — same two-pass layout (plain cells
    first for width calc, ANSI applied at render time) and same banner /
    border / separator glyphs.
    """
    # Session A (spec §7.3): caller may pass an explicit ``color`` bool
    # to override the auto-detect (so the new bool ``--color`` flag can
    # force ANSI under NO_COLOR=1 env). Legacy ``no_color`` kwarg path
    # is preserved for callers that haven't migrated.
    if color is None:
        color = False if no_color else _supports_color_stdout()
    unicode_ok = _supports_unicode_stdout()

    def _dim(s: str) -> str:  return _style_ansi(s, "90", color)
    def _cyan(s: str) -> str: return _style_ansi(s, "36", color)
    def _gray(s: str) -> str: return _style_ansi(s, "90", color)
    def _green(s: str) -> str: return _style_ansi(s, "32", color)
    def _yellow(s: str) -> str: return _style_ansi(s, "33", color)
    def _red(s: str) -> str: return _style_ansi(s, "31", color)

    headers = [
        "Project", "Sessions", "First Seen", "Last Seen",
        "Input", "Cache Create", "Cache Read", "Output",
        "Cost (USD)", "Cost Share", "Used %", "$/1%",
    ]
    aligns = [
        "left", "right", "left", "left",
        "right", "right", "right", "right",
        "right", "right", "right", "right",
    ]
    num_cols = len(headers)

    if not rows:
        return ""

    def _to_display_tz(ts: dt.datetime) -> dt.datetime:
        # internal fallback: host-local intentional (AM/PM render via attribute access)
        return ts.astimezone()

    def _date_cell(ts: dt.datetime) -> str:
        local = _to_display_tz(ts)
        hour_12 = local.hour % 12
        if hour_12 == 0:
            hour_12 = 12
        ampm = "a.m." if local.hour < 12 else "p.m."
        return f"{local.year}-{local.month:02d}-{local.day:02d}\n{hour_12}:{local.minute:02d}\n{ampm}"

    # Basename-collision disambiguation: hoisted to a module-level helper
    # so the share-snapshot builder can reuse the same logic (without it,
    # two same-basename projects collapse to a single anonymous `project-N`
    # after scrub, breaking both privacy uniqueness AND chart rank meaning).
    augmented = _project_disambiguate_labels(rows)

    def _project_cell(idx: int, r: dict) -> tuple[str, Any]:
        """Return (plain_text, color_fn_or_None) for the Project cell.

        `color_fn_or_None` is applied to the padded cell in Pass 2 so it
        doesn't perturb column-width math.
        """
        k = r["key"]
        if k.is_unknown:
            return ("(unknown)", _gray)
        base = augmented.get(idx, k.display_key)
        if k.is_no_git:
            # Append a dimmed `(no-git)` marker. The dim style is applied
            # to the whole cell at render time; keeping the plain text
            # unified here gives a clean width calc.
            return (f"{base} (no-git)", _gray)
        return (base, None)

    def _used_pct_color(pct: float) -> Any:
        if pct < 10:
            return _green
        if pct < 25:
            return _yellow
        return _red

    def _used_pct_cell(ap: float | None) -> tuple[str, Any]:
        if ap is None:
            return ("\u2014", _gray)  # em-dash for unknown
        base = f"{ap:.1f}%"
        if weeks_in_range > 1:
            # The count of BILLING CYCLES the window covers, surfaced as an
            # `(Ncy)` suffix. It was `(Nwk)`, and a credited week contributes
            # two cycles, so the abbreviation named the wrong unit — the same
            # inconsistency #750 S4 D2 removes from every other surface. `cy`
            # rather than the spelled-out word because the suffix is exactly as
            # wide as before: the cell already truncates to `80.0% (…` at
            # ordinary terminal widths, and a longer token would truncate more
            # often. The summary line below the table spells `cycles` out.
            base = f"{base} ({weeks_in_range}cy)"
        return (base, _used_pct_color(ap))

    def _cost_per_pct_cell(cpp: float | None) -> tuple[str, Any]:
        if cpp is None or cpp <= 0:
            return ("\u2014", _gray)
        return (f"${cpp:.2f}", None)

    # #620 S1 D13 (CLI half): each project's share of the cost of the
    # projects this table lists. That denominator is NOT the quota
    # percentage `Used %` reports, so the two columns are independent and
    # the footer below names this one explicitly — the terminal has no
    # hover, so the disclosure the dashboard makes in a tooltip has to be a
    # rendered line here.
    cost_share_total = stable_sum(float(r["cost_usd"]) for r in rows)

    def _cost_share_cell(cost_usd: float) -> tuple[str, Any]:
        if cost_share_total <= 0:
            return ("\u2014", _gray)
        return (f"{100.0 * float(cost_usd) / cost_share_total:.1f}%", None)

    arrow = "  \u2514\u2500" if unicode_ok else "  |_"

    ROW_DATA, ROW_BREAKDOWN = "data", "breakdown"
    raw_rows: list[tuple[list[tuple[str, Any]], str]] = []

    for idx, r in enumerate(rows):
        proj_text, proj_cfn = _project_cell(idx, r)
        used_text, used_cfn = _used_pct_cell(r.get("attributed_pct"))
        cpp_text, cpp_cfn = _cost_per_pct_cell(r.get("cost_per_pct"))
        data_cells = [
            (proj_text, proj_cfn),
            (str(len(r["sessions"])), None),
            (_date_cell(r["first_seen"]), None),
            (_date_cell(r["last_seen"]), None),
            (_fmt_num(r["input"]), None),
            (_fmt_num(r["cache_write"]), None),
            (_fmt_num(r["cache_read"]), None),
            (_fmt_num(r["output"]), None),
            (f"${r['cost_usd']:.2f}", None),
            _cost_share_cell(r["cost_usd"]),
            (used_text, used_cfn),
            (cpp_text, cpp_cfn),
        ]
        raw_rows.append((data_cells, ROW_DATA))

        if breakdown:
            for model_name, mb in sorted(r["models"].items()):
                short = _short_model_name(model_name)
                bd_cells = [
                    (f"{arrow} {short}", _gray),
                    ("", None),
                    (_date_cell(mb["first_seen"]), _gray),
                    (_date_cell(mb["last_seen"]), _gray),
                    (_fmt_num(mb["input"]), _gray),
                    (_fmt_num(mb["cache_write"]), _gray),
                    (_fmt_num(mb["cache_read"]), _gray),
                    (_fmt_num(mb["output"]), _gray),
                    (f"${mb['cost_usd']:.2f}", _gray),
                    # Cost Share is blank on a model row for the same reason
                    # Used % and $/1% are: a model's share of its project is a
                    # different denominator from the one the column names.
                    ("", None),
                    ("", None),
                    ("", None),
                ]
                raw_rows.append((bd_cells, ROW_BREAKDOWN))

    def _max_line_width(s: str) -> int:
        if not s:
            return 0
        return max(len(line) for line in s.split("\n"))

    content_widths = [len(h) for h in headers]
    for cells, _rt in raw_rows:
        for i, (text, _c) in enumerate(cells):
            content_widths[i] = max(content_widths[i], _max_line_width(text))

    def _wide_width(i: int, content: int) -> int:
        if aligns[i] == "right":
            return max(content + 3, 11)
        if i == 0:
            return max(content + 2, 14)  # Project column
        # Date columns (First Seen / Last Seen)
        return max(content + 2, 12)

    col_widths = [_wide_width(i, content_widths[i]) for i in range(num_cols)]

    try:
        term_width = os.get_terminal_size().columns
    except (OSError, ValueError):
        term_width = int(os.environ.get("COLUMNS", "120"))

    border_overhead = 3 * num_cols + 1
    # Issue #91 (Shape A): the ``compact`` kwarg forces this scale-down
    # branch regardless of terminal width, mirroring ``_render_blocks_table``
    # / ``_render_bucket_table``. Auto-detected width-overflow continues to
    # trigger the same path as before.
    if compact or (sum(col_widths) + border_overhead > term_width):
        available = term_width - border_overhead
        # Per-column widest DATA value (excludes the header row): numeric
        # columns are protected at their number width while header labels may
        # truncate (issue #102 (a) + (b)).
        data_widths = [0] * num_cols
        for cells, _rt in raw_rows:
            for i, (text, _c) in enumerate(cells):
                data_widths[i] = max(data_widths[i], _max_line_width(text))
        col_widths = _scale_down_col_widths(
            col_widths, aligns, data_widths, available, grow_idx=0,
        )

    def _split_cell(text: str) -> list[str]:
        return text.split("\n") if text else [""]

    def _pad_cell(text: str, w: int, align: str) -> str:
        if align == "right":
            return text.rjust(w)
        return text.ljust(w)

    if unicode_ok:
        TL, TR, BL, BR = "\u250c", "\u2510", "\u2514", "\u2518"
        H, V = "\u2500", "\u2502"
        T_DOWN, T_UP, T_LEFT, T_RIGHT, CROSS = "\u252c", "\u2534", "\u2524", "\u251c", "\u253c"
        RTL, RTR, RBL, RBR = "\u256d", "\u256e", "\u2570", "\u256f"
    else:
        TL = TR = BL = BR = "+"
        H, V = "-", "|"
        T_DOWN = T_UP = T_LEFT = T_RIGHT = CROSS = "+"
        RTL = RTR = RBL = RBR = "+"

    def _border_row(left: str, mid: str, right: str) -> str:
        parts = [left]
        for i, w in enumerate(col_widths):
            parts.append(H * (w + 2))
            parts.append(mid if i < num_cols - 1 else right)
        return _dim("".join(parts))

    banner_inner_width = max(len(title) + 4, 60)
    left_pad = 2
    right_pad = banner_inner_width - len(title) - left_pad
    indent = " "
    top    = indent + RTL + H * banner_inner_width + RTR
    blank  = indent + V   + " " * banner_inner_width + V
    text_line = indent + V + " " * left_pad + title + " " * right_pad + V
    bottom = indent + RBL + H * banner_inner_width + RBR
    out: list[str] = [_dim(top), _dim(blank), _dim(text_line), _dim(blank), _dim(bottom)]
    out.append("")

    out.append(_border_row(TL, T_DOWN, TR))

    header_cells = [_split_cell(h) for h in headers]
    max_h = max(len(c) for c in header_cells)
    for li in range(max_h):
        parts = [_dim(V)]
        for i, cell in enumerate(header_cells):
            content = cell[li] if li < len(cell) else ""
            content = _ellipsize(content, col_widths[i], unicode_ok)
            parts.append(f" {_cyan(_pad_cell(content, col_widths[i], aligns[i]))} ")
            parts.append(_dim(V))
        out.append("".join(parts))
    out.append(_border_row(T_RIGHT, CROSS, T_LEFT))

    sep = _border_row(T_RIGHT, CROSS, T_LEFT)
    display_rows = list(raw_rows)
    for idx, (cells, rt) in enumerate(display_rows):
        split_cells = [_split_cell(t) for t, _c in cells]
        max_h = max(len(c) for c in split_cells) if split_cells else 1
        for li in range(max_h):
            parts = [_dim(V)]
            for i, (text, cfn) in enumerate(cells):
                content = split_cells[i][li] if li < len(split_cells[i]) else ""
                # Numeric (right-aligned) cells are never ellipsized \u2014 a
                # wrong number is worse than honest overflow (issue #102 (b));
                # text cells truncate so the column can shrink (a).
                w = col_widths[i]
                if aligns[i] != "right":
                    content = _ellipsize(content, w, unicode_ok)
                padded = _pad_cell(content, w, aligns[i])
                if cfn is not None:
                    padded = cfn(padded)
                parts.append(f" {padded} ")
                parts.append(_dim(V))
            out.append("".join(parts))
        if idx < len(display_rows) - 1:
            out.append(sep)

    out.append(_border_row(BL, T_UP, BR))

    if weeks_missing_snapshot > 0:
        plural = "s" if weeks_missing_snapshot != 1 else ""
        out.append(
            _dim(
                f"Note: Used % unavailable for {weeks_missing_snapshot} "
                f"week{plural} \u2014 no usage snapshots recorded."
            )
        )

    project_plural = "s" if len(rows) != 1 else ""
    out.append(
        _dim(
            f"Cost Share: each project's share of ${cost_share_total:,.2f} "
            f"\u2014 the total cost of the {len(rows)} "
            f"project{project_plural} listed."
        )
    )

    # #661 S2 §5.2. Pre-rendered by the caller, which owns the four
    # quantities and their typed causes; this renderer only places them.
    for line in (attribution_footer or []):
        out.append(_dim(line))

    return "\n".join(out)


def _five_hour_blocks_to_json(
    block_dicts: list[dict],
    since_iso: str | None,
    until_iso: str | None,
    cap: int | None,
    truncated: bool,
    breakdown_axis: str | None,
) -> dict:
    """Build the camelCase JSON envelope for ``cmd_five_hour_blocks``.

    Stable schema; the ``window`` object lets consumers detect default-cap
    truncation. Only one of ``modelBreakdowns`` / ``projectBreakdowns`` is
    present per block (per the requested ``--breakdown`` axis); both are
    omitted when ``--breakdown`` is unset.
    """
    blocks_out = []
    for d in block_dicts:
        crossed = bool(d.get("crossed_seven_day_reset"))
        p_start = d.get("seven_day_pct_at_block_start")
        p_end = d.get("seven_day_pct_at_block_end")
        delta = (
            None if (crossed or p_start is None or p_end is None)
            else round(p_end - p_start, 9)
        )
        pct = d["final_five_hour_percent"]
        cost = d["total_cost_usd"]
        dollar_per_pct = (
            round(cost / pct, 9) if pct >= 0.5 else None
        )
        out = {
            "blockStartAt":            d["block_start_at"],
            "fiveHourWindowKey":       d["five_hour_window_key"],
            "fiveHourResetsAt":        d["five_hour_resets_at"],
            "lastObservedAtUtc":       d["last_observed_at_utc"],
            "status":                  "active" if d["__is_active"] else "closed",
            "finalFiveHourPercent":    round(pct, 1),
            "totalCost":               round(cost, 9),
            "costBasis":               d["__cost_basis"],
            "dollarsPerPercent":       dollar_per_pct,
            "inputTokens":             d["total_input_tokens"],
            "outputTokens":            d["total_output_tokens"],
            "cacheCreationTokens":     d["total_cache_create_tokens"],
            "cacheReadTokens":         d["total_cache_read_tokens"],
            "sevenDayPctAtBlockStart": p_start,
            "sevenDayPctAtBlockEnd":   p_end,
            "sevenDayPctDeltaPp":      delta,
            "crossedSevenDayReset":    crossed,
            # Spec §5.1 — in-place credit events for this 5h block, in
            # ascending effective_reset_at order. Empty list when the
            # block carries no credit detections. Source: ``__credits``
            # side-channel attached by ``cmd_five_hour_blocks`` via
            # ``credits_by_window``.
            "credits":                 d.get("__credits") or [],
        }
        if breakdown_axis == "model":
            out["modelBreakdowns"] = [
                {
                    "modelName":           r["model"],
                    "inputTokens":         r["input_tokens"],
                    "outputTokens":        r["output_tokens"],
                    "cacheCreationTokens": r["cache_create_tokens"],
                    "cacheReadTokens":     r["cache_read_tokens"],
                    "cost":                round(r["cost_usd"], 9),
                    "entryCount":          r["entry_count"],
                }
                for r in d.get("__breakdown_rows", [])
            ]
        elif breakdown_axis == "project":
            out["projectBreakdowns"] = [
                {
                    "projectPath":         r["project_path"],
                    "inputTokens":         r["input_tokens"],
                    "outputTokens":        r["output_tokens"],
                    "cacheCreationTokens": r["cache_create_tokens"],
                    "cacheReadTokens":     r["cache_read_tokens"],
                    "cost":                round(r["cost_usd"], 9),
                    "entryCount":          r["entry_count"],
                }
                for r in d.get("__breakdown_rows", [])
            ]
        blocks_out.append(out)

    return {
        "schemaVersion": 1,
        "window": {
            "since":     since_iso,
            "until":     until_iso,
            "limit":     cap,
            "order":     "desc",
            "count":     len(blocks_out),
            "truncated": truncated,
        },
        "blocks": blocks_out,
    }


def _render_five_hour_blocks_table(
    block_dicts: list[dict], args: argparse.Namespace,
) -> None:
    """Render the human-readable boxed table for ``cmd_five_hour_blocks``.

    7-column layout: Block Start · Status · 5h % · Cost · $/1% · 7d % range
    · Δ7d. Crossed-reset rows are marked with a ``⚡ `` prefix on the Block
    Start cell (mirroring the ``~`` heuristic-anchor convention used by
    ``cctally blocks``). Footer summarizes block count + total cost; the
    ⚡ legend appears when at least one row crossed the weekly reset. A cost
    that stops at the last reading carries ``†``, and a block whose final cost
    is not settled yet reads ``pending`` (#876), each with its own legend line.
    """
    if not block_dicts:
        print("No 5h blocks recorded.")
        return
    headers = ["Block Start", "Status", "5h %", "Cost", "$/1%",
               "7d % range", "Δ7d"]
    aligns = ["left", "left", "right", "right", "right",
              "left", "right"]
    rows: list[list[str]] = []
    total_cost = 0.0
    has_crossed = False
    states = {d["__partial_cost"] for d in block_dicts}
    # An unmarked cost keeps the marker's column, so the digits align.
    unmarked = " " if "cutoff" in states else ""
    for d in block_dicts:
        crossed = bool(d.get("crossed_seven_day_reset"))
        has_crossed = has_crossed or crossed
        p_start = d.get("seven_day_pct_at_block_start")
        p_end = d.get("seven_day_pct_at_block_end")
        delta = (
            None if (crossed or p_start is None or p_end is None)
            else (p_end - p_start)
        )
        pct = d["final_five_hour_percent"]
        cost = d["total_cost_usd"]
        total_cost += cost
        dpp = (cost / pct) if pct >= 0.5 else None

        formatted_start = _format_block_start(d["block_start_at"], args._resolved_tz)
        if crossed:
            formatted_start = f"⚡ {formatted_start}"
        # Spec §5.1 — credit chip suffix. When the block carries one or
        # more in-place credit events (5h credit detection v1.7.x;
        # __credits side-channel set by ``cmd_five_hour_blocks``), append
        # a ⚡-prefixed chip listing the per-credit delta-pp. Multiple
        # credits in the same block concatenate (e.g.
        # `⚡ credited -20pp, -8pp`). The chip text sits AFTER the
        # block-start cell's existing crossed-reset glyph so the two
        # signals visually disambiguate by position (crossed-reset
        # prefix vs. credit suffix). Both use ⚡ — different semantics,
        # different positions.
        credits = d.get("__credits") or []
        if credits:
            deltas = ", ".join(f"{c['deltaPp']:+.0f}pp" for c in credits)
            formatted_start = f"{formatted_start} ⚡ credited {deltas}"
        rows.append([
            formatted_start,
            ("ACTIVE" if d["__is_active"]
             else "pending" if d["__partial_cost"] == "pending"
             else "closed"),
            f"{pct:.1f}%",
            f"${cost:.2f}"
            + ("†" if d["__partial_cost"] == "cutoff" else unmarked),
            ("—" if dpp is None else f"${dpp:.2f}"),
            (
                f"{p_start:.1f}→{p_end:.1f}"
                if p_start is not None and p_end is not None
                else (f"—→{p_end:.1f}" if p_end is not None else "—")
            ),
            ("—" if delta is None else f"{delta:+.1f}"),
        ])
        # Breakdown child rows.
        for child in d.get("__breakdown_rows", []):
            label = (
                child.get("model") if args.breakdown == "model"
                else child.get("project_path")
            )
            rows.append([
                f"  └ {label}",
                "",
                "",
                f"${child['cost_usd']:.2f}{unmarked}",
                "", "", "",
            ])

    print(_boxed_table(headers, rows, aligns, compact=args.compact))
    glyph = " · ⚡ = block crossed weekly reset" if has_crossed else ""
    print(f"\n{len(block_dicts)} blocks · cost: ${total_cost:.2f}{glyph}")
    if "cutoff" in states:
        print("† = cost counted only up to the last usage reading")
    if "pending" in states:
        print("pending = final cost not settled yet")
