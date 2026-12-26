"""Antigravity report leaves: `cctally antigravity daily|weekly|monthly|session`.

#1144 S1, spec §6.10 (leaves) and §6.13 (leaf share builder). Glue only:
each command resolves its window like the matching `codex` leaf, reads
`get_antigravity_entries(range_start, range_end)` (an inline sync unless
`--offline`), and hands the rows to the pure `_lib_antigravity_report`
kernel. Coverage, completeness and every lane come from that kernel and
`_lib_pricing.price_antigravity_attempt`; nothing here re-derives them.

Every library is reached at call time; bin/cctally re-exports the four
commands so the parser resolves `c.cmd_antigravity_*`.
"""
from __future__ import annotations

import argparse
import json
import sys

from _cctally_core import WEEKDAY_MAP, _command_as_of, eprint, get_week_start_name


#: Q5 (*pending*): an Antigravity read while 059 is not admitted (exit 3).
UNAVAILABLE_MESSAGE = (
    "Antigravity accounting is unavailable until migration"
    " 059_antigravity_accounting is applied (see `cctally db status`).")

_KIND_LABEL = {"daily": "Daily", "weekly": "Weekly", "monthly": "Monthly",
               "session": "Sessions"}
_COMMAND = {kind: f"antigravity {kind}" for kind in _KIND_LABEL}


def _cctally():
    return sys.modules["cctally"]


def _report():
    import _lib_antigravity_report
    return _lib_antigravity_report


def _conversation_meta(conn, keys) -> dict:
    """``{conversation_key: {projectPath, projectLabel, parentSessionId}}``
    from the read snapshot: the §6.5 project (workspace folder through the
    git-root grouping, else the native git root) and the parent edge."""
    import _cctally_antigravity_ingest as ingest
    import _cctally_cache
    out: dict = {}
    resolved: dict = {}
    keys = sorted(k for k in keys if k)
    for chunk in ingest._chunks(keys):
        marks = ",".join("?" * len(chunk))
        for key, folder, git_root, parent in conn.execute(
                "SELECT conversation_key, workspace_folder, git_root,"
                " parent_native_id FROM antigravity_conversations"
                " WHERE conversation_key IN (" + marks + ")", chunk):
            path = label = None
            if folder:
                project = _cctally_cache._resolve_project_key(folder, "git-root", resolved)
                path, label = project.bucket_path, project.display_key
            elif git_root:
                path = label = git_root
            out[key] = {"projectPath": path, "projectLabel": label,
                        "parentSessionId": parent}
    return out


def _resolve(args):
    """``(range_start, range_end, tz_obj, tz_name, config)`` or an exit code."""
    c = _cctally()
    import _cctally_codex
    c._share_validate_args(args)
    config = c.load_config(getattr(args, "config", None))
    tz_obj = c.resolve_display_tz(args, config)
    args._resolved_tz = tz_obj
    tz_name = _cctally_codex._resolve_codex_tz_name(args, config)
    window = c._parse_cli_date_range(args, tz_name=tz_name, now_utc=_command_as_of())
    if isinstance(window, int):
        return window
    return window[0], window[1], tz_obj, tz_name, config


def _read(kind, args, range_start, range_end):
    """``(attempts, coverage, conversations)`` read in one snapshot, or an
    exit code after printing the unavailable line."""
    import _cctally_antigravity_ingest as ingest
    report = _report()
    offline = bool(getattr(args, "offline", False))
    try:
        read = ingest.get_antigravity_entries(range_start, range_end, skip_sync=offline)
    except ingest.AntigravityUnavailable:
        eprint(f"{_COMMAND[kind]}: {UNAVAILABLE_MESSAGE}")
        return 3
    try:
        coverage = report.antigravity_coverage(
            read.conn_snapshot, read.selection, (range_start, range_end),
            sync=read.sync, offline=offline, attempts=read.attempts,
            discovery=read.discovery)
        conversations = {}
        if kind == "session":
            conversations = _conversation_meta(
                read.conn_snapshot, {a.conversation_key for a in read.attempts})
        attempts = list(read.attempts)
    finally:
        read.close()
    return attempts, coverage, conversations


def _period(range_start, range_end, attempts, tz_name) -> tuple:
    """``(start, end, display_tz, label)`` of a leaf artifact: real instants
    (the window, else the earliest counted call through now) and a concrete
    IANA zone (#503 S2 D7)."""
    from _lib_display_tz import resolve_display_tz_name
    report = _report()
    end = range_end or _command_as_of()
    stamps = [a.timestamp_utc for a in attempts if a.timestamp_utc]
    start = range_start or (report._instant(min(stamps)) if stamps else end)
    if end < start:
        start = end
    display_tz = resolve_display_tz_name(tz_name or None)
    return (start, end, display_tz,
            f"{start.date().isoformat()} → {end.date().isoformat()} ({display_tz})")


def build_antigravity_leaf_share_snapshot(kind, aggregates, coverage, *, period=None,
                                          tz=None):
    """The leaf share snapshot (§6.13). ``aggregates`` is ``(rows, totals)``
    from the report kernel; ``period`` is ``(start, end, display_tz, label)``.

    Models outside the known label set become artifact-local ``Model N``;
    sessions are artifact-local ``Session N``; no raw path, response ID,
    native ID or conversation key is carried. Notes carry the applicable
    footer lines (the unpriced line naming its reasons), the U3 line and the
    price-basis line."""
    c = _cctally()
    lib = c._share_load_lib()
    report = _report()
    rows, totals = aggregates
    start, end, display_tz, label = period
    first = {"daily": "Date", "weekly": "Week", "monthly": "Month",
             "session": "Session"}[kind]
    columns = (
        lib.ColumnSpec(key="bucket", label=first, align="left"),
        lib.ColumnSpec(key="models", label="Models", align="left", kind="model"),
        lib.ColumnSpec(key="input", label="Input", align="right"),
        lib.ColumnSpec(key="output", label="Output", align="right"),
        lib.ColumnSpec(key="cache_create", label="Cache Create", align="right"),
        lib.ColumnSpec(key="cache_read", label="Cache Read", align="right"),
        lib.ColumnSpec(key="total", label="Total Tokens", align="right"),
        lib.ColumnSpec(key="cost", label="Cost (USD)", align="right", emphasis=True),
    )
    # One alias map for the table and the notes, over every model the
    # artifact counts, so a note never names a model the table hides.
    aliases = lib.artifact_model_labels(sorted(totals.models))
    share_rows = []
    for index, agg in enumerate(rows, start=1):
        bucket = f"Session {index}" if kind == "session" else agg.key
        models = ", ".join(dict.fromkeys(aliases[m] for m in sorted(agg.models)))
        cells = {
            "bucket": lib.TextCell(bucket),
            "models": lib.TextCell(models),
            "input": lib.TextCell(report.lane_cell(agg, 0)),
            "output": lib.TextCell(report.lane_cell(agg, 1)),
            "cache_create": lib.TextCell(report.lane_cell(agg, 2)),
            "cache_read": lib.TextCell(report.lane_cell(agg, 3)),
            "total": lib.TextCell(report.total_tokens_cell(agg)),
            "cost": lib.TextCell(report.cost_cell(agg)),
        }
        share_rows.append(lib.Row(cells=cells))
    totals_out = (
        lib.Totalled(label="Total Tokens", value=report.total_tokens_cell(totals)),
        lib.Totalled(label="Cost (USD)", value=report.cost_cell(totals)),
    )
    availability = "ok" if rows else "empty"
    if coverage.state == "unavailable":
        availability = "unavailable"
    return lib.ShareSnapshot(
        cmd=_COMMAND[kind].replace(" ", "-"),
        title=f"Antigravity Token Usage Report - {_KIND_LABEL[kind]}",
        subtitle=None,
        period=lib.PeriodSpec(start=start, end=end, display_tz=display_tz, label=label),
        columns=columns,
        rows=tuple(share_rows),
        chart=None,
        totals=totals_out,
        notes=report.share_notes(coverage, totals, tz=tz, model_label=aliases.get),
        generated_at=end,
        version=c._share_resolve_version(),
        source="antigravity",
        source_label="Antigravity",
        availability=availability,
        availability_reason=("Antigravity accounting is unavailable"
                             if availability == "unavailable" else None),
    )


def _emit_json(kind, rows, totals, coverage) -> None:
    import _lib_json_envelope
    payload = _report().report_json(kind, rows, totals, coverage)
    print(json.dumps(_lib_json_envelope.stamp_schema_version(payload), indent=2))


def _run(kind: str, args: argparse.Namespace) -> int:
    report = _report()
    resolved = _resolve(args)
    if isinstance(resolved, int):
        return resolved
    range_start, range_end, tz_obj, tz_name, config = resolved
    got = _read(kind, args, range_start, range_end)
    if isinstance(got, int):
        return got
    attempts, coverage, conversations = got
    measured = report.measure_attempts(attempts)
    if kind == "session":
        rows, totals = report.aggregate_sessions(measured, conversations)
    else:
        week_start_idx = WEEKDAY_MAP[get_week_start_name(config)] if kind == "weekly" else 0
        rows, totals = report.aggregate_buckets(measured, kind, tz_obj, week_start_idx)
    if getattr(args, "order", "asc") == "desc":
        rows = list(reversed(rows))

    if getattr(args, "format", None):
        period = _period(range_start, range_end, attempts, tz_name)
        _cctally()._share_render_and_emit(
            build_antigravity_leaf_share_snapshot(kind, (rows, totals), coverage,
                                                  period=period, tz=tz_obj), args)
        return 0
    if getattr(args, "json", False):
        _emit_json(kind, rows, totals, coverage)
        return 0
    if coverage.state == "absent":
        print(report.ABSENT_LINE)
        return 0
    if not rows:
        print(report.LEAF_EMPTY_LINE)
    else:
        title = f"Antigravity Token Usage Report - {_KIND_LABEL[kind]}"
        compact = bool(getattr(args, "compact", False))
        if kind == "session":
            print(report.render_session_table(rows, totals, title=title, tz=tz_obj,
                                              force_compact=compact))
        else:
            print(report.render_bucket_table(
                rows, totals, kind=kind, title=title,
                breakdown=bool(getattr(args, "breakdown", False)),
                force_compact=compact))
    print()
    for line in report.footer_lines(coverage, totals, tz=tz_obj):
        print(line)
    return 0


def cmd_antigravity_daily(args: argparse.Namespace) -> int:
    """Antigravity usage grouped by display-zone calendar day."""
    return _run("daily", args)


def cmd_antigravity_weekly(args: argparse.Namespace) -> int:
    """Antigravity usage grouped by calendar week (collector.week_start)."""
    return _run("weekly", args)


def cmd_antigravity_monthly(args: argparse.Namespace) -> int:
    """Antigravity usage grouped by display-zone calendar month."""
    return _run("monthly", args)


def cmd_antigravity_session(args: argparse.Namespace) -> int:
    """Antigravity usage, one row per conversation."""
    return _run("session", args)
