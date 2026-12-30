"""`cctally dashboard-perf` — read a running dashboard's tick cost (#583 S1 §3.3).

Reads the loopback diagnostic `/api/debug/backend` and renders the three
things an operator on a slow install needs: the publish period stated
SEPARATELY for the Codex-active and Codex-idle regimes, the tick-cost
breakdown with the ingest and builder halves named, and the dispatch mix. It
also arms and disarms the deep phase trace on the running process, so one
command covers both halves of F38 and neither answer needs a restart.

The command reaches only an IP-literal loopback host, and it is DELIBERATELY
STRICTER than the server about that. `_lib_transcript_access.is_loopback`
treats `localhost` and `::1` as loopback names before it tries to parse an IP
literal, so the endpoint serves `Host: localhost:8789` with 200. This command
still refuses a name: a name is resolved by the operating system, the client
cannot verify that the resolver's answer is this machine, and an unambiguous
target is worth more than the convenience. A hostname that is not a loopback
name is refused by the server too.

It also sends an `Origin` header matching the `Host` it calls, because
`_check_origin_csrf` rejects a request that carries none. Retaining that check
is deliberate — the loopback and anti-rebinding gates do not stop a malicious
page aiming a form POST at `http://127.0.0.1:8789` — and a non-browser client
can set arbitrary headers regardless, so satisfying it costs nothing.

Exit codes follow `docs/cli-contract.md`: 0 for a decoded HTTP 200, 2 for
argument validation including a non-loopback target, and 3 for connection,
HTTP, authentication, timeout or malformed-response failures — "no dashboard
is running" among them.
"""
from __future__ import annotations

import ipaddress
import json
import socket
import sys
import urllib.error
import urllib.request

from _lib_dashboard_json import encode_dashboard_json, encode_dashboard_json_bytes

_TIMEOUT_SECONDS = 5.0
_DIAGNOSTIC_PATH = "/api/debug/backend"
_TRACE_PATH = "/api/debug/backend/trace"
WRITE_IO_PATH = "/api/debug/backend/write-io"

#: The two regimes the period is reported for. `not_observed` is discarded:
#: a tick no build's Codex decision reached says nothing about either cost
#: regime, and folding it into one of them would misreport that regime.
_REPORTED_REGIMES = ("active", "idle")

_REGIME_LABELS = {"active": "Codex-active", "idle": "Codex-idle"}
COMBINED_BACKGROUND_CPU_CEILING = 0.75


def _cctally():
    return sys.modules["cctally"]


class DashboardPerfError(Exception):
    """A staged failure: exit 3. Carries the message the user sees and a
    typed `reason` (`authentication_required`, `refused`, `endpoint_missing`,
    `http_error`, `timeout`, `unreachable`, `malformed_response`) the doctor's
    write-telemetry probe reports."""

    def __init__(self, message: str, *, reason: str = "http_error"):
        super().__init__(message)
        self.reason = reason


def resolve_loopback_target(host: str) -> str:
    """Return `host` when it is an IP-literal loopback address, else raise.

    A hostname is rejected even when it resolves to loopback, because the
    endpoint's own anti-rebinding gate requires an IP-literal `Host`.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError(
            f"--host must be an IP literal such as 127.0.0.1 or ::1 (got "
            f"{host!r}); a hostname is refused by the endpoint's "
            f"anti-rebinding gate"
        ) from None
    if not address.is_loopback:
        raise ValueError(
            f"--host must be a loopback address (got {host!r}); "
            f"dashboard-perf never contacts a LAN address"
        )
    return host


def _authority(host: str, port: int) -> str:
    if ":" in host:                      # an IPv6 literal needs brackets
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _request(host, port, path, *, token, body=None, timeout=_TIMEOUT_SECONDS):
    """One loopback HTTP round trip. Raises DashboardPerfError on any failure."""
    authority = _authority(host, port)
    url = f"http://{authority}{path}"
    data = None
    headers = {"Origin": f"http://{authority}", "Accept": "application/json"}
    if body is not None:
        data = encode_dashboard_json_bytes(body)
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = {401: "authentication required — pass --token",
                  403: "refused by the loopback gate",
                  404: "this dashboard predates dashboard-perf"}.get(
                      exc.code, "unexpected response")
        reason = {401: "authentication_required", 403: "refused",
                  404: "endpoint_missing"}.get(exc.code, "http_error")
        raise DashboardPerfError(
            f"{url} answered HTTP {exc.code}: {detail}", reason=reason) from None
    except urllib.error.URLError as exc:
        timed_out = isinstance(exc.reason, (TimeoutError, socket.timeout))
        raise DashboardPerfError(
            f"cannot reach {url}: {exc.reason}. Is a dashboard running on "
            f"port {port}?",
            reason="timeout" if timed_out else "unreachable") from None
    except (TimeoutError, socket.timeout) as exc:
        raise DashboardPerfError(f"cannot reach {url}: {exc}",
                                 reason="timeout") from None
    except OSError as exc:
        raise DashboardPerfError(f"cannot reach {url}: {exc}",
                                 reason="unreachable") from None
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise DashboardPerfError(
            f"{url} returned a malformed response",
            reason="malformed_response") from None


# ── the per-regime derivation (spec §3.3) ───────────────────────────────────


def summarise_regime_periods(records) -> dict:
    """Partition the ring by `codex_regime` and describe each reported regime.

    Discards `not_observed` and every record whose `period_ns` is null — the
    first publish of a process has no predecessor, so it measures no period.

    Reports the MEDIAN rather than the mean, because one startup or recovery
    outlier otherwise dominates a 64-sample window; the observed range is
    reported beside it so the outlier is still visible.
    """
    # Imported HERE, not at module scope. `bin/cctally` re-exports this
    # module eagerly, so a top-level import is paid by `statusline` on every
    # Claude Code prompt and by `hook-tick` on every tool batch — measured at
    # about 2.6 ms on `cctally --version` — for one `median` call in a command
    # neither of them runs. The other importers in this tree
    # (`_cctally_forecast.py`, `_lib_cache_report.py`) do the same.
    import statistics

    buckets = {regime: [] for regime in _REPORTED_REGIMES}
    for record in records or ():
        regime = record.get("codex_regime")
        period = record.get("period_ns")
        if regime in buckets and period is not None:
            buckets[regime].append(int(period))
    summary = {}
    for regime, samples in buckets.items():
        if not samples:
            summary[regime] = {"samples": 0, "median_ns": None,
                               "min_ns": None, "max_ns": None}
            continue
        summary[regime] = {
            "samples": len(samples),
            "median_ns": int(statistics.median(samples)),
            "min_ns": min(samples),
            "max_ns": max(samples),
        }
    return summary


def summarise_all_periods(records) -> dict:
    """The publish period over EVERY tick, whatever its Codex regime.

    The two regime rows refine this; they do not gate it. A dispatch-`idle`
    tick returns before `_tui_build_source_bundle`, so no build reaches the
    Codex decision and the tick is stamped `not_observed`, which the regime
    partition discards — correctly, because a tick that observed no decision
    says nothing about either cost regime. On a mostly-idle install that left
    the flagship figure reading `no samples yet` on both rows while every
    record after the first carried a correct `period_ns`, so the operator
    learned nothing about an install whose period was perfectly well measured.
    """
    samples = [int(r["period_ns"]) for r in records or ()
               if r.get("period_ns") is not None]
    if not samples:
        return {"samples": 0, "median_ns": None, "min_ns": None,
                "max_ns": None}
    import statistics

    return {
        "samples": len(samples),
        "median_ns": int(statistics.median(samples)),
        "min_ns": min(samples),
        "max_ns": max(samples),
    }


def _seconds(ns) -> str:
    return "—" if ns is None else f"{ns / 1_000_000_000:.2f}s"


def _millis(ns) -> str:
    return "—" if ns is None else f"{ns / 1_000_000:.0f}ms"


def _mean_or_none(values):
    return int(sum(values) / len(values)) if values else None


def _record_cpu_ns(row) -> int:
    """A record's charged thread CPU: its own ``cpu_ns`` plus any catch-up
    step it carries (#862 F1.4, ``catch_up_cpu_ns``; absent on conversation
    passes and on an older dashboard, so it reads as zero)."""
    return int(row.get("cpu_ns") or 0) + int(row.get("catch_up_cpu_ns") or 0)


def _cpu_duty(rows):
    paired = [
        (_record_cpu_ns(row), int(row["period_ns"]))
        for row in rows or ()
        if row.get("cpu_ns") is not None
        and row.get("period_ns") is not None
        and int(row["period_ns"]) > 0
    ]
    if not paired:
        return None
    return sum(cpu for cpu, _period in paired) / sum(
        period for _cpu, period in paired)


def summarise_combined_background_duty(tick: dict) -> dict:
    """Conservative sum of each loop's same-span one-core duty."""
    main = _cpu_duty(tick.get("records") or ())
    conversations = _cpu_duty(tick.get("conversation_sync") or ())
    combined = None if main is None or conversations is None else (
        main + conversations)
    return {
        "main": main,
        "conversation": conversations,
        "combined": combined,
        "ceiling": COMBINED_BACKGROUND_CPU_CEILING,
        "withinCeiling": None if combined is None else (
            combined <= COMBINED_BACKGROUND_CPU_CEILING),
    }


def _median(values):
    import statistics

    return int(statistics.median(values))


def _render_conversation_sync(tick: dict) -> list:
    """The second work loop's cost, beside the first's (#583 S4 / F5).

    The share is `sum(cpu_ns) / sum(period_ns)` over the passes that carry a
    forward period — a same-process ratio, so it is a measurement rather than a
    machine-speed assertion. `period_ns` is `start[i+1] - start[i]`, so the
    NEWEST retained pass has none: its successor has not started yet. That pass
    contributes to neither sum, which is what keeps numerator and denominator
    spanning the same window. Over the passes that do pair, the periods
    telescope to `start[last] - start[first]` and each pass's CPU falls inside
    its own period, so the ratio is the loop's true duty over that span.

    Rows are read defensively. A running dashboard older or newer than this
    reader can publish a different field set, and a diagnostic must degrade
    rather than take itself down. A period of zero or less is dropped together
    with its CPU: it cannot be a real interval, and a negative one would
    subtract from the denominator.
    """
    rows = tick.get("conversation_sync") or []
    lines = ["", "Conversation sync loop"]
    if not rows:
        # The same literal the regime rows use. A loop with no samples must
        # never render as a zero, which cannot be told apart from a measured
        # idle loop. Under `--no-sync` the thread never starts, so this is that
        # mode's correct and permanent reading.
        lines.append(f"  {'passes':<14} no samples yet")
        return lines
    durations = [int(r.get("duration_ns") or 0) for r in rows]
    cpus = [int(r.get("cpu_ns") or 0) for r in rows]
    paired = []
    for record in rows:
        cpu = record.get("cpu_ns")
        period = record.get("period_ns")
        if cpu is None or period is None or int(period) <= 0:
            continue
        paired.append((int(cpu), int(period)))
    lines.append(
        f"  {'wall':<14} mean {_millis(_mean_or_none(durations))} "
        f"over {len(rows)} pass(es)")
    lines.append(f"  {'thread cpu':<14} mean {_millis(_mean_or_none(cpus))}")
    if paired:
        periods = [p for _, p in paired]
        lines.append(
            f"  {'period':<14} median {_seconds(_median(periods))} "
            f"(range {_seconds(min(periods))}–{_seconds(max(periods))})")
        share = sum(c for c, _ in paired) / sum(periods)
        lines.append(f"  {'cpu share':<14} {share * 100:.1f}% of one core")
    else:
        lines.append(f"  {'period':<14} no samples yet")
    statuses: dict = {}
    for record in rows:
        raw = record.get("status")
        # A row with no status is malformed, not an outcome named `None`.
        key = raw if isinstance(raw, str) and raw else "malformed"
        statuses[key] = statuses.get(key, 0) + 1
    detail = " · ".join(f"{k} {v}" for k, v in sorted(statuses.items()))
    lines.append(f"  {'status':<14} {detail}")
    for provider in ("claude", "codex"):
        modes: dict = {}
        files = 0
        for record in rows:
            mode = record.get(f"{provider}_mode") or "not_observed"
            modes[mode] = modes.get(mode, 0) + 1
            files += max(0, int(record.get(f"{provider}_files") or 0))
        mode_detail = " · ".join(
            f"{mode} {count}" for mode, count in sorted(modes.items()))
        lines.append(
            f"  {provider:<14} {mode_detail} · files {files}")
    return lines


def _antigravity_ingest_line(ingest) -> "str | None":
    """What the Antigravity reader did and cost (#1146 §6.10): one line, and
    none for a server that has no such reader."""
    if not isinstance(ingest, dict):
        return None
    cpu = (float(ingest.get("sweepCpuSeconds") or 0)
           + float(ingest.get("childCpuSeconds") or 0))
    return (f"Antigravity    sweeps {ingest.get('sweeps', 0)} · "
            f"probes {ingest.get('probeStarts', 0)} · "
            f"syncs {ingest.get('syncStarts', 0)} · "
            f"writes {ingest.get('writeTransactions', 0)} · "
            f"cpu {cpu:.1f} s · last {ingest.get('lastOutcome') or 'none'}"
            f"{' · pending' if ingest.get('pending') else ''}")


def render_dashboard_perf(payload: dict, *, display_tz=None) -> str:
    """The human report. Pure — takes the decoded diagnostic, returns text."""
    tick = payload.get("tick") or {}
    tracing = payload.get("tracing") or {}
    records = tick.get("records") or []
    lines = ["cctally dashboard-perf", ""]

    lines.append("Publish period")
    overall = summarise_all_periods(records)
    if overall["samples"] == 0:
        lines.append(f"  {'all ticks':<14} no samples yet (0 of "
                     f"{len(records)} retained ticks qualify)")
    else:
        lines.append(
            f"  {'all ticks':<14} median {_seconds(overall['median_ns'])} "
            f"over {overall['samples']} sample(s), "
            f"range {_seconds(overall['min_ns'])}–"
            f"{_seconds(overall['max_ns'])}")
    summary = summarise_regime_periods(records)
    for regime in _REPORTED_REGIMES:
        stats = summary[regime]
        label = _REGIME_LABELS[regime]
        if stats["samples"] == 0:
            # Stated, never inferred. A zero or a dash cannot distinguish
            # "measured and fast" from "not measured", and telling those two
            # apart is the whole point of this surface.
            lines.append(f"  {label:<14} no samples yet (0 of {len(records)} "
                         f"retained ticks qualify)")
            continue
        lines.append(
            f"  {label:<14} median {_seconds(stats['median_ns'])} "
            f"over {stats['samples']} sample(s), "
            f"range {_seconds(stats['min_ns'])}–{_seconds(stats['max_ns'])}")
    lines.append("")

    lines.append("Tick cost (exclusive halves; the remainder is orchestration)")
    if records:
        ingest = [r["ingest_ns"] for r in records if r.get("ingest_ran")]
        builder = [r.get("builder_ns", 0) for r in records]
        duration = [r.get("duration_ns", 0) for r in records]
        lines.append(
            f"  ingest         mean {_millis(_mean_or_none(ingest))} "
            f"over {len(ingest)} tick(s) that ingested")
        lines.append(
            f"  builder        mean {_millis(_mean_or_none(builder))} "
            f"over {len(builder)} tick(s)")
        lines.append(
            f"  whole tick     mean {_millis(_mean_or_none(duration))}")
        cpu = [int(r.get("cpu_ns") or 0) for r in records]
        lines.append(
            f"  thread cpu     mean {_millis(_mean_or_none(cpu))}")
        paired_cpu = [
            (_record_cpu_ns(r), int(r["period_ns"]))
            for r in records
            if r.get("cpu_ns") is not None
            and r.get("period_ns") is not None
            and int(r["period_ns"]) > 0
        ]
        if paired_cpu:
            duty = sum(value for value, _period in paired_cpu) / sum(
                period for _value, period in paired_cpu
            )
            lines.append(f"  cpu duty       {duty * 100:.1f}% of one core")
        else:
            lines.append("  cpu duty       no samples yet")
        # #583 S5 §2.4: the cache.db read pin, measured at its own BEGIN and
        # ROLLBACK boundaries. Reported separately from `builder` because it
        # is a SUBSET of builder time rather than a third exclusive half, and
        # `.get(..., 0)` keeps an older record without the field readable.
        pin = [r.get("cache_pin_ns", 0) or 0 for r in records]
        lines.append(
            f"  cache pin      mean {_millis(_mean_or_none(pin))} "
            f"held inside builder")
        newest = records[-1]
        lines.append(
            f"  newest tick    seq {newest.get('seq')} "
            f"{newest.get('dispatch')}/{newest.get('codex_regime')}"
            f"{'/cold' if newest.get('cold') else '/warm'} "
            f"ingest {_millis(newest.get('ingest_ns'))} "
            f"builder {_millis(newest.get('builder_ns'))} "
            f"cpu {_millis(newest.get('cpu_ns'))} "
            f"pin {_millis(newest.get('cache_pin_ns', 0) or 0)} "
            f"total {_millis(newest.get('duration_ns'))}")
    else:
        lines.append("  no ticks recorded yet")
    standalone = tick.get("standalone")
    if standalone:
        lines.append(
            f"  standalone     builder {_millis(standalone.get('builder_ns'))} "
            f"total {_millis(standalone.get('duration_ns'))} "
            f"(the last build made outside a refresh tick)")
    lines.extend(_render_conversation_sync(tick))
    combined = summarise_combined_background_duty(tick)
    lines.extend(["", "Combined background work"])
    if combined["combined"] is None:
        lines.append("  duty           not jointly sampled")
    else:
        verdict = "within" if combined["withinCeiling"] else "over"
        lines.append(
            f"  duty           {combined['combined'] * 100:.1f}% of one core · "
            f"ceiling {combined['ceiling'] * 100:.1f}% · {verdict}")
    lines.append("")
    antigravity = _antigravity_ingest_line(payload.get("antigravity_ingest"))
    if antigravity is not None:
        lines.extend([antigravity, ""])
    write_rows = render_write_io_rows(
        payload.get("writeIo"), records[-1] if records else None,
        display_tz=display_tz)
    if write_rows:
        lines.extend(write_rows)
        lines.append("")

    counts = tick.get("dispatch_counts") or {}
    lines.append(
        f"Dispatch mix   full {counts.get('full', 0)} · "
        f"idle {counts.get('idle', 0)} · degraded {counts.get('degraded', 0)} "
        f"(of {tick.get('tick_seq', 0)} completed ticks)")

    failures = tick.get("cache_open_failures") or {}
    if any(failures.values()):
        detail = " · ".join(f"{k} {v}" for k, v in sorted(failures.items()))
        lines.append(f"Group A cache-open failures   {detail}")
        lines.append("  These are silent: each one falls back to the wide "
                     "from-scratch fetch with byte-identical output.")
    else:
        lines.append("Group A cache-open failures   none")

    memory = payload.get("memory") or {}
    if memory:
        lines.append("")
        lines.append("Retained process memory")
        lines.append(
            "  owned          "
            f"{int(memory.get('ownerEstimatedBytes', 0)) / 1048576:.1f} MiB "
            f"of {int(memory.get('ownerCeilingBytes', 0)) / 1048576:.1f} MiB")
        lines.append(
            "  process cap    "
            f"{int(memory.get('processCeilingBytes', 0)) / 1048576:.0f} MiB")
        for name, row in sorted((memory.get("owners") or {}).items()):
            lines.append(
                f"  {name:<22} "
                f"{int(row.get('estimatedBytes', 0)) / 1048576:.1f}/"
                f"{int(row.get('maxBytes', 0)) / 1048576:.1f} MiB · "
                f"entries {int(row.get('entryCount', 0))}")

    applied = tracing.get("applied")
    requested = tracing.get("requested")
    applies_at = tracing.get("applies_at", "none")
    state = "on" if applied else "off"
    lines.append(f"Phase trace    applied {state} · requested "
                 f"{'on' if requested else 'off'} · applies_at {applies_at}")
    if payload.get("phases") is not None:
        # `generated_at` IS the stored tree's instant, from the same slot the
        # tree comes from — which is what makes a stale tree readable as stale
        # rather than as the last tick.
        lines.append(f"  a stored phase tree is available, generated at "
                     f"{payload.get('generated_at')}")
    else:
        lines.append("  no phase tree stored — arm one with "
                     "`cctally dashboard-perf --trace on`")
    if payload.get("ingest_phases") is not None:
        ingest = payload["ingest_phases"]
        lines.append(
            f"  ingest tree {ingest.get('elapsed_ms', 0):.1f}ms, generated at "
            f"{payload.get('ingest_generated_at')}"
        )
    return "\n".join(lines) + "\n"


# ── process disk writes (#901 spec §5.5, §5.7) ─────────────────────────────


def _reason_words(reason) -> str:
    return str(reason or "unavailable").replace("_", " ")


def render_write_io_rows(write_io, newest_tick=None, *,
                         display_tz=None) -> list:
    """The §5.7 rows, in the approved wording. Pure; an older dashboard that
    publishes no `writeIo` renders no rows rather than a guess.

    ``display_tz`` is the resolved ``display.tz`` (``resolve_display_tz``:
    a zone, or None for host-local). The excluded deletion's "at HH:MM" is
    rendered in it (#901 Amendment 19 PR-12); the maintenance window's
    "since 09:00 UTC" names its zone and stays UTC, as §5.7 states it."""
    import _lib_write_budget as wb

    if not isinstance(write_io, dict):
        return []
    lines = []
    budget = write_io.get("budget") or {}
    if write_io.get("status") != "ok":
        lines.append(
            f"Disk writes  unavailable ({_reason_words(write_io.get('reason'))})")
    elif write_io.get("bytesPerMinute") is None:
        # PR-8: the statistic's own reason; only warming up is "no samples".
        reason = (budget.get("reasons") or ["warming_up"])[0]
        lines.append(f"Disk writes  {wb.statistic_reason_phrase(reason)}")
    else:
        lines.append(
            f"Disk writes (process)  {wb.format_mib(write_io['bytesPerMinute'])}"
            f"/min over {wb.format_window_ms(write_io.get('windowSeconds') or 0)}")
    mean = write_io.get("meanBytesPerTick")
    publications = write_io.get("tickCount") or 0
    if wb.SYNC_DISABLED in (budget.get("reasons") or ()):
        # #938: ten publications would not produce a mean in this mode.
        lines.append("Per publication  "
                     f"{wb.statistic_reason_phrase(wb.SYNC_DISABLED)}")
    elif mean is None or publications < wb.MIN_PUBLICATIONS:
        lines.append(
            f"Per publication  no samples yet (needs {wb.MIN_PUBLICATIONS} "
            "publications)")
    else:
        lines.append(f"Per publication  {wb.format_mib(mean)} (mean, "
                     f"{publications} publications)")
    if newest_tick is None:
        lines.append("Newest tick  no samples yet")
    elif newest_tick.get("process_write_bytes") is None:
        lines.append("Newest tick  unavailable "
                     f"({_reason_words(newest_tick.get('write_status'))})")
    else:
        lines.append(
            f"Newest tick  {wb.format_mib(newest_tick['process_write_bytes'])}")
    if budget:
        lines.append(
            f"Write budget  {budget.get('verdict')} (limits "
            f"{wb.format_mib(budget.get('bytesPerMinuteLimit') or 0)}/min, "
            f"{wb.format_mib(budget.get('meanBytesPerTickLimit') or 0)} per "
            "publication)")
    excluded = write_io.get("excludedDeletions") or {}
    operations = int(excluded.get("operations") or 0)
    if operations == 0:
        lines.append("Excluded deletions  none")
    else:
        rows = int(excluded.get("rows") or 0)
        written = int(excluded.get("bytes") or 0)
        per_row = (f" ({wb.format_kib(written / rows)}/row)" if rows else "")
        at = excluded.get("lastEndedAt")
        when = ""
        if isinstance(at, str):
            from _lib_display_tz import format_display_dt

            when = " at " + format_display_dt(
                at, display_tz, fmt="%H:%M", suffix=False)
        noun = "conversation" if operations == 1 else "conversations"
        lines.append(
            f"Excluded deletions  {operations} {noun}, {rows:,} rows, "
            f"{wb.format_mib(written)}{per_row}{when}")
    maintenance = write_io.get("maintenance")
    if not isinstance(maintenance, dict):
        lines.append("Maintenance charged  no ledger yet")
    else:
        import datetime as _dt

        start = _dt.datetime.fromisoformat(
            maintenance["windowStart"].replace("Z", "+00:00"))
        end = _dt.datetime.fromisoformat(
            maintenance["windowEnd"].replace("Z", "+00:00"))
        lines.append(
            f"Maintenance charged  {wb.format_size(maintenance['chargedBytes'])} "
            f"over {wb.format_window_hm(maintenance['windowMinutes'])} "
            f"(since {wb.format_since(start, end)}); allowance "
            f"{wb.format_size(maintenance['allowanceBytes'])} incl. largest "
            f"{wb.format_size(maintenance['largestChargeBytes'])}")
    return lines


# ── the command ─────────────────────────────────────────────────────────────


def cmd_dashboard_perf(args) -> int:
    c = _cctally()
    as_json = bool(getattr(args, "json", False))
    try:
        host = resolve_loopback_target(getattr(args, "host", None)
                                       or "127.0.0.1")
    except ValueError as exc:
        print(f"dashboard-perf: {exc}", file=sys.stderr)
        return 2
    port = c._resolve_dashboard_port(getattr(args, "port", None))
    if not isinstance(port, int) or not 1 <= port <= 65535:
        # Argument validation, so exit 2. Left unchecked, a nonsensical port
        # failed at connect time and reported itself as a transport failure,
        # which `docs/cli-contract.md` reserves for a real one.
        print(f"dashboard-perf: --port must be between 1 and 65535 (got "
              f"{getattr(args, 'port', None)!r})", file=sys.stderr)
        return 2

    token = getattr(args, "token", None)
    trace = getattr(args, "trace", None)
    try:
        trace_result = None
        if trace is not None:
            trace_result = _request(
                host, port, _TRACE_PATH, token=token,
                body={"enabled": trace == "on"},
            )
        payload = _request(host, port, _DIAGNOSTIC_PATH, token=token)
    except DashboardPerfError as exc:
        if as_json:
            print(encode_dashboard_json(c.stamp_schema_version(
                {"status": "error", "error": str(exc), "diagnostic": None})))
        else:
            print(f"dashboard-perf: {exc}", file=sys.stderr)
        return 3

    if as_json:
        # `diagnostic` passes the server payload through VERBATIM and stays
        # explicitly opaque, consistent with what `bin/_lib_perf.py` promises
        # about phase names. The stamped wrapper is the stable part.
        print(encode_dashboard_json(c.stamp_schema_version(
            {"status": "ok", "diagnostic": payload})))
        return 0

    if trace_result is not None:
        print(f"dashboard-perf: trace {trace} requested "
              f"(requested={trace_result.get('requested')}, "
              f"applied={trace_result.get('applied')}, "
              f"applies_at={trace_result.get('applies_at')})")
    sys.stdout.write(render_dashboard_perf(
        payload, display_tz=c.resolve_display_tz(args, c.load_config())))
    return 0
