"""Antigravity report leaves: `cctally antigravity daily|weekly|monthly|session`.

#1144 S1, spec §6.10 (leaves) and §6.13 (leaf share builder). Glue only:
each command resolves its window like the matching `codex` leaf, reads
`get_antigravity_entries(range_start, range_end)` (an inline sync unless
`--no-sync` or `--offline`), and hands the rows to the pure `_lib_antigravity_report`
kernel. Coverage, completeness and every lane come from that kernel and
`_lib_pricing.price_antigravity_attempt`; nothing here re-derives them.
`weekly` shows quota weeks (#1267): `_cctally_antigravity_weeks` decides who
owns a call, and `--calendar-weeks` takes the path of the other leaves.

Every library is reached at call time; bin/cctally re-exports the four
commands so the parser resolves `c.cmd_antigravity_*`.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import sqlite3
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


def _skip_sync(args) -> bool:
    """Whether the leaf reads what is stored, without the entry sync, the
    quota drain and the look for resets: `--no-sync`, or ccusage's
    `--offline` (#1278)."""
    return bool(getattr(args, "no_sync", False) or getattr(args, "offline", False))


def _open_read(kind, args, range_start, range_end):
    """The open read snapshot, or an exit code after printing the
    unavailable line."""
    import _cctally_antigravity_ingest as ingest
    try:
        return ingest.get_antigravity_entries(
            range_start, range_end, skip_sync=_skip_sync(args))
    except ingest.AntigravityUnavailable:
        eprint(f"{_COMMAND[kind]}: {UNAVAILABLE_MESSAGE}")
        return 3


def _coverage(args, read, range_start, range_end, attempts):
    return _report().antigravity_coverage(
        read.conn_snapshot, read.selection, (range_start, range_end),
        sync=read.sync, offline=_skip_sync(args),
        attempts=attempts, discovery=read.discovery)


def _read(kind, args, range_start, range_end):
    """``(attempts, coverage, conversations)`` read in one snapshot, or an
    exit code after printing the unavailable line. ``--id`` narrows the calls
    first, so the state and the notes are of the sessions it names (#1278)."""
    read = _open_read(kind, args, range_start, range_end)
    if isinstance(read, int):
        return read
    try:
        attempts, wanted = list(read.attempts), getattr(args, "id", None)
        if wanted is not None:  # an explicit '' still filters
            attempts = [a for a in attempts
                        if wanted in (a.native_conversation_id, a.conversation_key)]
        coverage = _coverage(args, read, range_start, range_end, attempts)
        conversations = {}
        if kind == "session":
            conversations = _conversation_meta(
                read.conn_snapshot, {a.conversation_key for a in attempts})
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
                                          tz=None, weeks: "_ShareWeeks | None" = None):
    """The leaf share snapshot (§6.13). ``aggregates`` is ``(rows, totals)``
    from the report kernel; ``period`` is ``(start, end, display_tz, label)``.

    Models outside the known label set become artifact-local ``Model N``;
    sessions are artifact-local ``Session N``; no raw path, response ID,
    native ID or conversation key is carried. Notes carry the applicable
    footer lines (the unpriced line naming its reasons), the U3 line and the
    price-basis line. ``weeks`` makes it one section of the quota weeks."""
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
    if weeks is not None:
        columns += (lib.ColumnSpec(key="used", label="Used %", align="right"),
                    lib.ColumnSpec(key="rate", label="$/1%", align="right"))
    # One alias map for the table and the notes, over every model the
    # artifact counts, so a note never names a model the table hides.
    aliases = lib.artifact_model_labels(
        sorted(totals.models) if weeks is None else weeks.models)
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
        if weeks is not None:
            used, rate = report.quota_cells(*weeks.quota[index - 1])
            cells.update(used=lib.TextCell(used), rate=lib.TextCell(rate))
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
        title=f"Antigravity Token Usage Report - {_KIND_LABEL[kind]}"
              + (f" — {weeks.label}" if weeks is not None and weeks.label else ""),
        subtitle=None,
        period=lib.PeriodSpec(start=start, end=end, display_tz=display_tz, label=label),
        columns=columns,
        rows=tuple(share_rows),
        chart=None,
        totals=totals_out,
        notes=(() if weeks is None else weeks.notes) + report.share_notes(
            coverage, totals, tz=tz, model_label=aliases.get),
        generated_at=end,
        version=c._share_resolve_version(),
        source="antigravity",
        source_label="Antigravity",
        availability=availability,
        availability_reason=("Antigravity accounting is unavailable"
                             if availability == "unavailable" else None),
    )


def _emit_json(kind, rows, totals, coverage, extra=None) -> None:
    import _lib_json_envelope
    payload = {**_report().report_json(kind, rows, totals, coverage), **(extra or {})}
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
        top_n, count = getattr(args, "top_n", None), len(rows)
        if top_n is not None:
            rows, totals = report.top_sessions(rows, top_n)
        snap = build_antigravity_leaf_share_snapshot(
            kind, (rows, totals), coverage, period=period, tz=tz_obj)
        if len(rows) < count:
            snap = dataclasses.replace(snap, title=(
                f"Antigravity Token Usage Report - Top {top_n} "
                f"Session{'s' if top_n > 1 else ''}"))
        _cctally()._share_render_and_emit(snap, args)
        return 0
    if getattr(args, "json", False):
        _emit_json(kind, rows, totals, coverage, _cctally().calendar_basis_fields(
            get_week_start_name(config)) if kind == "weekly" else None)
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
                                              force_compact=compact,
                                              breakdown=bool(getattr(
                                                  args, "breakdown", False))))
        else:
            print(report.render_bucket_table(
                rows, totals, kind=kind, title=title,
                breakdown=bool(getattr(args, "breakdown", False)),
                force_compact=compact))
    print()
    for line in report.footer_lines(coverage, totals, tz=tz_obj):
        print(line)
    return 0


# ── `weekly` by quota week (#1267) ────────────────────────────────────────

_WEEKLY_CALENDAR_ONLY = (
    "antigravity weekly: --calendar-weeks can't be combined with --bucket, "
    "--profile or --account.")
_WEEKLY_CALENDAR_HINT = (
    "antigravity weekly: --calendar-weeks shows calendar weeks, which need no "
    "quota history.")
#: Calls are read from this long before the range, so its first week is whole.
_BEFORE_RANGE = dt.timedelta(days=8)


def _unassigned_text(reason: str) -> str:
    import _cctally_antigravity_weeks as W
    return {
        W.UNIDENTIFIED_MODEL: "no weekly limit names their model",
        W.MULTIPLE_ACCOUNTS: ("more than one Antigravity account is recorded and "
                              "local usage does not name its account"),
        W.PROFILES_WITHOUT_ACCOUNT: ("several profiles without an account are "
                                     "recorded and local usage does not name its "
                                     "profile"),
        W.QUOTA_UNREADABLE: "Antigravity quota could not be read",
    }.get(reason, reason)


def _read_limits(args, *, cut, as_of):
    """``(limits, selection)`` after the drain and the look for resets that the
    quota leaves do, or an exit code when ``--account`` names nothing."""
    import _cctally_antigravity_quota as quota
    import _cctally_antigravity_weeks as W
    import _cctally_core as core
    import _cctally_store_access as store_access
    if not _skip_sync(args):
        quota.cli_drain(core.APP_DIR, wait_s=2.0)
    quota.AR.ensure_evaluated(core.APP_DIR, no_sync=_skip_sync(args))
    account, code = _cctally().resolve_account_filter(args, "antigravity")
    if code is not None:
        return code
    with store_access.command_session("stats") as session:
        limits = W.read_weekly_limits(session.conn, cut=cut, as_of=as_of)
    return limits, (getattr(args, "bucket", None), getattr(args, "profile", None),
                    account)


def _refuse_selection(limits) -> int:
    known = [f"  --bucket {limit.bucket_id}"
             + (f" --profile {limit.profile_key[:12]}" if limit.profile_key else "")
             + (f" --account {limit.account_key}"
                if limits.decorated and limit.account_key else "")
             for limit in limits.limits]
    eprint("antigravity weekly: no Antigravity weekly limit matches the selectors."
           " Known limits:\n" + "\n".join(known))
    return 2


def _run_quota_weeks(args: argparse.Namespace) -> int:
    import _cctally_antigravity_weeks as W
    report = _report()
    # Before the range, whose default end is a later "now": without `--until`
    # the two instants are then one, and the quota is read once.
    as_of = _command_as_of()
    resolved = _resolve(args)
    if isinstance(resolved, int):
        return resolved
    range_start, range_end, tz, tz_name, config = resolved
    cut = min(as_of, range_end)
    try:
        got = _read_limits(args, cut=cut, as_of=as_of)
    except sqlite3.Error as exc:
        eprint(f"antigravity weekly: Antigravity quota could not be read: {exc}")
        eprint(_WEEKLY_CALENDAR_HINT)
        return 3
    if isinstance(got, int):
        return got
    limits, select = got
    if not W.selected_limits(limits, select):
        return _refuse_selection(limits)
    read = _open_read("weekly", args, range_start - _BEFORE_RANGE, cut)
    if isinstance(read, int):
        return read
    try:
        calls = W.WeekCalls(report.measure_attempts(read.attempts))
        weeks = W.build_antigravity_weeks(
            limits, calls, range_start=range_start, tz=tz,
            week_start_idx=WEEKDAY_MAP[get_week_start_name(config)], select=select)

        def coverage_of(start, counted):
            return _coverage(args, read, start, cut, [
                row for pool, indexes in counted for row in calls.rows(pool, indexes)])
        coverage = coverage_of(weeks.counted_from, weeks.counted)
        parts = [coverage_of(one.counted_from, ((one.bucket_id, one.counted),))
                 for one in weeks.limits] if getattr(args, "format", None) else []
    finally:
        read.close()
    shown = () if weeks.empty else weeks.limits
    if getattr(args, "format", None):
        _share_quota_weeks(args, weeks, coverage, list(zip(shown, parts)), tz=tz,
                           tz_name=tz_name, as_of=as_of)
    elif getattr(args, "json", False):
        import _lib_json_envelope
        print(json.dumps(_lib_json_envelope.stamp_schema_version(
            _quota_weeks_json(weeks, shown, coverage, tz=tz, order=args.order, accounts=(
                limits.decorated or select[2] is not None)), version=2), indent=2))
    elif not shown:
        print(report.ABSENT_LINE if coverage.state == "absent"
              else report.LEAF_EMPTY_LINE)
        if coverage.state != "absent":
            _print_footer(coverage, weeks.totals, tz)
    else:
        _print_quota_weeks(args, weeks, coverage, tz=tz)
    return 0


def _print_footer(coverage, totals, tz) -> None:
    print()
    for line in _report().footer_lines(coverage, totals, tz=tz):
        print(line)


def _week_rows(limit, *, tz, order: str) -> list:
    """``(aggregate, percent, rate)`` of each printed row of a section, the
    aggregate named as the row is: weeks in ``order``, usage outside them
    last. Figures that are withheld give an empty aggregate, which every cell
    shows as unknown."""
    import _lib_weekly_periods as weekly
    report = _report()
    labels = weekly.week_start_labels([week.start for week in limit.weeks], tz)
    rows = [(dataclasses.replace(week.figures or report.Aggregate(key=""), key=label),
             week.used_percent, week.rate)
            for week, label in zip(limit.weeks, labels)]
    if order == "desc":
        rows.reverse()
    if limit.outside is not None:
        rows.append((dataclasses.replace(limit.outside, key=report.NO_WEEK), None, None))
    return rows


def _week_notes(limit, *, when) -> "list[str]":
    """What a section's rows do not say, one sentence each."""
    import _cctally_antigravity_weeks as W
    notes = []
    if limit.state == W.NO_HISTORY and not limit.weeks:
        notes.append("No quota history and no usage.")
    elif limit.message:
        notes.append(limit.message)
    for start, reset, _reason, _percent in limit.withheld:
        notes.append(f"Not shown: a quota week {when(start)} → {when(reset)} that can't "
                     "be told apart from another one.")
    if limit.figures_withheld == W.COUNTED_ELSEWHERE:
        notes.append("Local usage is counted in another section, because it does not "
                     "name its profile.")
    reasons = {week.rate_withheld for week in limit.weeks}
    if W.BELOW_ONE_POINT in reasons:
        notes.append("$/1% is blank where less than 1% was used.")
    if W.THIRD_PARTY_PRICING in reasons:
        notes.append("$/1% is blank because third-party calls have no price.")
    return notes


def _amount(agg) -> str:
    """Calls, tokens and cost in one line, without what nothing reported."""
    import _lib_fmt
    parts = [f"{_lib_fmt._fmt_num(agg.calls)} call{'' if agg.calls == 1 else 's'}"]
    if agg.verified_calls:
        parts.append(f"{_lib_fmt._fmt_num(agg.total_tokens)} tokens")
    if agg.priced_calls:
        parts.append(_report().cost_cell(agg))
    return " · ".join(parts)


def _closing_lines(weeks, *, several: bool) -> "list[str]":
    """The usage that no section has, and the total of several sections (K6)."""
    import _cctally_antigravity_weeks as W
    lines = []
    for bucket, reason, agg in weeks.unassigned:
        whose = f"{W._pool_label(bucket)} · " if bucket else ""
        lines.append(f"Not in any section: {whose}{_amount(agg)}, because "
                     f"{_unassigned_text(reason)}.")
    if several:
        lines.append(f"All sections: {_amount(weeks.totals)}")
    return lines


def _print_quota_weeks(args, weeks, coverage, *, tz) -> None:
    from _lib_display_tz import format_display_dt
    report = _report()

    def when(value) -> str:
        return format_display_dt(value, tz, fmt="%b %d %H:%M", suffix=False)
    for line in report.title_banner("Antigravity Token Usage Report - Weekly"):
        print(line)
    for limit in weeks.limits:
        print(f"\n {limit.label}")
        rows = _week_rows(limit, tz=tz, order=args.order)
        if rows:
            print(report.render_bucket_table(
                [agg for agg, _used, _rate in rows],
                limit.totals or report.Aggregate(key="Total"), kind="weekly", title=None,
                breakdown=bool(getattr(args, "breakdown", False)),
                force_compact=bool(getattr(args, "compact", False)),
                quota_columns=[(used, rate) for _agg, used, rate in rows]))
        notes = _week_notes(limit, when=when)
        if not rows and not notes:
            notes = [report.LEAF_EMPTY_LINE]
        for note in notes:
            print(f" {note}")
    closing = _closing_lines(weeks, several=len(weeks.limits) > 1)
    if closing:
        print()
    for line in closing:
        print(f" {line}")
    _print_footer(coverage, weeks.totals, tz)


def _quota_weeks_json(weeks, shown, coverage, *, tz, order: str,
                      accounts: bool) -> dict:
    """Version 2 of the `antigravity weekly` JSON (#1267 §8)."""
    import _cctally_antigravity_quota as quota
    import _cctally_antigravity_weeks as W
    report = _report()
    instant = quota._iso

    def figures(agg) -> dict:
        body = report.aggregate_json(agg or report.Aggregate(key=""), coverage)
        return body if agg is not None else dict.fromkeys(body)
    rows, sections = [], []
    for limit in shown:
        pool = quota.Q.BUCKETS[limit.bucket_id][0]
        rows += [{
            # internal fallback: host-local intentional (tz is None)
            "week": week.start.astimezone(tz).date().isoformat(), "period": "week",
            **figures(week.figures),
            "section": limit.key, "weekStartAt": instant(week.start),
            "weekEndAt": instant(week.end), "resetsAt": instant(week.resets_at),
            "weekSource": week.source, "usedPct": week.used_percent,
            "dollarsPerPercent": week.rate,
            "dollarsPerPercentWithheldReason": week.rate_withheld,
            "figuresWithheldReason": week.figures_withheld,
        } for week in (limit.weeks if order == "asc" else reversed(limit.weeks))]
        sections.append({
            "key": limit.key, "label": limit.label, "state": limit.state,
            "withheldReason": quota.RESETS_PENDING if limit.state == W.PENDING else None,
            "pool": pool, "bucketId": limit.bucket_id, "profileKey": limit.profile_key,
            **({"accountKey": limit.account_key} if accounts else {}),
            "totals": figures(limit.totals),
            "figuresWithheldReason": limit.figures_withheld,
            "outside": figures(limit.outside) if limit.outside else None,
            "withheld": [
                {"startAt": instant(start), "resetsAt": instant(reset), "reason": reason,
                 "usedPercent": percent}
                for start, reset, reason, percent in limit.withheld],
            "otherLimits": [],
        })
    return {
        "status": coverage.status, "weekly": rows, "totals": figures(weeks.totals),
        "coverage": coverage.as_json(), "weekBasis": "reset", "sections": sections,
        "unassigned": [
            {"pool": quota.Q.BUCKETS[bucket][0] if bucket else None, "bucketId": bucket,
             "reason": reason, **figures(agg)}
            for bucket, reason, agg in weeks.unassigned]}


@dataclasses.dataclass(frozen=True)
class _ShareWeeks:
    """What one section of quota weeks adds to a leaf artifact."""
    label: "str | None"
    quota: tuple                 # (percent, rate) per row
    models: "list[str]"          # of the whole document, for one set of aliases
    notes: "tuple[str, ...]"


def share_week_labels(limits) -> "list[str]":
    """What tells sections apart in an artifact: profiles and accounts by
    their position, never by name or key (#1267 S1)."""
    import _cctally_antigravity_weeks as W
    import _lib_accounts

    def position(kind: str, names: list, value) -> "str | None":
        return f"{kind} {names.index(value) + 1}" if len(names) > 1 else None
    profiles = list(dict.fromkeys(x.profile_key for x in limits if x.profile_key))
    accounts = list(dict.fromkeys(
        x.account_key for x in limits
        if x.account_key not in (None, _lib_accounts.UNATTRIBUTED)))
    labels = []
    for limit in limits:
        parts = [W._pool_label(limit.bucket_id)]
        if limit.profile_key:
            parts.append(position("Profile", profiles, limit.profile_key))
        if limit.account_key in accounts:
            parts.append(position("Account", accounts, limit.account_key))
        elif limit.account_key and accounts:
            parts.append("No recorded account")
        labels.append(" · ".join(part for part in parts if part))
    return labels


def _share_quota_weeks(args, weeks, coverage, sections, *, tz, tz_name, as_of) -> None:
    """Each limit as its own section over the real instants it counts (S1, S2)."""
    from _lib_display_tz import format_display_dt, resolve_display_tz_name
    c = _cctally()
    report = _report()
    display_tz = resolve_display_tz_name(tz_name or None)

    def when(value) -> str:
        return format_display_dt(value, tz, fmt="%b %d, %Y %H:%M", suffix=False)

    def period(start) -> tuple:
        start, end = min(start, weeks.cut), weeks.cut
        return start, end, display_tz, (f"{start.astimezone(tz).date().isoformat()} → "
                                        f"{end.astimezone(tz).date().isoformat()}"
                                        f" ({display_tz})")
    if not sections:
        c._share_render_and_emit(build_antigravity_leaf_share_snapshot(
            "weekly", ((), weeks.totals), coverage, period=period(weeks.cut), tz=tz,
            weeks=_ShareWeeks(None, (), [], ())), args)
        return
    several = len(sections) > 1
    snaps = []
    labels = share_week_labels([limit for limit, _coverage in sections])
    for index, (limit, its_coverage) in enumerate(sections):
        rows = _week_rows(limit, tz=tz, order=args.order)
        notes = _week_notes(limit, when=when)
        if index == len(sections) - 1:
            notes += _closing_lines(weeks, several=several)
        snaps.append(build_antigravity_leaf_share_snapshot(
            "weekly", ([agg for agg, _used, _rate in rows],
                       limit.totals or report.Aggregate(key="Total")), its_coverage,
            period=period(min(
                [week.start for week in limit.weeks]
                + ([limit.outside_from] if limit.outside_from else []),
                default=limit.counted_from)), tz=tz,
            weeks=_ShareWeeks(
                labels[index], tuple((used, rate) for _agg, used, rate in rows),
                sorted(weeks.totals.models), tuple(notes))))
    snaps = [dataclasses.replace(snap, generated_at=as_of) for snap in snaps]
    if not several:
        c._share_render_and_emit(snaps[0], args)
        return
    c._share_compose_and_emit(
        snaps, args, title="Antigravity Token Usage Report - Weekly",
        cmd="antigravity-weekly", generated_at=as_of)


def cmd_antigravity_daily(args: argparse.Namespace) -> int:
    """Antigravity usage grouped by display-zone calendar day."""
    return _run("daily", args)


def cmd_antigravity_weekly(args: argparse.Namespace) -> int:
    """Antigravity usage by quota week of both weekly limits (#1267), or by
    calendar week (``--calendar-weeks``)."""
    if not getattr(args, "calendar_weeks", False):
        return _run_quota_weeks(args)
    if any(getattr(args, name, None) is not None
           for name in ("bucket", "profile", "account")):
        eprint(_WEEKLY_CALENDAR_ONLY)
        return 2
    return _run("weekly", args)


def cmd_antigravity_monthly(args: argparse.Namespace) -> int:
    """Antigravity usage grouped by display-zone calendar month."""
    return _run("monthly", args)


def cmd_antigravity_session(args: argparse.Namespace) -> int:
    """Antigravity usage, one row per conversation."""
    return _run("session", args)
