#!/usr/bin/env python3
"""Production-shaped dashboard memory/background-work soak (#684).

The harness owns an isolated benchmark root, launches the real dashboard with
both providers active, samples process RSS/CPU and the loopback diagnostic,
stresses reconnect/privacy/reader/diagnosis paths, performs source add/remove
and cache-rebuild invalidations, and verifies clean shutdown.  Its JSON receipt
is deliberately suitable for identical before/after runs from two checkouts.

Browser heap/DOM/listener ownership is the sibling Playwright receipt:
``dashboard/web/e2e/memory-soak.spec.ts``.  Set
``CCTALLY_BROWSER_SOAK_CYCLES=120`` for a long browser pass.
"""
from __future__ import annotations

import argparse
import ast
import collections
import concurrent.futures
import contextlib
import ctypes
import dataclasses
import datetime as dt
import errno
import fcntl
import fractions
import functools
import hashlib
import http.client
import importlib
import importlib.machinery
import importlib.util
import io
import json
import locale
import math
import os
import pathlib
import platform
import plistlib
import pwd
import re
import select
import selectors
import secrets
import shlex
import shutil
import signal
import socket
import sqlite3
import stat
import statistics
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import urllib.parse

REPO = pathlib.Path(__file__).resolve().parent.parent
BIN = REPO / "bin" / "cctally"
# #862 I8d H2: the invoking environment, captured before any regime replaces
# os.environ with a fixture env whose HOME is the probe's home.
_INVOKING_ENV = dict(os.environ)
FIXTURE_BUILDER = REPO / "bin" / "build-bench-fixtures.py"
PROCESS_CEILING_BYTES = 1536 * 1024 * 1024
RSS_SLOPE_CEILING_BYTES_PER_SECOND = 4 * 1024 * 1024 / 60
COMBINED_CPU_DUTY_CEILING = 0.25
API_P95_CEILING_MS = 3000
THREAD_COUNT_CEILING = 64
DISK_IO_OPS_PER_SECOND_CEILING = 500
# Counts I/O operations, not bytes: it passed through the #901 defect, so it is kept as a separate, non-discriminating gate; byte volume is the write-budget leg's.
PROCESS_CPU_PERCENT_CEILING = 50.0
IDLE_CPU_PERCENT_CEILING = 5.0
IDLE_READINESS_TIMEOUT_SECONDS = 3 * 60 * 60
# #888 S1 §4.13 (Q5): the R20 setup bound. #862 F3.7 measured the smallest
# admissible stated bound at 14,429–14,443 s, which the old 14,400 s refused.
RETENTION_PREPASS_TIMEOUT_SECONDS = 18_000
# Setup bound for one `cctally db vacuum --db conversations` of a copied store.
# Measured 368 s for the 23.1 GB full-size copy on 2026-09-25 (#857 Task B);
# the bound sits outside every measured interval.
RECLAIM_COMPACTION_TIMEOUT_SECONDS = 60 * 60
# Setup bound for a restarted dashboard to clear the product's stale reclaim
# record after a compaction; its first conversation pass does that.
RECLAIM_SETTLE_TIMEOUT_SECONDS = 30 * 60
# Setup bound for one foreground `cctally db rebuild --db stats` that brings a
# copied older-epoch stats index to the candidate's epoch before normalization.
# Measured 531 s on the full-size copy on 2026-09-25 (#857
# Task B); the bound sits outside every measured interval.
STATS_INDEX_REBUILD_TIMEOUT_SECONDS = 60 * 60
# Setup bound for an active regime's live dashboard to publish its first warm
# tick after the cold startup build and the cooldown that build earns (#313).
# Measured about 43 s on the full-size source on 2026-09-26 (#857 Task B); the
# bound sits outside every measured interval.
ACTIVE_WARM_ADMISSION_TIMEOUT_SECONDS = 10 * 60
# The pre-#901 binary's next-cycle escalation threshold. #901 retired it as a
# trigger; the harness keeps it only to read a LEGACY reclaim record that a
# baseline binary wrote (the pre-epic baseline arms).
LEGACY_RECLAIM_ESCALATION_BYTES = 256 * 1024 * 1024
# #901 §5.4 paced reclaim. Pinned copies of the product policy, kept equal by
# ``test_dashboard_soak_reclaim_policy_matches_the_product``.
RETENTION_RECLAIM_START_BYTES = 2 * 1024 ** 3
RETENTION_RECLAIM_START_RATIO = 0.20
RETENTION_RECLAIM_STOP_BYTES = 1024 ** 3
RETENTION_RECLAIM_STOP_RATIO = 0.10
RETENTION_POLICY_VERSION = 1
PUBLISH_P95_CEILING_MS = 10_000.0
CONVERSATION_P95_CEILING_MS = 10_000.0
PUBLICATION_GAP_CEILING_MS = 15_000.0
FULL_BUILD_P50_CEILING_MS = 5_000.0
FULL_BUILD_P95_CEILING_MS = 10_000.0
OWNER_TOTAL_CEILING_BYTES = 768 * 1024 * 1024
FRESHNESS_CEILING_MS = 10_000.0
QUIET_MIN_SECONDS = 150.0  # longer than the production 120s frontier expiry
QUIET_MIN_SAMPLES = 6
MIN_PRODUCTION_CONVERSATION_BYTES = 2 * 1024 * 1024 * 1024
PRE_EPIC_BASELINE = "2eb71fe3305fa91f2936a14fa935212283d72962"
REQUIRED_REGIMES = (
    "idle", "claudeActive", "codexActive", "bothActive",
    "missingHook", "ineffectiveHook", "mutationRace", "pricingSkew",
    "degradedConversation", "requestOverload", "sustained",
)
# `sustained` is #862 §9.1's R22 scenario beside the unchanged bothActive.
FULL_SIZE_REGIMES = ("idle", "bothActive", "sustained")
SMALL_FIXTURE_REGIMES = (
    "claudeActive", "codexActive", "missingHook", "ineffectiveHook",
    "mutationRace", "pricingSkew", "degradedConversation", "requestOverload",
)
assert set(FULL_SIZE_REGIMES + SMALL_FIXTURE_REGIMES) == set(REQUIRED_REGIMES)
# By operator decision (#857 Task B) the full-size ``bothActive`` gate had
# narrowed to event visibility, RSS, retained-owner bytes and API p95; the
# CPU, duty, build, freshness and cadence limits moved unchanged into #862
# Task C's acceptance. #862 §9.1 gates those nine fields again at full size,
# each against its original constant, with formulae, fixture and settings
# unchanged. A field the run leaves unmeasured (null) fails. The one
# operator-decided exception (#862, 2026-11-23, option 2): process CPU is
# gated as the nearest-rank p99 of the arm's 1 s samples
# (processCpuPercentP99) against the same 50 %, while processCpuPercent keeps
# the series maximum and is reported, not gated.
BOTH_ACTIVE_GATED_FIELDS = {
    "processCpuPercentP99": PROCESS_CPU_PERCENT_CEILING,
    "combinedCpuDuty": COMBINED_CPU_DUTY_CEILING,
    "fullBuildP50Ms": FULL_BUILD_P50_CEILING_MS,
    "fullBuildP95Ms": FULL_BUILD_P95_CEILING_MS,
    "publishP95Ms": PUBLISH_P95_CEILING_MS,
    "publishMaxMs": PUBLICATION_GAP_CEILING_MS,
    "conversationPublishP95Ms": CONVERSATION_P95_CEILING_MS,
    "conversationPublishMaxMs": PUBLICATION_GAP_CEILING_MS,
    "mutationToRenderMs": FRESHNESS_CEILING_MS,
}
PUBLISH_P95_TOLERANCE_PCT = 0.15
PUBLISH_P95_TOLERANCE_FLOOR_MS = 1500.0
CONVERSATION_P95_TOLERANCE_PCT = 0.15
CONVERSATION_P95_TOLERANCE_FLOOR_MS = 1000.0
HTTP_TOLERANCE_FLOOR_MS = 10.0
DIAGNOSIS_PATH = (
    "/api/diagnosis?source=all"
    "&start_at=2025-12-31T00:00:00Z"
    "&end_at=2026-01-08T00:00:00Z"
)


def materialize_checkout_ref(ref: str, destination: pathlib.Path, *,
                             env: "dict | None" = None) -> pathlib.Path:
    """Materialize one committed baseline without mutating repository state.
    `env` (preparation v2) is the git child's environment."""
    destination = destination.expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=False)
    archive = subprocess.run(
        ["git", "archive", "--format=tar", ref],
        cwd=REPO, capture_output=True, check=True, env=env,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
        for member in bundle.getmembers():
            target = (destination / member.name).resolve()
            if destination not in target.parents and target != destination:
                raise ValueError(f"archive member escapes checkout: {member.name}")
        bundle.extractall(destination, filter="fully_trusted")
    return destination


def percentile(values, q: float) -> float | None:
    values = sorted(float(value) for value in values)
    if not values:
        return None
    index = max(0, min(len(values) - 1, math.ceil(q * len(values)) - 1))
    return values[index]


def nearest_rank_p99(values) -> float | None:
    """The gated process-CPU value (#862, operator decision 2026-11-23): the
    nearest-rank p99, the ceil(0.99 n)-th smallest of the n samples, with
    the rank in exact integers so no float rounding moves it. None for no
    samples, like `percentile`."""
    values = sorted(float(value) for value in values)
    if not values:
        return None
    rank = -(-99 * len(values) // 100)
    return values[rank - 1]


def linear_slope(samples: list[dict], x: str, y: str) -> float:
    points = [(float(row[x]), float(row[y])) for row in samples]
    if len(points) < 2:
        return 0.0
    x_mean = statistics.fmean(point[0] for point in points)
    y_mean = statistics.fmean(point[1] for point in points)
    denominator = sum((px - x_mean) ** 2 for px, _py in points)
    if denominator == 0:
        return 0.0
    return sum(
        (px - x_mean) * (py - y_mean) for px, py in points
    ) / denominator


_ONE_SIDED_95_T = (
    0.0, 6.314, 2.920, 2.353, 2.132, 2.015, 1.943, 1.895,
    1.860, 1.833, 1.812, 1.796, 1.782, 1.771, 1.761, 1.753,
    1.746, 1.740, 1.734, 1.729, 1.725, 1.721, 1.717, 1.714,
    1.711, 1.708, 1.706, 1.703, 1.701, 1.699, 1.697,
)


def linear_slope_confidence_bound(
    samples: list[dict], x: str, y: str,
) -> dict | None:
    """Return the ordinary-least-squares 95% one-sided upper slope bound.

    The residual standard error uses ``n - 2`` degrees of freedom and a
    Student-t critical value. Degrees above 30 deliberately keep the df=30
    value (1.697), which is slightly more conservative than the asymptotic
    normal 1.645 value. Fewer than three points or a zero-width time axis is
    unmeasured and therefore fails closed at the caller.
    """
    points = [(float(row[x]), float(row[y])) for row in samples]
    if len(points) < 3:
        return None
    x_mean = statistics.fmean(px for px, _py in points)
    y_mean = statistics.fmean(py for _px, py in points)
    denominator = sum((px - x_mean) ** 2 for px, _py in points)
    if denominator <= 0:
        return None
    estimate = sum(
        (px - x_mean) * (py - y_mean) for px, py in points
    ) / denominator
    intercept = y_mean - estimate * x_mean
    residual_ss = sum(
        (py - (intercept + estimate * px)) ** 2 for px, py in points
    )
    degrees = len(points) - 2
    standard_error = math.sqrt((residual_ss / degrees) / denominator)
    critical = _ONE_SIDED_95_T[min(degrees, 30)]
    upper = estimate + critical * standard_error
    return {
        "confidence": 0.95,
        "estimate": estimate,
        "upper": upper,
        "samples": len(points),
    }


def sparkline(values) -> str:
    blocks = "▁▂▃▄▅▆▇█"
    values = [float(value) for value in values]
    if not values:
        return ""
    low, high = min(values), max(values)
    if high <= low:
        return blocks[0] * len(values)
    return "".join(
        blocks[min(7, int((value - low) * 7 / (high - low)))]
        for value in values
    )


def _cpu_duty(rows) -> float | None:
    """``sum(cpu) / sum(period)`` over the rows with a positive period.

    #862 §1 F1.4: a main tick record's CPU is its own ``cpu_ns`` plus the
    ``catch_up_cpu_ns`` the product charged to it, the read-model catch-up
    steps that ran inside its backward period. Conversation rows carry no
    such field and count their ``cpu_ns`` alone."""
    paired = [
        (int(row.get("cpu_ns") or 0) + int(row.get("catch_up_cpu_ns") or 0),
         int(row["period_ns"]))
        for row in rows or ()
        if row.get("cpu_ns") is not None
        and row.get("period_ns") is not None
        and int(row["period_ns"]) > 0
    ]
    if not paired:
        return None
    return sum(cpu for cpu, _period in paired) / sum(
        period for _cpu, period in paired)


def _tick_measurements(samples: list[dict], diagnostics: list[dict]) -> dict:
    """Use distinct published ticks; polling a ring must not weight old builds."""
    by_seq = {}
    for diagnostic in diagnostics:
        for row in (diagnostic.get("tick") or {}).get("records", ()):
            if row.get("dispatch") == "full" and row.get("seq") is not None:
                by_seq[int(row["seq"])] = row
    full_builds = [
        float(row["duration_ns"]) / 1_000_000
        for _seq, row in sorted(by_seq.items())
        if row.get("duration_ns") is not None
    ]
    return {"fullBuildMs": full_builds}


def _parse_ps_cpu_time(value: str) -> float:
    """Parse ps cumulative process CPU time, including day and centisecond forms."""
    clock = value.strip()
    days = 0
    if "-" in clock:
        day_text, clock = clock.split("-", 1)
        days = int(day_text)
    fields = clock.split(":")
    if not 2 <= len(fields) <= 3:
        raise ValueError(f"invalid ps CPU time: {value!r}")
    seconds = float(fields[-1])
    minutes = int(fields[-2])
    hours = int(fields[-3]) if len(fields) == 3 else 0
    result = days * 86400 + hours * 3600 + minutes * 60 + seconds
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"invalid ps CPU time: {value!r}")
    return result


def _process_cpu_seconds(pid: int) -> float:
    completed = subprocess.run(
        ["ps", "-o", "time=", "-p", str(pid)],
        capture_output=True, text=True, check=True,
    )
    if not completed.stdout.strip():
        raise RuntimeError(f"could not sample cumulative CPU for {pid}")
    return _parse_ps_cpu_time(completed.stdout)


def _quiet_record_verdict(tick: dict, start_ns: int, end_ns: int) -> dict:
    """Prove the quiet interval was caught up, not merely request-free."""
    records = [
        row for row in tick.get("records", ())
        if start_ns <= int(row.get("published_ns") or -1) < end_ns
    ]
    conversations = [
        row for row in tick.get("conversation_sync", ())
        if start_ns <= int(row.get("started_ns") or -1) < end_ns
    ]
    margin_ns = 15_000_000_000
    main_covered = bool(records) and (
        int(records[0]["published_ns"]) <= start_ns + margin_ns
        and int(records[-1]["published_ns"]) >= end_ns - margin_ns)
    conversation_covered = bool(conversations) and (
        int(conversations[0]["started_ns"]) <= start_ns + margin_ns
        and int(conversations[-1]["started_ns"]) >= end_ns - margin_ns)

    def counts(rows, field):
        result = {}
        for row in rows:
            value = row.get(field)
            key = value if isinstance(value, str) and value else "missing"
            result[key] = result.get(key, 0) + 1
        return dict(sorted(result.items()))

    def seconds(rows, field):
        return sum(max(0, int(row.get(field) or 0)) for row in rows) / 1e9

    def caught_up_or_revalidating(field):
        modes = [row.get(field) for row in conversations]
        return (
            "caught_up" in modes
            and all(mode in ("caught_up", "full") for mode in modes)
        )

    return {
        "tickCount": len(records),
        "conversationPassCount": len(conversations),
        "profile": {
            "coverage": {
                "main": main_covered,
                "conversation": conversation_covered,
            },
            "main": {
                "dispatchCounts": counts(records, "dispatch"),
                "cpuSeconds": seconds(records, "cpu_ns"),
                "durationSeconds": seconds(records, "duration_ns"),
                "ingestSeconds": seconds(records, "ingest_ns"),
                "builderSeconds": seconds(records, "builder_ns"),
                "cachePinSeconds": seconds(records, "cache_pin_ns"),
            },
            "conversation": {
                "statusCounts": counts(conversations, "status"),
                "claudeModeCounts": counts(conversations, "claude_mode"),
                "codexModeCounts": counts(conversations, "codex_mode"),
                "cpuSeconds": seconds(conversations, "cpu_ns"),
                "durationSeconds": seconds(conversations, "duration_ns"),
                "claudeFiles": sum(max(
                    0, int(row.get("claude_files") or 0))
                    for row in conversations),
                "codexFiles": sum(max(
                    0, int(row.get("codex_files") or 0))
                    for row in conversations),
            },
        },
        "quiet": (
            len(records) >= 4 and len(conversations) >= 4
            and main_covered and conversation_covered
            and all(row.get("dispatch") == "idle" for row in records)
            and all(
                row.get("status") == "ok"
                for row in conversations)
            and caught_up_or_revalidating("claude_mode")
            and caught_up_or_revalidating("codex_mode")
        ),
    }


def _measure_quiet_window(port: int, proc: subprocess.Popen, seconds: float,
                          *, record_coverage: bool = False) -> dict:
    """No harness HTTP, refresh or source mutation during the measured span.

    ``record_coverage`` (the idle regime, #888 S1) adds the rails discovery
    covers in the one post-window debug body as ``coveredRailsAfterWindow``.
    """
    time.sleep(10)  # settle the preceding manual refresh outside the interval
    started_cpu = _process_cpu_seconds(proc.pid)
    started_ns = time.monotonic_ns()
    readings = [{"elapsedSeconds": 0.0, "cpuSeconds": started_cpu}]
    while (time.monotonic_ns() - started_ns) / 1e9 < seconds:
        elapsed = (time.monotonic_ns() - started_ns) / 1e9
        time.sleep(min(20.0, max(0.0, seconds - elapsed)))
        if proc.poll() is not None:
            raise RuntimeError("dashboard exited during quiet interval")
        readings.append({
            "elapsedSeconds": (time.monotonic_ns() - started_ns) / 1e9,
            "cpuSeconds": _process_cpu_seconds(proc.pid),
        })
    ended_ns = time.monotonic_ns()
    wall_seconds = (ended_ns - started_ns) / 1e9
    cpu_seconds = readings[-1]["cpuSeconds"] - started_cpu
    status, raw, _latency = _request(port, "/api/debug/backend")
    if status != 200:
        raise RuntimeError("debug endpoint unavailable after quiet interval")
    body = json.loads(raw)
    tick = body.get("tick") or {}
    # R20 protocol 3: the measured process's own maintenance ring, retained
    # so the validator recomputes that no retention ran inside the arm.
    ring = [row for row in tick.get("maintenance") or () if isinstance(row, dict)]
    coverage = ({"coveredRailsAfterWindow": sorted(_covered_rails(body))}
                if record_coverage else {})
    return {
        **coverage,
        "durationSeconds": wall_seconds,
        "maintenanceRing": ring,
        "retentionRingProblems": _arm_retention_ring_problems(ring),
        "sampleCount": len(readings),
        "cpuPercent": (100 * cpu_seconds / wall_seconds
                       if cpu_seconds >= 0 and wall_seconds > 0 else None),
        "cpuSeconds": cpu_seconds,
        "readings": readings,
        **_quiet_record_verdict(tick, started_ns, ended_ns),
    }


def _finite_nonnegative(value) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number >= 0


def _finite_positive_series(values, minimum: int = 1) -> bool:
    return len(values) >= minimum and all(
        _finite_nonnegative(value) and float(value) > 0 for value in values)


def _valid_legacy_graph_counters(owner: dict) -> bool:
    """The graph's zero ceilings are meaningful only as explicit counters."""
    return isinstance(owner, dict) and all(
        type(owner.get(field)) is int and owner[field] >= 0
        for field in ("estimatedBytes", "entryCount", "maxBytes", "maxEntries"))


def evaluate_receipt(receipt: dict) -> list[str]:
    """Return every numeric gate breach; empty means the receipt passes."""
    return [problem for _verdict, problem in _receipt_problem_entries(receipt)]


def _receipt_problem_classes(receipt: dict, *, certifying: bool = True
                             ) -> "tuple[list[str], list[str], list[str]]":
    """`evaluate_receipt`'s problems split by #888 S1 §4.14 verdict class:
    (fail, invalid, nonCertifying). A `fail` is an observed value over an
    absolute ceiling or a broken product invariant (SQLite settings, clean
    shutdown, RSS release, exercised stress); an `invalid` is missing,
    unmeasured or malformed evidence, which carries no product verdict. A
    non-certifying run (`--rehearsal`, §4.1, §5.2 step 4) records the size
    and certification checks as `nonCertifying` instead of `invalid`; a
    certifying run's third list is always empty."""
    entries = _receipt_problem_entries(receipt, certifying=certifying)
    return ([p for verdict, p in entries if verdict == "fail"],
            [p for verdict, p in entries if verdict == "invalid"],
            [p for verdict, p in entries if verdict == "nonCertifying"])


def _receipt_problem_entries(receipt: dict, *, certifying: bool = True
                             ) -> "list[tuple[str, str]]":
    """(verdict class, problem) for every gate problem, in gate order; each
    problem is classified where it is raised (#888 S1 §4.14). The size and
    certification checks are `invalid` for a certifying run and
    `nonCertifying` for a `--rehearsal` one (§4.1)."""
    ceilings = receipt.get("ceilings") or {}
    classified: "list[tuple[str, str]]" = []

    def fail(problem: str) -> None:
        classified.append(("fail", problem))

    def invalid(problem: str) -> None:
        classified.append(("invalid", problem))

    def certification(problem: str) -> None:
        classified.append(
            ("invalid" if certifying else "nonCertifying", problem))

    samples = receipt.get("samples") or []
    if len(samples) < 4:
        invalid("fewer than four process samples; plateau is unmeasured")
    else:
        valid_rss = all(
            _finite_nonnegative(row.get("rssBytes"))
            and _finite_nonnegative(row.get("elapsedSeconds"))
            for row in samples)
        if not valid_rss:
            invalid("RSS samples are missing or non-finite")
        else:
            peak = max(int(row["rssBytes"]) for row in samples)
            maximum = min(int(ceilings.get("processRssBytes", PROCESS_CEILING_BYTES)),
                          PROCESS_CEILING_BYTES)
            if peak > maximum:
                fail(f"process RSS {peak} exceeds {maximum}")
            warm = samples[len(samples) // 2:]
            slope_bound = linear_slope_confidence_bound(
                warm, "elapsedSeconds", "rssBytes")
            slope_max = min(float(ceilings.get(
                "rssSlopeBytesPerSecond", RSS_SLOPE_CEILING_BYTES_PER_SECOND)),
                RSS_SLOPE_CEILING_BYTES_PER_SECOND)
            if slope_bound is None:
                invalid(
                    "post-warmup RSS slope confidence bound is unmeasured")
            elif float(slope_bound["upper"]) > slope_max:
                fail(
                    "post-warmup RSS slope 95% upper bound "
                    f"{float(slope_bound['upper']):.1f} exceeds {slope_max:.1f} B/s "
                    f"(estimate {float(slope_bound['estimate']):.1f})")
        valid_cpu = all(_finite_nonnegative(row.get("cpuPercent"))
                        for row in samples)
        if not valid_cpu:
            invalid("CPU samples are missing or non-finite")
        else:
            # Gated: the nearest-rank p99 of the samples (#862, operator
            # decision 2026-11-23); the maximum is reported beside it.
            cpu_peak = max(float(row["cpuPercent"]) for row in samples)
            cpu_p99 = nearest_rank_p99(row["cpuPercent"] for row in samples)
            cpu_max = min(float(ceilings.get(
                "processCpuPercentP99", PROCESS_CPU_PERCENT_CEILING)),
                PROCESS_CPU_PERCENT_CEILING)
            if cpu_p99 > cpu_max:
                fail(
                    f"whole-process CPU p99 {cpu_p99:.3f}% exceeds "
                    f"{cpu_max:.3f}% (maximum {cpu_peak:.3f}%)")
    owners = receipt.get("owners") or {}
    if not owners:
        invalid("no retained-memory owners were reported")
    owner_total = 0
    for name, owner in owners.items():
        if name == "legacySourceGraph" and not _valid_legacy_graph_counters(owner):
            invalid(f"owner {name} has missing or malformed memory counters")
            # A bad ceiling cannot hide a measured aggregate overrun.
            measured = owner.get("estimatedBytes") if isinstance(owner, dict) else None
            if type(measured) is int and measured >= 0:
                owner_total += measured
            continue
        estimated = int(owner.get("estimatedBytes", 0) or 0)
        owner_total += estimated
        maximum = int(owner.get("maxBytes", 0) or 0)
        entries = int(owner.get("entryCount", 0) or 0)
        max_entries = int(owner.get("maxEntries", 0) or 0)
        # The graph is a publication with no admission policy when both
        # ceilings are zero. Its byte peak still counts above (#1212).
        if name == "legacySourceGraph" and maximum == max_entries == 0:
            continue
        if maximum <= 0 or max_entries <= 0:
            fail(f"owner {name} has no positive byte/entry ceiling")
        if estimated > maximum:
            fail(f"owner {name} retains {estimated} over {maximum}")
        if entries > max_entries:
            fail(f"owner {name} retains {entries} entries over {max_entries}")
    if owner_total > OWNER_TOTAL_CEILING_BYTES:
        fail(
            f"retained-owner bytes {owner_total} exceed {OWNER_TOTAL_CEILING_BYTES}")
    combined = receipt.get("combinedCpuDuty")
    combined_max = min(float(ceilings.get(
        "combinedCpuDuty", COMBINED_CPU_DUTY_CEILING)),
        COMBINED_CPU_DUTY_CEILING)
    if not _finite_nonnegative(combined):
        invalid("combined CPU duty is unmeasured or non-finite")
    elif float(combined) > combined_max:
        fail(f"combined CPU duty {float(combined):.3f} exceeds {combined_max:.3f}")
    api_latencies = receipt.get("apiLatencyMs") or []
    p95 = percentile(api_latencies, 0.95) if _finite_positive_series(
        api_latencies) else None
    api_max = min(float(ceilings.get("apiP95Ms", API_P95_CEILING_MS)),
                  API_P95_CEILING_MS)
    if p95 is None:
        invalid("API latency is unmeasured or non-finite")
    elif p95 > api_max:
        fail(f"API p95 {p95:.1f}ms exceeds {api_max:.1f}ms")
    idle_cpu = receipt.get("idleCpuPercent")
    quiet = receipt.get("quietWindow") or {}
    if not (
        _finite_nonnegative(quiet.get("durationSeconds"))
        and float(quiet["durationSeconds"]) >= QUIET_MIN_SECONDS
        and int(quiet.get("sampleCount") or 0) >= QUIET_MIN_SAMPLES
        and int(quiet.get("tickCount") or 0) >= 4
        and int(quiet.get("conversationPassCount") or 0) >= 4
        and quiet.get("quiet") is True
        and _finite_nonnegative(quiet.get("cpuPercent"))
        and _finite_nonnegative(idle_cpu)
        and abs(float(quiet["cpuPercent"]) - float(idle_cpu)) < 1e-6
    ):
        invalid(
            "quiet idle interval is absent, busy, too short or insufficiently sampled")
    if not _finite_nonnegative(idle_cpu):
        invalid("true idle CPU is unmeasured")
    elif float(idle_cpu) > IDLE_CPU_PERCENT_CEILING:
        fail(
            f"idle CPU {float(idle_cpu):.3f}% exceeds "
            f"{IDLE_CPU_PERCENT_CEILING:.3f}%")
    builds = receipt.get("fullBuildMs") or []
    for label, quantile, maximum in (
        ("p50", 0.50, FULL_BUILD_P50_CEILING_MS),
        ("p95", 0.95, FULL_BUILD_P95_CEILING_MS),
    ):
        value = percentile(builds, quantile) if _finite_positive_series(
            builds, minimum=2) else None
        if value is None:
            invalid(f"full-build {label} is unmeasured")
        elif value > maximum:
            fail(
                f"full-build {label} {value:.1f}ms exceeds {maximum:.1f}ms")
    for field, label in (
        ("publishPeriodsNs", "main publication cadence"),
        ("conversationPeriodsNs", "conversation publication cadence"),
        ("reconnectLatencyMs", "SSE reconnect latency"),
        ("railLatencyMs", "conversation rail latency"),
        ("liveTailLatencyMs", "dedicated live-tail latency"),
        ("readerLatencyMs", "large-reader latency"),
        ("manualRefreshLatencyMs", "manual-refresh latency"),
    ):
        if not receipt.get(field):
            invalid(f"{label} is unmeasured")
    for field, label, maximum in (
        ("publishPeriodsNs", "main publication cadence", PUBLISH_P95_CEILING_MS),
        ("conversationPeriodsNs", "conversation publication cadence",
         CONVERSATION_P95_CEILING_MS),
    ):
        values = receipt.get(field) or []
        if _finite_positive_series(values, minimum=4):
            periods_ms = [float(value) / 1_000_000 for value in values]
            p95_ms = percentile(periods_ms, 0.95)
            if p95_ms > maximum:
                fail(
                    f"{label} p95 {p95_ms:.1f}ms exceeds {maximum:.1f}ms")
            longest = max(periods_ms)
            if longest > PUBLICATION_GAP_CEILING_MS:
                fail(
                    f"{label} max {longest:.1f}ms exceeds "
                    f"{PUBLICATION_GAP_CEILING_MS:.1f}ms")
        else:
            invalid(f"{label} has too few or non-finite periods")
    disk_duty = receipt.get("diskIoOpsPerSecond")
    disk_max = float(ceilings.get(
        "diskIoOpsPerSecond", DISK_IO_OPS_PER_SECOND_CEILING))
    if disk_duty is None:
        invalid("dashboard disk I/O duty is unmeasured")
    elif float(disk_duty) > disk_max:
        fail(
            f"disk I/O duty {float(disk_duty):.1f} exceeds {disk_max:.1f} ops/s")
    thread_peak = max(
        (int(row.get("threadCount", 0) or 0) for row in samples), default=0)
    thread_max = int(ceilings.get("threadCount", THREAD_COUNT_CEILING))
    if thread_peak <= 0:
        invalid("server thread count is unmeasured")
    elif thread_peak > thread_max:
        fail(f"server thread count {thread_peak} exceeds {thread_max}")
    before = receipt.get("sqliteBefore") or {}
    after = receipt.get("sqliteAfter") or {}
    if before != after:
        fail("SQLite cache_size/temp_store/page_size/mmap_size changed")
    shutdown = receipt.get("shutdown") or {}
    if not shutdown.get("clean"):
        fail("dashboard did not shut down cleanly")
    if not shutdown.get("rssReleased"):
        fail("dashboard process still owned RSS after shutdown")
    stress = receipt.get("stress") or {}
    for name in (
        "privacyVariants", "providerSourceAddRemove", "accountIdentityRotation",
        "diagnosisRecovered", "cacheRebuild", "bothProvidersConfigured",
        "largeReader", "manualRefresh", "dedicatedLiveTail",
        "memoryAdmissionMeasured",
    ):
        if not stress.get(name):
            fail(f"stress regime {name} was not exercised")
    if int(stress.get("diagnosisTransient503Count", 0) or 0) <= 0:
        fail("diagnosis recovery did not observe an injected 503")
    admission = receipt.get("memoryAdmission") or {}
    targets = admission.get("targetGenerations") or {}
    observed = admission.get("measuredGenerations") or {}
    for name, target in targets.items():
        if int(observed.get(name, -1)) < int(target):
            fail(
                f"owner {name} was not measured after stress generation {target}")
    if receipt.get("fixtureKind") != "isolatedProductionCopy" or int(
        receipt.get("conversationStoreBytes") or 0) < MIN_PRODUCTION_CONVERSATION_BYTES:
        certification("production-shaped multi-GB isolated copy is unmeasured")
    frontier = receipt.get("frontierPolicy") or {}
    expiry = frontier.get("expirySeconds")
    if not _finite_nonnegative(expiry) or not (0 < float(expiry) <= 120):
        invalid("production frontier expiry is absent or disabled")
    if frontier.get("trustEnabled") is not True:
        invalid("production frontier trust policy was not exercised")
    retention = receipt.get("retention") or {}
    if not (int(retention.get("days") or 0) > 0
            and retention.get("protocol") == RETENTION_PROTOCOL
            and int(retention.get("dueGroups") or 0) > 0
            and retention.get("verified") is True):
        invalid("production retention when due was not exercised")
    upgrades = receipt.get("priorSchemaUpgrades") or []
    for required_head in ("cache-044", "conversations-009"):
        matches = [row for row in upgrades if isinstance(row, dict)
                   and row.get("from") == required_head]
        if not any(row.get("passed") is True and row.get("evidence")
                   for row in matches):
            invalid(
                f"prior-schema upgrade from {required_head} is unmeasured or failed")
    for name in REQUIRED_REGIMES:
        regime = (receipt.get("regimes") or {}).get(name) or {}
        if regime.get("passed") is not True or not regime.get("evidence"):
            invalid(f"regime {name} is unmeasured or failed")
    if receipt.get("externalEvidenceVerified") is not True:
        certification(
            "verified external matrix is absent; receipt references alone cannot certify")
    freshness = receipt.get("mutationToRenderMs")
    if not _finite_nonnegative(freshness):
        invalid("mutation-to-render freshness is unmeasured")
    elif float(freshness) > FRESHNESS_CEILING_MS:
        fail(
            f"mutation-to-render freshness {float(freshness):.1f}ms exceeds "
            f"{FRESHNESS_CEILING_MS:.1f}ms")
    return classified


def _request(port: int, path: str, *, host_header="127.0.0.1") -> tuple[int, bytes, float]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    started = time.perf_counter()
    try:
        conn.putrequest("GET", path, skip_host=True)
        conn.putheader("Host", f"{host_header}:{port}")
        conn.putheader("Accept", "application/json")
        conn.endheaders()
        response = conn.getresponse()
        body = response.read()
        return response.status, body, (time.perf_counter() - started) * 1000
    finally:
        conn.close()


def _sse_reconnect(
    port: int, *, path="/api/events", host_header="127.0.0.1",
) -> float:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    started = time.perf_counter()
    try:
        conn.putrequest("GET", path, skip_host=True)
        conn.putheader("Host", f"{host_header}:{port}")
        conn.endheaders()
        response = conn.getresponse()
        response.fp.read1(4096)
        return (time.perf_counter() - started) * 1000
    finally:
        conn.close()


def _post(port: int, path: str, body=b"{}") -> tuple[int, bytes, float]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    started = time.perf_counter()
    try:
        conn.request("POST", path, body=body, headers={
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{port}",
            "Host": f"127.0.0.1:{port}",
        })
        response = conn.getresponse()
        payload = response.read()
        return response.status, payload, (time.perf_counter() - started) * 1000
    finally:
        conn.close()


def _refresh_activity(port: int, debug: dict) -> "dict | None":
    """The dashboard's refresh-request counters.

    The pre-epic baseline has none on the debug route; it publishes the same
    counters as `sync_activity` in `/api/data`. `{}` means the dashboard
    publishes them nowhere, None that `/api/data` answered an error status."""
    activity = debug.get("activity")
    if activity:
        return activity
    status, raw, _latency = _request(port, "/api/data")
    if status != 200:
        return None
    return json.loads(raw).get("sync_activity") or {}


def _settle_manual_refresh(
    port: int, status: int, body: bytes, initial_latency_ms: float,
    initial_debug: dict,
) -> float:
    """Return request-to-settlement latency for synchronous or queued refresh.

    A queued request cannot start until the sync loop's 50%-duty floor permits
    it.  Immediately after a completed tick that means waiting as long as the
    preceding tick took, then running the requested rebuild itself.  Budget
    three observed tick durations (wait plus a requested rebuild allowed to be
    twice as slow), with the historical 180-second floor for small installs.
    """
    if status == 204:
        return initial_latency_ms
    if status != 202:
        raise RuntimeError(f"manual refresh answered {status}: {body[:400]!r}")
    request_id = int(json.loads(body)["request_id"])
    started = time.perf_counter() - initial_latency_ms / 1000
    tick = initial_debug.get("tick") or {}
    initial_tick_seq = int(tick.get("tick_seq", 0) or 0)
    records = tick.get("records") or ()
    last_record = next(
        (row for row in reversed(records)
         if int(row.get("seq", initial_tick_seq) or 0) == initial_tick_seq),
        records[-1] if records else {},
    )
    try:
        last_tick_seconds = max(
            0.0, float(last_record.get("duration_ns", 0) or 0) / 1e9)
    except (TypeError, ValueError):
        last_tick_seconds = 0.0
    if not math.isfinite(last_tick_seconds):
        last_tick_seconds = 0.0
    settle_timeout = max(180.0, 3.0 * last_tick_seconds)
    deadline = time.monotonic() + settle_timeout
    while time.monotonic() < deadline:
        debug_status, raw, _latency = _request(port, "/api/debug/backend")
        if debug_status == 200:
            debug = json.loads(raw)
            activity = _refresh_activity(port, debug)
            if activity is not None:
                if int(activity.get("settled_id", 0) or 0) >= request_id:
                    return (time.perf_counter() - started) * 1000
                tick_seq = int((debug.get("tick") or {}).get("tick_seq", 0))
                if not activity and tick_seq > initial_tick_seq:
                    return (time.perf_counter() - started) * 1000
        time.sleep(0.1)
    raise RuntimeError(f"manual refresh request {request_id} did not settle")


def _append_initial_sync_timeline(
    diagnostics: dict, elapsed: float, status: int | None, raw: bytes,
) -> None:
    """Keep bounded raw loopback observations without retaining source JSONL."""
    rows = diagnostics.setdefault("timeline", [])
    if len(rows) >= 384:
        rows.pop(1 if len(rows) > 1 else 0)
        diagnostics["droppedObservations"] = (
            diagnostics.get("droppedObservations", 0) + 1)
    rows.append({
        "elapsedSeconds": round(elapsed, 3),
        "httpStatus": status,
        "rawDebug": raw[:65536].decode("utf-8", errors="replace"),
        "rawBytes": len(raw),
        "truncated": len(raw) > 65536,
    })


def _bounded_diagnostic_command(command: list[str]) -> dict:
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, errors="replace",
            timeout=8,
        )
        return {
            "argv": command, "exitCode": result.returncode,
            "stdout": result.stdout[:131072],
            "stderr": result.stderr[:8192],
            "truncated": len(result.stdout) > 131072 or len(result.stderr) > 8192,
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"argv": command, "error": type(exc).__name__}


def _initial_sync_native_snapshot(
    pid: int, data_dir: pathlib.Path, label: str, elapsed: float,
) -> dict:
    """Capture native stacks and scoped DB/lock owners on the isolated root."""
    # #862 I8g H8: `sample` writes its report to /tmp unless told otherwise,
    # which is the runner's internal disk; it goes under the isolated root.
    report = None
    if sys.platform == "darwin":
        report = data_dir.parent / "native-samples" / (
            f"sample-{pid}-{re.sub(r'[^A-Za-z0-9+.-]', '_', label)}.txt")
        try:
            report.parent.mkdir(exist_ok=True)
        except OSError:
            pass
        native_command = ["sample", str(pid), "1", "10", "-file", str(report)]
    else:
        native_command = ["ps", "-L", "-p", str(pid), "-o",
                          "pid,tid,stat,wchan,comm"]
    try:
        lock_paths = sorted(
            path for path in data_dir.iterdir()
            if path.is_file() and
            (path.name.endswith((".db", ".db-wal", ".db-shm", ".lock")))
        )[:32]
    except OSError:
        lock_paths = []
    return {
        "label": label, "elapsedSeconds": round(elapsed, 3), "pid": pid,
        "nativeThreads": _bounded_diagnostic_command(native_command),
        "nativeReport": None if report is None else str(report),
        "lockHolders": _bounded_diagnostic_command(
            ["lsof", "-nP", "-Fpcfnl", *map(str, lock_paths)]
        ) if lock_paths else {"error": "no isolated DB or lock files"},
    }


def _write_initial_sync_diagnostics(path: pathlib.Path, attempt: dict) -> None:
    existing = _strict_json(path.read_bytes()) if path.exists() else {
        "schemaVersion": 1, "attempts": [],
    }
    existing["attempts"].append(attempt)
    payload = (json.dumps(existing, indent=2, sort_keys=True,
                          allow_nan=False) + "\n").encode()
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


#: A background tick refuses the manual refresh that meets it. The pre-epic
#: baseline at full size (ticks of 2-3 s, 5 s apart) refused one post in three;
#: 63 posts still give 21 samples when two in three are refused.
MANUAL_REFRESH_SAMPLES = 21
MANUAL_REFRESH_ATTEMPTS = 63


def _synchronous_refreshes(port: int) -> "tuple[list[float], list[float]]":
    """The latencies of `MANUAL_REFRESH_SAMPLES` refreshes the dashboard ran
    synchronously (204), and those of the posts it refused on the way (202,
    until their queued request settled). Only the first list is graded."""
    latencies: list[float] = []
    refused: list[float] = []
    for _attempt in range(MANUAL_REFRESH_ATTEMPTS):
        debug_status, debug_raw, _ = _request(port, "/api/debug/backend")
        if debug_status != 200:
            raise RuntimeError("debug endpoint unavailable before manual refresh")
        status, body, response_latency = _post(port, "/api/sync?refresh=0")
        settled_latency = _settle_manual_refresh(
            port, status, body, response_latency, json.loads(debug_raw))
        if status != 204:
            refused.append(settled_latency)
            continue
        latencies.append(settled_latency)
        if len(latencies) == MANUAL_REFRESH_SAMPLES:
            return latencies, refused
    raise RuntimeError(
        f"manual refresh did not produce {MANUAL_REFRESH_SAMPLES} synchronous "
        "samples")


def _wait_for_initial_sync(
    port: int, *, timeout: float = 1800, diagnostics: dict | None = None,
    proc: subprocess.Popen | None = None,
    data_dir: pathlib.Path | None = None,
) -> tuple[dict, float]:
    """Wait for the first real dashboard rebuild, not merely a bound port.

    The loopback server deliberately binds before its production-sized first
    snapshot is ready.  Debug and diagnosis routes can therefore answer while
    the periodic owner still holds its initial rebuilding claim.  Workload
    probes must begin only after that claim clears and a tick was published;
    otherwise a queued machine nudge is timing the cold startup build rather
    than the queue-drain contract it is meant to certify.
    """
    started = time.monotonic()
    deadline = started + timeout
    last: dict = {}
    last_raw = b""
    last_status = None
    next_timeline = started
    native_marks = (20 * 60, 30 * 60)
    captured_marks: set[int] = set()

    def capture_native(label: str, elapsed: float) -> None:
        if diagnostics is None or proc is None or data_dir is None:
            return
        diagnostics.setdefault("native", []).append(
            _initial_sync_native_snapshot(proc.pid, data_dir, label, elapsed))

    capture_native("startup+0m", 0.0)
    while time.monotonic() < deadline:
        try:
            status, raw, latency = _request(port, "/api/debug/backend")
        except Exception:
            if diagnostics is not None:
                diagnostics["outcome"] = "request-error"
                capture_native("decisive-failure", time.monotonic() - started)
            raise
        elapsed = time.monotonic() - started if diagnostics is not None else 0.0
        last_raw, last_status = raw, status
        if diagnostics is not None and started + elapsed >= next_timeline:
            _append_initial_sync_timeline(diagnostics, elapsed, status, raw)
            next_timeline = started + elapsed + 30
        for mark in native_marks:
            if mark not in captured_marks and elapsed >= mark:
                captured_marks.add(mark)
                capture_native(f"startup+{mark // 60}m", elapsed)
        if status == 200:
            last = _strict_json(raw)
            activity = last.get("activity") or {}
            tick = last.get("tick") or {}
            if (not bool(activity.get("rebuilding"))
                    and int(tick.get("tick_seq", 0) or 0) > 0):
                if diagnostics is not None:
                    _append_initial_sync_timeline(
                        diagnostics, elapsed, status, raw)
                    diagnostics["outcome"] = "ready"
                return last, latency
        time.sleep(0.5)
    if diagnostics is not None:
        _append_initial_sync_timeline(
            diagnostics, time.monotonic() - started, last_status, last_raw)
        diagnostics["outcome"] = "timeout"
        capture_native("decisive-failure", time.monotonic() - started)
    activity = last.get("activity") or {}
    tick = last.get("tick") or {}
    raise RuntimeError(
        "dashboard initial sync did not settle: "
        f"activity={activity!r} tick_seq={tick.get('tick_seq', 0)!r}")


def _wait_for_diagnosis(port: int, *, timeout: float = 180) -> tuple[int, list[float]]:
    """Wait through fail-closed generation transitions for one coherent read."""
    deadline = time.monotonic() + timeout
    transient = 0
    latencies = []
    while time.monotonic() < deadline:
        status, body, latency = _request(port, DIAGNOSIS_PATH)
        latencies.append(latency)
        if status == 200:
            return transient, latencies
        if status != 503:
            raise RuntimeError(
                f"{DIAGNOSIS_PATH} answered {status}: {body[:400]!r}")
        transient += 1
        time.sleep(0.5)
    raise RuntimeError(
        f"{DIAGNOSIS_PATH} did not become coherent after {transient} transient 503s")


def _exercise_diagnosis_recovery(
    port: int, data_dir: pathlib.Path,
) -> tuple[int, list[float]]:
    """Force one read-only store outage, then prove a real 503 -> 200 cycle."""
    stats_path = data_dir / "stats.db"
    held_path = data_dir / "stats.db.dashboard-soak-held"
    stats_path.replace(held_path)
    try:
        status, body, latency = _request(port, DIAGNOSIS_PATH)
    finally:
        held_path.replace(stats_path)
    if status != 503:
        raise RuntimeError(
            "diagnosis outage injection did not fail closed: "
            f"status={status} body={body[:400]!r}"
        )
    transient, recovery_latency = _wait_for_diagnosis(port, timeout=60)
    return 1 + transient, [latency, *recovery_latency]


def _peak_memory_owners(diagnostics: list[dict]) -> dict:
    """Retain the maximum observed bytes/entries for every named owner."""
    peaks: dict[str, dict] = {}
    for diagnostic in diagnostics:
        owners = (diagnostic.get("memory") or {}).get("owners") or {}
        for name, owner in owners.items():
            # Reject bad graph evidence before max() can turn it into a
            # declaration of zero ceilings or hide it behind a valid sample.
            if name == "legacySourceGraph" and not _valid_legacy_graph_counters(owner):
                raise RuntimeError(
                    f"owner {name} has missing or malformed memory counters")
            peak = peaks.setdefault(name, {})
            for field in (
                "estimatedBytes", "maxBytes", "entryCount", "maxEntries",
                "evictionCount", "fallbackCount", "measurementErrorCount",
            ):
                peak[field] = max(
                    int(peak.get(field, 0) or 0),
                    int(owner.get(field, 0) or 0),
                )
    return peaks


def _combined_cpu_duty(diagnostic: dict) -> float | None:
    tick = diagnostic.get("tick") or {}
    main = _cpu_duty(tick.get("records"))
    conversation = _cpu_duty(tick.get("conversation_sync"))
    if main is None or conversation is None:
        return None
    return main + conversation


#: #862 §5.11 / §9.1: the RSS gate series is the CONCURRENT process tree, the
#: dashboard plus every descendant live at the sampling instant (the product
#: spawns the retention reclaim planner as a child). A sampled peak misses a
#: sub-sample transient and a child born and gone between two samples, so the
#: series is a lower bound and every sample says so.
TREE_RSS_LABEL = "sampledLowerBound"


def _process_table() -> "list[tuple[int, int, int, str]]":
    """(pid, ppid, rss KiB, command) for every process `ps` can see."""
    completed = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,rss=,comm="],
        capture_output=True, text=True, check=True,
    )
    rows = []
    for line in completed.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3:
            continue
        try:
            pid, ppid, rss = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        rows.append((pid, ppid, rss, parts[3].strip() if len(parts) > 3 else ""))
    return rows


def _process_tree_rows(root_pid: int, table) -> "list[tuple[int, int, int, str]]":
    """The root's row and every descendant's, from one process-table read
    (one instant, so the sum is concurrent RSS, never peaks of different
    moments added together)."""
    children: dict[int, list] = {}
    by_pid = {}
    for row in table:
        by_pid[row[0]] = row
        children.setdefault(row[1], []).append(row)
    if root_pid not in by_pid:
        return []
    tree, frontier, seen = [by_pid[root_pid]], [root_pid], {root_pid}
    while frontier:
        parent = frontier.pop()
        for row in children.get(parent, ()):
            if row[0] not in seen:
                seen.add(row[0])
                tree.append(row)
                frontier.append(row[0])
    return tree


class _ProcessTreeTracker:
    """The child-lifecycle log beside the tree RSS series (§5.11): each
    descendant's first and last sample, its sampled peak RSS, its allocation
    high-water as last read while it lived, and whether it was gone by a
    later sample. A child that lives entirely between two samples never
    appears, and growth after a child's last sample is unseen, so the log,
    like the series, is a lower bound. The high-water needs no root: the
    children run as the sampling user (`proc_pid_rusage` refuses other
    users' processes, and such a child records null)."""

    def __init__(self, root_pid: int):
        self.root_pid = int(root_pid)
        self.children: dict[int, dict] = {}
        self.samples = 0

    def observe(self, rows, at: float) -> None:
        self.samples += 1
        live = set()
        for pid, _ppid, rss, command in rows:
            if pid == self.root_pid:
                continue
            live.add(pid)
            entry = self.children.setdefault(pid, {
                "pid": pid, "command": command, "firstSeen": at,
                "lastSeen": at, "peakRssBytes": 0, "exitedBy": None,
                "allocationHighWaterBytes": None})
            entry["lastSeen"] = at
            entry["peakRssBytes"] = max(entry["peakRssBytes"], rss * 1024)
            high_water = _allocation_high_water(pid)
            if high_water is not None:
                entry["allocationHighWaterBytes"] = max(
                    entry["allocationHighWaterBytes"] or 0, high_water)
        for pid, entry in self.children.items():
            if pid not in live and entry["exitedBy"] is None:
                entry["exitedBy"] = at

    def log(self) -> list:
        return [dict(self.children[pid]) for pid in sorted(self.children)]


class _RusageInfoV4(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64) for name in (
            "user", "sys", "idle_wk", "int_wk", "pageins", "wired",
            "resident", "footprint", "start", "exit", "c_user", "c_sys",
            "c_idle", "c_int", "c_pageins", "c_elapsed", "dread", "dwrite",
            "qos_default", "qos_maintenance", "qos_background",
            "qos_utility", "qos_legacy", "qos_user_initiated",
            "qos_user_interactive", "billed_system", "serviced_system",
            "logical_writes", "lifetime_max_footprint", "instructions",
            "cycles", "billed_energy", "serviced_energy",
            "interval_max_footprint", "runnable_time")]


@functools.lru_cache(maxsize=1)
def _libsystem():
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    libc.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    libc.proc_pid_rusage.restype = ctypes.c_int
    return libc


def _allocation_high_water(pid: int) -> "int | None":
    """A process's allocation high-water, `proc_pid_rusage` v4's
    `ri_lifetime_max_phys_footprint` (as `bench/write-attribution/rusage.py`
    reads it): it includes transients between samples, so it is reported
    beside the tree series and never substituted for it. None off macOS or
    when the read is refused."""
    if sys.platform != "darwin":
        return None
    try:
        libc = _libsystem()
        info = _RusageInfoV4()
        if libc.proc_pid_rusage(int(pid), 4, ctypes.byref(info)) != 0:
            return None
    except (OSError, AttributeError):
        return None
    return int(info.lifetime_max_footprint)


#: The highest samples a live regime's receipt names beside its full series.
PROCESS_CPU_TOP_SAMPLES = 10


def _process_cpu_summary(samples: "list[dict]") -> dict:
    """The gated process-CPU series in brief, kept whether the arm passes or
    fails (#862 Task B, Codex Q3): how many samples, how many exceed the
    ceiling, the maximum, and the highest samples with the PID, poll and the
    `ps` call's monotonic bracket each carries (absent on samples taken
    before the bracket existed), and the nearest-rank p99. Informational: no
    gate or validator reads it; the gated value is the receipt's
    processCpuPercentP99 (#862, operator decision 2026-11-23)."""
    rows = [(index, row) for index, row in enumerate(samples)
            if _finite_nonnegative(row.get("cpuPercent"))]
    top = sorted(rows, key=lambda item: (-float(item[1]["cpuPercent"]),
                                         item[0]))[:PROCESS_CPU_TOP_SAMPLES]
    return {
        "ceiling": PROCESS_CPU_PERCENT_CEILING,
        "clock": "time.monotonic_ns",
        "sampleCount": len(samples),
        "aboveCeiling": sum(float(row["cpuPercent"])
                            > PROCESS_CPU_PERCENT_CEILING for _i, row in rows),
        "max": max((float(row["cpuPercent"]) for _i, row in rows),
                   default=None),
        "p99": nearest_rank_p99(row["cpuPercent"] for _i, row in rows),
        "top": [{"index": index, "cpuPercent": row["cpuPercent"],
                 **{key: row[key] for key in (
                     "pollSeq", "pid", "cpuSampleStartNs", "cpuSampleEndNs")
                    if key in row}}
                for index, row in top],
    }


def _process_sample(pid: int, tracker: "_ProcessTreeTracker | None" = None,
                    ) -> dict[str, float | int]:
    """One sample of the dashboard process. `rssBytes` stays the dashboard
    process's own RSS: the direct soak's slope gate and the #901
    write-budget legs keep that population. With a `tracker` (the live
    regimes, #862 §5.11) the sample also carries `treeRssBytes`, the
    dashboard plus its live descendants summed from ONE process-table read
    (the root's row included, so every term is from the same instant), and
    `rssBytes` is the root's row of that same read: a second `ps` of the
    root a moment later can exceed the tree it belongs to."""
    # #862 Task B (Codex Q3): the gated CPU reading is bracketed on the
    # dashboard's own clock (`time.monotonic_ns`, which its tick records
    # use), so a later diagnostic can join a sample to thread records by time
    # with a stated uncertainty. A receipt addition only: the reading itself,
    # its cadence and its population are unchanged.
    cpu_started_ns = time.monotonic_ns()
    completed = subprocess.run(
        ["ps", "-o", "rss=,%cpu=,inblk=,oublk=", "-p", str(pid)],
        capture_output=True, text=True, check=True,
    )
    cpu_ended_ns = time.monotonic_ns()
    parts = completed.stdout.split()
    if len(parts) < 2:
        raise RuntimeError(f"could not sample process {pid}")
    tree_fields = {}
    if tracker is not None:
        tree = _process_tree_rows(pid, _process_table())
        if not tree:
            raise RuntimeError(f"process {pid} is absent from the process table")
        tracker.observe(tree, time.monotonic())
        tree_fields = {
            "rssBytes": tree[0][2] * 1024,
            # The gated tree series (§5.11), a sampled lower bound.
            "treeRssBytes": sum(row[2] for row in tree) * 1024,
            "treePids": sorted(row[0] for row in tree),
            "rssLabel": TREE_RSS_LABEL,
        }
    io_values = []
    for value in parts[2:4]:
        try:
            io_values.append(int(value))
        except ValueError:
            io_values.append(0)
    if sys.platform == "darwin":
        thread_rows = subprocess.run(
            ["ps", "-M", "-p", str(pid)], capture_output=True, text=True,
            check=True,
        ).stdout.splitlines()
        thread_count = max(0, len(thread_rows) - 1)
    else:
        thread_text = subprocess.run(
            ["ps", "-o", "nlwp=", "-p", str(pid)], capture_output=True,
            text=True, check=True,
        ).stdout.strip()
        thread_count = int(thread_text or 0)
    return {
        "rssBytes": int(parts[0]) * 1024,
        # With a tracker, the root RSS of the tree's own read replaces it.
        **tree_fields,
        # CPU keeps its unchanged population, the dashboard process alone.
        "cpuPercent": float(parts[1]),
        "pid": int(pid),
        "cpuSampleStartNs": cpu_started_ns,
        "cpuSampleEndNs": cpu_ended_ns,
        "diskReadOps": io_values[0] if io_values else 0,
        "diskWriteOps": io_values[1] if len(io_values) > 1 else 0,
        "threadCount": thread_count,
    }


def _sqlite_settings(data_dir: pathlib.Path) -> dict:
    result = {}
    for name in ("cache.db", "conversations.db", "stats.db"):
        path = data_dir / name
        if not path.exists():
            continue
        uri = path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            result[name] = {
                "cache_size": int(conn.execute("PRAGMA cache_size").fetchone()[0]),
                "temp_store": int(conn.execute("PRAGMA temp_store").fetchone()[0]),
                "page_size": int(conn.execute("PRAGMA page_size").fetchone()[0]),
                "mmap_size": int(conn.execute("PRAGMA mmap_size").fetchone()[0]),
            }
        finally:
            conn.close()
    return result


def _disk_bytes(data_dir: pathlib.Path) -> int:
    return sum(
        path.stat().st_size for path in data_dir.iterdir()
        if path.is_file() and (
            path.name.endswith(".db") or "-wal" in path.name or "-shm" in path.name)
    )


def _build_fixture(root: pathlib.Path, scale: str, seed: int, *,
                   env: "dict | None" = None,
                   builder: "pathlib.Path | None" = None) -> None:
    _launch_run(
        [sys.executable, str(builder or FIXTURE_BUILDER), "--scale", scale,
         "--seed", str(seed), "--out", str(root)],
        check=True, env=env,
    )


def _prepare_fixture(
    root: pathlib.Path, fixture_copy: pathlib.Path | None,
    scale: str, seed: int,
) -> str:
    """Clone an operator-prepared copy; never run mutations in its source."""
    if fixture_copy is None:
        _build_fixture(root, scale, seed)
        return "synthetic"
    source = pathlib.Path(fixture_copy).expanduser().resolve()
    root = root.expanduser().resolve()
    if source == root or source in root.parents or root in source.parents:
        raise ValueError("fixture source and measurement root must not overlap")
    if not (source / "data" / "conversations.db").is_file():
        raise ValueError("fixture copy lacks data/conversations.db")
    if not (source / "claude" / "projects").is_dir() or not list(
        source.glob("codex-*/sessions")):
        raise ValueError("fixture copy needs Claude and Codex source roots")
    _refuse_surviving_foreign_corpus(source)
    for walk_root, directories, files in os.walk(source, followlinks=False):
        for name in (*directories, *files):
            if (pathlib.Path(walk_root) / name).is_symlink():
                raise ValueError("fixture copy contains a symlink")
    shutil.copytree(source, root, copy_function=_clone_or_copy2)
    return "isolatedProductionCopy"


_NORMALIZED_MARKER = ".cctally-soak-normalized.json"
_MARKER_BASE_KEYS = frozenset({"schemaVersion", "root", "fixtureSourceFingerprint"})
_MARKER_RETAINED_KEYS = frozenset({"retainedPriorSourceRoot",
                                   "retainedPriorSourceSha256"})
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _fixture_marker_roots(source: pathlib.Path) -> dict:
    """#879 §5.1 step 1: the roots an operator fixture's normalization marker
    names, {label: absolute root}. No marker is acceptable (safety never comes
    from the marker); a present one must be a regular file holding exactly
    one of the two shapes the harness writes, or the copy refuses."""
    marker = source / _NORMALIZED_MARKER
    if not os.path.lexists(marker):
        return {}
    if marker.is_symlink() or not marker.is_file():
        raise ValueError(f"fixture marker {marker} is malformed: it must be a "
                         "regular file, not a symlink")
    try:
        value = _strict_json(marker.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f"fixture marker {marker} is malformed: {exc}") from exc
    keys = set(value)
    if keys not in (_MARKER_BASE_KEYS, _MARKER_BASE_KEYS | _MARKER_RETAINED_KEYS):
        missing = sorted((_MARKER_BASE_KEYS | (
            _MARKER_RETAINED_KEYS if keys & _MARKER_RETAINED_KEYS else set()))
            - keys)
        extra = sorted(keys - _MARKER_BASE_KEYS - _MARKER_RETAINED_KEYS)
        raise ValueError(f"fixture marker {marker} is malformed: missing "
                         f"field(s) {missing}, unexpected field(s) {extra}")
    if type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1:
        raise ValueError(f"fixture marker {marker} is malformed: field "
                         f"schemaVersion is {value['schemaVersion']!r}, not 1")
    for field in ("root", "retainedPriorSourceRoot"):
        if field in value and (not isinstance(value[field], str)
                               or not os.path.isabs(value[field])):
            raise ValueError(f"fixture marker {marker} is malformed: field "
                             f"{field} is not an absolute path")
    for field in ("fixtureSourceFingerprint", "retainedPriorSourceSha256"):
        if field in value and (not isinstance(value[field], str)
                               or not _HEX64.fullmatch(value[field])):
            raise ValueError(f"fixture marker {marker} is malformed: field "
                             f"{field} is not 64 lowercase hex digits")
    roots = {"marker root": value["root"]}
    if "retainedPriorSourceRoot" in value:
        roots["retained prior root"] = value["retainedPriorSourceRoot"]
    return roots


def _refuse_surviving_foreign_corpus(source: pathlib.Path) -> None:
    """#879 §5.1: refuse an operator fixture, before any copy, when its
    normalization would keep transcript rows describing a corpus still on
    this host. Only `conversation_source_files` keeps out-of-scope rows across
    a rebuild, and only for paths that are not genuinely absent (an `lstat`
    that raised ENOENT or ENOTDIR); any other error keeps the row, so it
    counts as surviving. Reads one table read-only, never the corpus."""
    source = pathlib.Path(source)
    roots = _fixture_marker_roots(source)
    store = source / "data" / "conversations.db"
    try:
        conn = sqlite3.connect(
            f"file:{urllib.parse.quote(str(store))}?mode=ro&immutable=1",
            uri=True)
        try:
            present_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'conversation_source_files'").fetchone()
            paths = ([row[0] for row in conn.execute(
                "SELECT path FROM conversation_source_files")]
                if present_table else [])
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise ValueError(f"fixture copy's {store} is unreadable, so whether "
                         f"its transcript rows survive normalization is "
                         f"unknown: {exc}") from exc
    present, unreadable = [], []
    for stored in paths:
        if not isinstance(stored, str):
            continue
        try:
            os.lstat(stored)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            unreadable.append((stored, exc.errno))
        else:
            present.append(stored)
    surviving = sorted([*present, *(path for path, _errno in unreadable)])
    if not surviving:
        return
    first = surviving[0]
    errnos = dict(unreadable)
    example = first if first not in errnos else f"{first} (errno {errnos[first]})"
    located = []
    for label, root in roots.items():
        prefix = root.rstrip("/") + "/"
        inside = sum(1 for path in surviving if path == root
                     or path.startswith(prefix))
        if inside:
            located.append(f"{inside} under the {label} {root}")
    where = f"; {', '.join(located)}" if located else ""
    raise ValueError(
        f"fixture conversations.db keeps {len(surviving)} transcript row(s) "
        f"whose source is still on this host ({len(present)} present, "
        f"{len(unreadable)} unreadable), e.g. {example}{where}; normalizing a "
        "copy would keep them and refuse after the full rebuild. Remedy: run "
        "on a host where those paths are absent, or move that corpus away "
        "first (never a #857 artifact without the operator's approval of the "
        "exact paths); for the §6.4 write-budget leg, use preparation v2, "
        "which mounts the fixture at its own root.")


def _fixture_source_fingerprint(source: pathlib.Path) -> str:
    """Digest source population metadata without reading multi-GB DB bytes."""
    source = pathlib.Path(source).expanduser().resolve()
    digest = hashlib.sha256()
    for walk_root, directories, files in os.walk(source, followlinks=False):
        directories.sort()
        for name in sorted(files):
            path = pathlib.Path(walk_root) / name
            stat = path.stat()
            relative = path.relative_to(source).as_posix()
            digest.update(
                f"{relative}\0{stat.st_size}\0{stat.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def _fixture_identity_problems(before: dict, after: dict) -> list[str]:
    problems = []
    first = before.get("fixtureSourceFingerprint")
    second = after.get("fixtureSourceFingerprint")
    if not first or not second or first != second:
        problems.append(
            "baseline and candidate fixture population fingerprints differ or are missing")
    before_host = before.get("measurementHost")
    after_host = after.get("measurementHost")
    if not before_host or not after_host or before_host != after_host:
        problems.append(
            "baseline and candidate measurement hosts differ or are missing")
    return problems


# -- #888 S1: shared primitives -----------------------------------------------
# Exclusive outputs, disjoint paths, clone copies, content digests and
# population captures (spec §4.1, §4.2, §4.8, §4.10).

#: The errnos for which a fixture copy may fall back from clonefile(2) to a
#: byte copy (spec §4.8); any other failure propagates.
_CLONE_FALLBACK_ERRNOS = frozenset({errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP})

#: The long job active in this process (#888 S1 §4.11), or None.
_ACTIVE_JOB = None


_INHERITED_JOB = None


def _active_job():
    """The `_LongJob` this process runs, else the job this harness process
    was launched inside (`_InheritedJob`, from the registry path and token
    its parent's launch set), else None."""
    global _INHERITED_JOB
    if _ACTIVE_JOB is not None:
        return _ACTIVE_JOB
    registry = os.environ.get(JOB_PROCS_ENV)
    if not registry:
        return None
    token = os.environ.get(_runner_process().TOKEN_ENV)
    if not token:
        return None
    if _INHERITED_JOB is None or (_INHERITED_JOB.registry,
                                  _INHERITED_JOB.token) != (registry, token):
        _INHERITED_JOB = _InheritedJob(registry, token)
    return _INHERITED_JOB


def _job_check_stop() -> None:
    """Raise `JobDeadline` once an active job's stop flag is set; a no-op
    outside a job. The copier, the hashers and the long waits call it."""
    job = _active_job()
    if job is not None:
        job.check_stop()


def _clone_or_copy2(src: str, dst: str) -> str:
    """`shutil.copytree`'s `copy_function` at every fixture copy site (#888
    S1 §4.8): one clonefile(2), falling back to `shutil.copy2` only when
    cloning is unsupported (EXDEV, ENOTSUP, EOPNOTSUPP). Every other error,
    a full disk or an existing target included, propagates instead of
    leaving a partial copy."""
    _job_check_stop()
    try:
        _clonefile(pathlib.Path(src), pathlib.Path(dst))
    except OSError as exc:
        if exc.errno not in _CLONE_FALLBACK_ERRNOS:
            raise
        shutil.copy2(src, dst)
    return dst


def _create_exclusive(path: pathlib.Path, data: bytes) -> str:
    """Create `path` with `data`, never replacing anything (#888 S1 §4.10):
    an existing path raises FileExistsError. Returns the SHA-256 of `data`.
    A write that fails removes the file this call created."""
    path = pathlib.Path(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        fd = None
        with contextlib.suppress(OSError):
            path.unlink()
        raise
    finally:
        if fd is not None:
            os.close(fd)
    return hashlib.sha256(data).hexdigest()


def _create_exclusive_json(path: pathlib.Path, document: dict) -> str:
    """`_create_exclusive` of a strict JSON document; its SHA-256."""
    return _create_exclusive(path, (json.dumps(
        document, indent=2, sort_keys=True, allow_nan=False) + "\n").encode())


def _dangling_link_on(path: pathlib.Path) -> "pathlib.Path | None":
    """The first symlink along absolute `path` whose target is missing."""
    current = pathlib.Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        if os.path.islink(current) and not os.path.exists(current):
            return current
    return None


def _require_disjoint_paths(*, inputs, outputs, output_dirs=()) -> None:
    """#888 S1 §4.10: refuse (ValueError, every problem named) an output that
    exists, a dangling link along any path, an output or output directory
    that equals or contains an input or lies inside one, two outputs where
    one contains the other, and two output directories where one contains
    the other. Paths are compared resolved; nothing is created."""
    problems = []

    def resolve(label, value):
        given = pathlib.Path(value).expanduser().absolute()
        link = _dangling_link_on(given)
        if link is not None:
            problems.append(f"{label} {given} has a dangling link along its "
                            f"path: {link}")
        return given, pathlib.Path(os.path.realpath(given))

    def related(a, b):
        return a == b or a in b.parents or b in a.parents

    ins = [resolve("input", p)[1] for p in inputs]
    outs = [resolve("output", p) for p in outputs]
    dirs = [resolve("output directory", p)[1] for p in output_dirs]
    for given, out in outs:
        if os.path.lexists(given) or os.path.lexists(out):
            problems.append(f"output {out} exists; an output is never "
                            "overwritten")
    for label, paths in (("output", [o for _g, o in outs]),
                         ("output directory", dirs)):
        for path in paths:
            for source in ins:
                if related(path, source):
                    problems.append(f"{label} {path} overlaps the input "
                                    f"{source}")
        for index, first in enumerate(paths):
            for second in paths[index + 1:]:
                if related(first, second):
                    problems.append(f"{label}s {first} and {second} contain "
                                    "one another")
    if problems:
        raise ValueError("; ".join(problems))


def _sha256_path(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_inventory(root: pathlib.Path) -> "list[dict]":
    """Every regular file under `root`: {path, size, mtimeNs, sha256}, sorted
    by path bytes. A symlink or any other non-regular entry raises; a long
    job's stop flag is checked per file."""
    root = pathlib.Path(root)
    entries = []
    for walk_root, directories, files in os.walk(root, followlinks=False):
        directories.sort()
        for name in directories:
            if os.path.islink(os.path.join(walk_root, name)):
                raise ValueError(f"symlink in {root}: "
                                 f"{os.path.join(walk_root, name)}")
        for name in sorted(files):
            path = pathlib.Path(walk_root) / name
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"not a regular file: {path}")
            _job_check_stop()
            entries.append({"path": path.relative_to(root).as_posix(),
                            "size": st.st_size, "mtimeNs": st.st_mtime_ns,
                            "sha256": _sha256_path(path)})
    entries.sort(key=lambda entry: os.fsencode(entry["path"]))
    return entries


def _digest_of_inventory(inventory: "list[dict]") -> str:
    """SHA-256 over the sorted `relative path NUL size NUL sha256` lines."""
    digest = hashlib.sha256()
    for entry in sorted(inventory, key=lambda e: os.fsencode(e["path"])):
        digest.update(os.fsencode(entry["path"]) + b"\0"
                      + str(entry["size"]).encode() + b"\0"
                      + entry["sha256"].encode() + b"\n")
    return digest.hexdigest()


def _content_digest(root: pathlib.Path) -> str:
    """F44's content digest (#888 S1 §4.1): `_digest_of_inventory` of
    `_tree_inventory(root)`."""
    return _digest_of_inventory(_tree_inventory(root))


class PopulationCaptureError(RuntimeError):
    """A population capture that cannot be taken: INVALID, never skipped."""


#: (provider, conversations.db table) the population model counts (§4.2).
_POPULATION_TABLES = (("claude", "conversation_messages"),
                      ("codex", "codex_conversation_events"))


def _population_digest(providers: dict) -> str:
    return hashlib.sha256(json.dumps(
        providers, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _population_capture(data_dir: pathlib.Path, root: pathlib.Path, *,
                        exclude=()) -> dict:
    """#888 S1 §4.2: per provider, `source_path -> row count` of the Claude
    message and Codex event tables in `data_dir/conversations.db`, each path
    relative to the clone `root`, without the `exclude`d sources (the soak's
    stress sources, absolute or relative). Raises PopulationCaptureError on a
    missing or unreadable store, a missing table or a path outside `root`."""
    data_dir, root = pathlib.Path(data_dir), pathlib.Path(root)
    prefixes = sorted({str(root.absolute()).rstrip("/"),
                       os.path.realpath(root).rstrip("/")},
                      key=len, reverse=True)

    def relative(stored: str) -> "str | None":
        for prefix in prefixes:
            if stored.startswith(prefix + "/"):
                return stored[len(prefix) + 1:]
        return None

    excluded = set()
    for item in exclude:
        item = str(item)
        rel = relative(item) if os.path.isabs(item) else item
        if rel is None:
            raise PopulationCaptureError(
                f"the excluded source {item} lies outside the clone root {root}")
        excluded.add(rel)
    store = data_dir / "conversations.db"
    if not store.is_file():
        raise PopulationCaptureError(f"{store} is missing")
    providers = {}
    try:
        conn = sqlite3.connect(
            f"file:{urllib.parse.quote(str(store))}?mode=ro", uri=True)
        try:
            for provider, table in _POPULATION_TABLES:
                if conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = ?", (table,)).fetchone() is None:
                    raise PopulationCaptureError(
                        f"{store} has no {table} table")
                counts = {}
                for stored, count in conn.execute(
                        f"SELECT source_path, COUNT(*) FROM {table} "
                        "GROUP BY source_path"):
                    rel = relative(stored) if isinstance(stored, str) else None
                    if rel is None:
                        raise PopulationCaptureError(
                            f"{table} source {stored!r} lies outside the "
                            f"clone root {root}")
                    if rel not in excluded:
                        counts[rel] = counts.get(rel, 0) + int(count)
                providers[provider] = dict(sorted(counts.items()))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise PopulationCaptureError(f"{store} is unreadable: {exc}") from exc
    return {"schemaVersion": 1, "providers": providers,
            "totals": {p: sum(m.values()) for p, m in providers.items()},
            "digest": _population_digest(providers),
            "excluded": sorted(excluded)}


def _population_problems(boundary: str, actual: dict,
                         reference: dict) -> "list[str]":
    """#888 S1 §4.2: an exact per-provider comparison of a capture against
    its reference at `boundary`. A missing, malformed or empty capture or
    reference is a problem; each difference names the boundary, the provider
    and the first differing sources. Stored digests are recomputed."""
    captures = (("capture", actual), ("reference", reference))
    for label, capture in captures:
        if (not isinstance(capture, dict) or capture.get("schemaVersion") != 1
                or not isinstance(capture.get("providers"), dict)):
            return [f"{boundary}: the population {label} is missing or "
                    "malformed"]
    problems = []
    for provider, _table in _POPULATION_TABLES:
        got = actual["providers"].get(provider)
        want = reference["providers"].get(provider)
        if not isinstance(got, dict) or not got:
            problems.append(f"{boundary}: the {provider} population is empty "
                            "or missing")
            continue
        if not isinstance(want, dict) or not want:
            problems.append(f"{boundary}: the {provider} population reference "
                            "is empty or missing")
            continue
        differ = sorted(k for k in set(got) | set(want)
                        if got.get(k) != want.get(k))
        if differ:
            shown = ", ".join(f"{k} ({want.get(k)} -> {got.get(k)})"
                              for k in differ[:5])
            problems.append(f"{boundary}: the {provider} population differs "
                            f"from its reference at {len(differ)} source(s); "
                            f"first {shown}")
    for label, capture in captures:
        if capture.get("digest") != _population_digest(capture["providers"]):
            problems.append(f"{boundary}: the population {label}'s digest "
                            "does not match its map")
    return problems


def _parser_delta(baseline: dict, candidate: dict) -> dict:
    """The recorded (never gated) source differences between two binaries'
    population references (#888 S1 §3.3): per provider, the sources only one
    side has and the sources whose counts differ."""
    delta = {}
    for provider, _table in _POPULATION_TABLES:
        b = (baseline.get("providers") or {}).get(provider) or {}
        c = (candidate.get("providers") or {}).get(provider) or {}
        delta[provider] = {
            "onlyBaseline": sorted(set(b) - set(c)),
            "onlyCandidate": sorted(set(c) - set(b)),
            "countDiffers": {k: [b[k], c[k]] for k in sorted(set(b) & set(c))
                             if b[k] != c[k]}}
    return delta


# -- #888 S1 §4.1: F44, the pre-epic-headed full-size fixture -------------------

PRE_EPIC_FIXTURE_KIND = "preEpicFixture"
PRE_EPIC_JOB_STEP = "f44"
#: F44's heads: cache.db and conversations.db `user_version`, and stats.db's
#: index epoch (its `user_version`), as `2eb71fe`'s fresh install stamps them.
PRE_EPIC_HEADS = {"cache.db": 44, "conversations.db": 7, "stats.db": 1011}
PRE_EPIC_HELD_KEY = "weekly_observation_held"
_HELD_KEY_BYTES = b'"weekly_observation_held"'
_HELD_TOKEN = re.compile(rb'"weekly_observation_held":([01])(?=[,}])')
_PRE_EPIC_RED_MESSAGE = "no column named weekly_observation_held"
_SEGMENT_SIDECAR = ".segment-summaries"
#: Provider tables that must each hold rows in F44 (§4.1 verification).
_PRE_EPIC_NONEMPTY = (("cache.db", "session_entries"),
                      ("cache.db", "codex_session_entries"),
                      ("conversations.db", "conversation_messages"),
                      ("conversations.db", "codex_conversation_events"))
_PRE_EPIC_REBUILD = ("db", "rebuild", "--db", "stats", "--json")
_PRE_EPIC_CACHE_REBUILD = ("cache-sync", "--rebuild", "--source", "all")
#: renamex_np(2)'s no-clobber flag.
_RENAME_EXCL = 0x00000004


def _parse_job_deadline(text: str) -> dt.datetime:
    """`--job-deadline`: a UTC ISO time (`Z` or `+00:00`), aware."""
    try:
        value = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        value = None
    if value is None or value.utcoffset() != dt.timedelta(0):
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a UTC ISO time such as 2026-12-18T20:00:00Z")
    return value.astimezone(dt.timezone.utc)


def _parse_expect_projection(text: str) -> "dict[int, int]":
    """`--expect-projection 0=134,1=1` as {0: 134, 1: 1}."""
    histogram = {}
    for part in str(text).split(","):
        key, sep, count = part.strip().partition("=")
        if not sep or key not in ("0", "1") or not count.isdigit() \
                or int(key) in histogram:
            raise argparse.ArgumentTypeError(
                f"{text!r} is not a histogram such as 0=134,1=1")
        histogram[int(key)] = int(count)
    return histogram


def _normalize_histogram(expect) -> "dict[int, int]":
    out = {0: 0, 1: 0}
    for key, count in dict(expect).items():
        if int(key) not in out or type(count) is not int or count < 0:
            raise ValueError(f"the expected projection {expect!r} is not a "
                             "histogram over the values 0 and 1")
        out[int(key)] = count
    return out


def _project_line_span(line: bytes):
    """(projected line, removed value or None, removed byte span or None)
    for one journal line; ValueError for every shape §4.1 refuses."""
    count = line.count(_HELD_KEY_BYTES)
    if count == 0:
        return line, None, None
    body = line[:-1] if line.endswith(b"\n") else line
    try:
        record = json.loads(body)
    except ValueError as exc:
        raise ValueError(f"a line carrying {PRE_EPIC_HELD_KEY} is not JSON: "
                         f"{exc}") from None
    payload = record.get("payload") if isinstance(record, dict) else None
    ident = record.get("id") if isinstance(record, dict) else None
    if not (isinstance(record, dict) and record.get("t") == "evt"
            and isinstance(payload, dict)
            and payload.get("kind") == "snapshot_accept"
            and PRE_EPIC_HELD_KEY in payload):
        raise ValueError(f"{PRE_EPIC_HELD_KEY} appears outside an "
                         f"evt/snapshot_accept payload key (id {ident!r})")
    if count != 1:
        raise ValueError(f"{PRE_EPIC_HELD_KEY} occurs {count} times in one "
                         f"line (id {ident!r})")
    value = payload[PRE_EPIC_HELD_KEY]
    if type(value) is not int or value not in (0, 1):
        raise ValueError(f"{PRE_EPIC_HELD_KEY} is {value!r}, not an integer "
                         f"0 or 1 (id {ident!r})")
    matches = list(_HELD_TOKEN.finditer(body))
    if len(matches) != 1:
        raise ValueError(f"{PRE_EPIC_HELD_KEY} is not in the journal's compact "
                         f"form (id {ident!r})")
    start, end = matches[0].span()
    if start > 0 and body[start - 1:start] == b",":
        start -= 1
    elif body[end:end + 1] == b",":
        end += 1
    projected = body[:start] + body[end:]
    expected = dict(record)
    expected["payload"] = {k: v for k, v in payload.items()
                           if k != PRE_EPIC_HELD_KEY}
    try:
        reparsed = json.loads(projected)
    except ValueError as exc:
        raise ValueError(f"the projected line does not parse (id {ident!r}): "
                         f"{exc}") from None
    if reparsed != expected:
        raise ValueError(f"the projected line is not the record minus "
                         f"{PRE_EPIC_HELD_KEY} (id {ident!r})")
    return projected + line[len(body):], value, (start, end)


def _project_journal_line(line: bytes) -> "tuple[bytes, int | None]":
    """#888 S1 §4.1's one projection of one journal line: an evt/
    snapshot_accept line loses exactly its `"weekly_observation_held":<v>`
    token and one adjacent comma, every other byte unchanged; any other line
    carrying the key's token refuses (ValueError). Returns (line, removed
    value), the line unchanged and None when it holds no token."""
    projected, value, _span = _project_line_span(line)
    return projected, value


def _journal_files(journal: pathlib.Path):
    """(relative path, path) of every regular file under `journal`, the
    segment-summary sidecar excluded; a symlink or special file raises."""
    journal = pathlib.Path(journal)
    files, excluded = [], []
    for walk_root, directories, names in os.walk(journal, followlinks=False):
        directories.sort()
        for name in list(directories):
            if os.path.islink(os.path.join(walk_root, name)):
                raise ValueError(f"symlink in the journal: "
                                 f"{os.path.join(walk_root, name)}")
            if pathlib.Path(walk_root) == journal and name == _SEGMENT_SIDECAR:
                directories.remove(name)
                excluded.append(name)
        for name in sorted(names):
            path = pathlib.Path(walk_root) / name
            rel = path.relative_to(journal).as_posix()
            if rel == _SEGMENT_SIDECAR:
                excluded.append(rel)
                continue
            if not stat.S_ISREG(os.lstat(path).st_mode):
                raise ValueError(f"not a regular file in the journal: {path}")
            files.append((rel, path))
    return files, excluded


def _project_journal(src: pathlib.Path, dst: pathlib.Path,
                     expect: "dict[int, int]") -> dict:
    """#888 S1 §4.1: the projected copy of journal `src` at the new directory
    `dst`. Every `*.jsonl` segment is read and projected line by line; the
    removed values must equal `expect` exactly before anything is written.
    Unchanged segments and the other carriers are cloned byte for byte; the
    segment-summary sidecar is never copied. Returns the projection receipt:
    each segment's sha256 and size before and after, and each changed line's
    file, line number, id, removed value and byte range."""
    src, dst = pathlib.Path(src), pathlib.Path(dst)
    expected = _normalize_histogram(expect)
    files, excluded = _journal_files(src)
    histogram = {0: 0, 1: 0}
    changes, plan = [], {}
    for rel, path in files:
        if not rel.endswith(".jsonl"):
            continue
        _job_check_stop()
        digest, offset, edits = hashlib.sha256(), 0, 0
        with open(path, "rb") as fh:
            for number, line in enumerate(fh, start=1):
                digest.update(line)
                try:
                    _new, value, span = _project_line_span(line)
                except ValueError as exc:
                    raise ValueError(f"journal {rel} line {number}: "
                                     f"{exc}") from None
                if value is not None:
                    histogram[value] += 1
                    edits += 1
                    changes.append({
                        "file": rel, "line": number,
                        "id": json.loads(line).get("id"), "value": value,
                        "byteRange": [offset + span[0], offset + span[1]]})
                offset += len(line)
        plan[rel] = {"file": rel, "changedLines": edits,
                     "before": {"sha256": digest.hexdigest(), "size": offset}}
    if histogram != expected:
        raise ValueError(
            f"the projection histogram 0={histogram[0]},1={histogram[1]} is "
            f"not the expected 0={expected[0]},1={expected[1]}; nothing was "
            "written")
    dst.mkdir(exist_ok=False)
    copied = []
    for rel, path in files:
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        entry = plan.get(rel)
        if entry is None or not entry["changedLines"]:
            _clone_or_copy2(str(path), str(target))
            if entry is None:
                copied.append(rel)
            else:
                entry["after"] = dict(entry["before"])
            continue
        _job_check_stop()
        digest, size = hashlib.sha256(), 0
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with open(path, "rb") as fh, os.fdopen(fd, "wb") as out:
            for line in fh:
                projected, _value, _span = _project_line_span(line)
                out.write(projected)
                digest.update(projected)
                size += len(projected)
            out.flush()
            os.fsync(out.fileno())
        entry["after"] = {"sha256": digest.hexdigest(), "size": size}
    return {"schemaVersion": 1, "key": PRE_EPIC_HELD_KEY,
            "expected": {str(k): v for k, v in expected.items()},
            "histogram": {str(k): v for k, v in histogram.items()},
            "segments": [plan[rel] for rel in sorted(plan)],
            "changes": changes, "copied": sorted(copied),
            "excluded": sorted(excluded)}


def _pre_epic_verify_source(src: pathlib.Path, checkpoint_path, *,
                            rehearsal: bool) -> dict:
    """#888 S1 §4.1 source identity. A bundle clone is verified against #937's
    P0 extracted checkpoint (`--source-checkpoint`): the original detached
    bundle's seal read-only first, then the resume path's image-internal
    inventory, fingerprint and content digest (`_p0_resume_verify`), never
    the outer bundle's inodes. Under `--rehearsal` a plain directory with no
    checkpoint is `synthetic`, recorded with its own fingerprint and digest."""
    src = pathlib.Path(src).expanduser().resolve()
    if checkpoint_path is None:
        if not rehearsal:
            raise ValueError("--source-checkpoint (#937's P0 extracted "
                             "checkpoint) is required unless --rehearsal")
        return {"kind": "synthetic", "path": str(src), "checkpoint": None,
                "fingerprint": _fixture_source_fingerprint(src),
                "contentDigest": _content_digest(src), "verification": None}
    si = _soak_image()
    path = pathlib.Path(checkpoint_path).expanduser().resolve()
    checkpoint, sha = _read_p0_checkpoint(path)
    if checkpoint["stage"] != "extracted":
        raise ValueError(f"{path} is a {checkpoint['stage']} checkpoint, not "
                         "the extracted one")
    bundle = pathlib.Path(checkpoint["bundle"])
    if not bundle.is_dir():
        raise ValueError(f"the checkpoint's original bundle {bundle} is "
                         "missing, so its seal cannot be checked")
    seal_problems = si.seal_metadata_problems(checkpoint["seal"], bundle)
    if seal_problems:
        raise ValueError(f"the original bundle {bundle} does not match its "
                         "seal: " + "; ".join(seal_problems))
    record = {}
    _p0_resume_verify(types.SimpleNamespace(si=si, canonical_root=src),
                      checkpoint, record)
    verification = record["resumeVerification"]
    return {"kind": "bundleClone", "path": str(src),
            "checkpoint": {"path": str(path), "sha256": sha,
                           "stage": checkpoint["stage"],
                           "bundle": str(bundle),
                           "sealSha256": checkpoint["seal"].get("sealSha256")},
            "fingerprint": verification["fingerprint"],
            "contentDigest": verification["digest"]["sha256"],
            "verification": verification}


def _pre_epic_source_fingerprint(source: dict) -> str:
    """The source fingerprint re-taken the way `source` recorded it."""
    path = pathlib.Path(source["path"])
    if source["kind"] == "bundleClone":
        return _image_fixture_fingerprint(path)
    return _fixture_source_fingerprint(path)


def _pre_epic_copy_inputs(src: pathlib.Path, staging: pathlib.Path) -> dict:
    """#888 S1 §4.1's copy (inputs only): `claude/`, every `codex-*/` and
    `home/` without the generated hook documents, and `data/config.json`
    with its bytes. The journal is copied by `_project_journal`; nothing
    else under `data/` (stores, WAL, locks, logs) is copied."""
    src, staging = pathlib.Path(src), pathlib.Path(staging)
    for walk_root, directories, files in os.walk(src, followlinks=False):
        for name in (*directories, *files):
            if (pathlib.Path(walk_root) / name).is_symlink():
                raise ValueError(f"the source contains a symlink: "
                                 f"{pathlib.Path(walk_root) / name}")
    codex = sorted(p.name for p in src.glob("codex-*") if p.is_dir())
    if not (src / "claude").is_dir() or not codex:
        raise ValueError("the source needs Claude and Codex source roots")
    if not (src / "data" / "config.json").is_file():
        raise ValueError("the source has no data/config.json")
    excluded = []

    def ignore_generated(directory, names):
        relative = pathlib.Path(directory).relative_to(src)
        skip = set()
        if relative == pathlib.Path("home/.claude") and "settings.json" in names:
            skip.add("settings.json")
        if relative.parent == pathlib.Path(".") and \
                relative.name.startswith("codex-"):
            skip |= {"hooks.json", "config.toml"} & set(names)
        excluded.extend((relative / name).as_posix() for name in sorted(skip))
        return skip

    roots = ["claude", *codex] + (["home"] if (src / "home").is_dir() else [])
    for name in roots:
        shutil.copytree(src / name, staging / name, ignore=ignore_generated,
                        copy_function=_clone_or_copy2)
    _clone_or_copy2(str(src / "data" / "config.json"),
                    str(staging / "data" / "config.json"))
    left = sorted(p.name for p in src.iterdir()
                  if p.name not in (*roots, "data"))
    left_data = sorted(p.name for p in (src / "data").iterdir()
                       if p.name not in ("journal", "config.json"))
    return {"copied": [*roots, "data/config.json", "data/journal"],
            "generatedHooksExcluded": sorted(excluded),
            "notCopied": left + [f"data/{name}" for name in left_data]}


def _pre_epic_scratch_root(parent: pathlib.Path, name: str,
                           journal: "pathlib.Path | None",
                           config_bytes: bytes) -> pathlib.Path:
    """A new scratch fixture under `parent` for one baseline command: empty
    provider roots, `journal` cloned without its sidecar (or empty) and the
    given config bytes."""
    root = pathlib.Path(tempfile.mkdtemp(prefix=f"{name}-", dir=parent))
    for directory in ("claude/projects", "codex-scratch/sessions", "home",
                      "data"):
        (root / directory).mkdir(parents=True)
    if journal is None:
        (root / "data" / "journal").mkdir()
    else:
        shutil.copytree(
            journal, root / "data" / "journal",
            ignore=lambda d, names: {_SEGMENT_SIDECAR} & set(names)
            if pathlib.Path(d) == pathlib.Path(journal) else set(),
            copy_function=_clone_or_copy2)
    (root / "data" / "config.json").write_bytes(config_bytes)
    return root


def _pre_epic_command(binary: pathlib.Path, root: pathlib.Path, argv,
                      *, timeout=None):
    """One baseline command on fixture `root`: (completed, seconds)."""
    started = time.monotonic()
    done = _launch_run(
        [str(binary), *argv], env=_fixture_env(root, production_shaped=True),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        errors="replace", timeout=timeout)
    return done, round(time.monotonic() - started, 3)


def _pre_epic_replay_oracle(binary: pathlib.Path, *,
                            source_journal: pathlib.Path,
                            projected_journal: pathlib.Path,
                            config_bytes: bytes, scratch_parent: pathlib.Path,
                            red_required: bool) -> dict:
    """#888 S1 §4.1: the baseline's own verdict. With a non-empty histogram,
    `db rebuild --db stats --json` on a scratch clone of the unprojected
    journal must refuse with the unknown-column message (RED); on the
    projected copy it must exit 0 with `malformed` 0 and no journal
    conflicts or protocol violations (GREEN). Anything else refuses
    (ValueError naming the reason). The scratch is always removed."""
    result = {"command": list(_PRE_EPIC_REBUILD)}
    roots = []
    try:
        if red_required:
            root = _pre_epic_scratch_root(scratch_parent, "red", source_journal,
                                          config_bytes)
            roots.append(root)
            done, seconds = _pre_epic_command(
                binary, root, _PRE_EPIC_REBUILD,
                timeout=STATS_INDEX_REBUILD_TIMEOUT_SECONDS)
            result["red"] = {"exitCode": done.returncode,
                             "durationSeconds": seconds,
                             "stderrTail": done.stderr[-2000:]}
            if done.returncode == 0 or _PRE_EPIC_RED_MESSAGE not in done.stderr:
                raise ValueError(
                    "the baseline's RED replay of the unprojected journal did "
                    f"not refuse with '{_PRE_EPIC_RED_MESSAGE}' (exit "
                    f"{done.returncode}): {done.stderr[-500:]!r}")
        else:
            result["red"] = {"skipped": "the expected projection is empty"}
        root = _pre_epic_scratch_root(scratch_parent, "green",
                                      projected_journal, config_bytes)
        roots.append(root)
        done, seconds = _pre_epic_command(
            binary, root, _PRE_EPIC_REBUILD,
            timeout=STATS_INDEX_REBUILD_TIMEOUT_SECONDS)
        green = {"exitCode": done.returncode, "durationSeconds": seconds,
                 "stderrTail": done.stderr[-2000:]}
        result["green"] = green
        if done.returncode != 0:
            raise ValueError(f"the baseline's GREEN replay of the projected "
                             f"journal exited {done.returncode}: "
                             f"{done.stderr[-500:]!r}")
        try:
            document = _strict_json(done.stdout.encode())
        except ValueError as exc:
            raise ValueError(f"the baseline's GREEN replay printed no JSON "
                             f"document: {exc}") from None
        malformed = document.get("malformed")
        conflicts = document.get("journalConflicts")
        violations = document.get("journalProtocolViolations")
        green.update({"malformed": malformed,
                      "segmentsRead": document.get("segmentsRead"),
                      "linesFolded": document.get("linesFolded"),
                      "journalConflicts": conflicts,
                      "journalProtocolViolations": violations})
        problems = []
        if type(malformed) is not int or malformed != 0:
            problems.append(f"malformed is {malformed!r}, not 0")
        if conflicts != []:
            problems.append(f"journalConflicts is {conflicts!r}")
        if violations != []:
            problems.append(f"journalProtocolViolations is {violations!r}")
        if problems:
            raise ValueError("the baseline's GREEN replay of the projected "
                             "journal is not clean: " + "; ".join(problems))
    finally:
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)
    return result


def _journal_sizes(journal: pathlib.Path) -> "dict[str, int]":
    files, _excluded = _journal_files(journal)
    return {rel: path.stat().st_size for rel, path in files
            if rel.endswith(".jsonl")}


def _journal_appends(journal: pathlib.Path,
                     before: "dict[str, int]") -> "list[dict]":
    """Lines the baseline appended to the journal since `before` (§4.1):
    segment, offset range, sha256, line count and record kinds. A segment
    that shrank or vanished refuses."""
    after = _journal_sizes(journal)
    missing = sorted(set(before) - set(after))
    if missing:
        raise ValueError(f"journal segment(s) vanished during normalization: "
                         f"{missing}")
    appends = []
    for rel in sorted(after):
        start, end = before.get(rel, 0), after[rel]
        if end < start:
            raise ValueError(f"journal segment {rel} shrank during "
                             "normalization")
        if end == start:
            continue
        with open(pathlib.Path(journal) / rel, "rb") as fh:
            fh.seek(start)
            data = fh.read(end - start)
        kinds = set()
        for line in data.splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                kinds.add("<unparseable>")
                continue
            payload = record.get("payload") if isinstance(record, dict) else None
            kind = payload.get("kind") if isinstance(payload, dict) else None
            kinds.add(f"{record.get('t') if isinstance(record, dict) else None}"
                      f"/{kind}")
        appends.append({"file": rel, "offsets": [start, end],
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "lines": len(data.splitlines()),
                        "kinds": sorted(kinds)})
    return appends


def _pre_epic_normalize(binary: pathlib.Path, staging: pathlib.Path) -> dict:
    """#888 S1 §4.1's fresh-store normalization by the baseline, in staging:
    save config.json's bytes, apply the offline configuration, set
    `conversation.retention_days` to 0, run `db rebuild --db stats --json`
    and `cache-sync --rebuild --source all`, restore the original bytes on
    success and on failure, checkpoint every store and remove the sidecar
    the rebuild wrote. No retention stamp is written. Returns the record."""
    staging = pathlib.Path(staging)
    data = staging / "data"
    config_path = data / "config.json"
    original = config_path.read_bytes()
    journal = data / "journal"
    sizes = _journal_sizes(journal)
    env = _fixture_env(staging, production_shaped=True)
    record = {"configSha256": hashlib.sha256(original).hexdigest(),
              "commands": []}
    try:
        _set_offline_config(env, binary)
        config = _strict_json(config_path.read_bytes())
        if not isinstance(config, dict) or not isinstance(
                config.setdefault("conversation", {}), dict):
            raise ValueError("the fixture's conversation config is not an "
                             "object")
        config["conversation"]["retention_days"] = 0
        config_path.write_text(json.dumps(config, sort_keys=True) + "\n")
        for argv in (_PRE_EPIC_REBUILD, _PRE_EPIC_CACHE_REBUILD):
            done, seconds = _pre_epic_command(binary, staging, argv)
            entry = {"argv": list(argv), "exitCode": done.returncode,
                     "durationSeconds": seconds,
                     "stderrTail": done.stderr[-2000:]}
            if argv == _PRE_EPIC_REBUILD and done.returncode == 0:
                with contextlib.suppress(ValueError):
                    entry["result"] = _strict_json(done.stdout.encode())
            record["commands"].append(entry)
            if done.returncode != 0:
                raise RuntimeError(
                    f"the baseline's {' '.join(argv[:2])} failed during F44 "
                    f"normalization (exit {done.returncode}): "
                    f"{done.stderr[-1500:]}")
    finally:
        config_path.write_bytes(original)
    record["configRestored"] = config_path.read_bytes() == original
    if not record["configRestored"]:
        raise RuntimeError("the fixture's config.json bytes were not restored")
    record["checkpoint"] = _checkpoint_stores(data)
    sidecar = journal / _SEGMENT_SIDECAR
    record["sidecarRemoved"] = os.path.lexists(sidecar)
    if sidecar.is_dir() and not sidecar.is_symlink():
        shutil.rmtree(sidecar)
    elif record["sidecarRemoved"]:
        sidecar.unlink()
    record["journalAppends"] = _journal_appends(journal, sizes)
    return record


def _store_schema(data_dir: pathlib.Path) -> dict:
    """Each store's `user_version`, `schema_migrations` names and every
    table's columns (read-only); None for a missing store."""
    out = {}
    for name in PRE_EPIC_HEADS:
        path = pathlib.Path(data_dir) / name
        if not path.is_file():
            out[name] = None
            continue
        conn = sqlite3.connect(
            f"file:{urllib.parse.quote(str(path))}?mode=ro", uri=True)
        try:
            tables = {}
            for (table,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name"):
                tables[table] = [row[1] for row in conn.execute(
                    f'PRAGMA table_info("{table}")')]
            migrations = (sorted(row[0] for row in conn.execute(
                "SELECT name FROM schema_migrations"))
                if "schema_migrations" in tables else None)
            out[name] = {
                "userVersion": conn.execute(
                    "PRAGMA user_version").fetchone()[0],
                "migrations": migrations, "tables": tables}
        finally:
            conn.close()
    return out


def _pre_epic_fresh_schema(binary: pathlib.Path,
                           scratch_parent: pathlib.Path) -> dict:
    """The baseline's fresh-store schema (§4.1 verification), read from a
    scratch fresh install by the baseline: the normalization's two commands
    on an empty fixture. The scratch is removed."""
    root = _pre_epic_scratch_root(scratch_parent, "fresh", None, b"{}\n")
    try:
        for argv in (_PRE_EPIC_REBUILD, _PRE_EPIC_CACHE_REBUILD):
            done, _seconds = _pre_epic_command(binary, root, argv)
            if done.returncode != 0:
                raise RuntimeError(
                    f"the baseline's fresh install ({' '.join(argv[:2])}) "
                    f"failed (exit {done.returncode}): {done.stderr[-1500:]}")
        return _store_schema(root / "data")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _pre_epic_verification_problems(data_dir: pathlib.Path, reference: dict,
                                    *, rehearsal: bool) -> "list[str]":
    """#888 S1 §4.1's verification before F44 is finalized: the baseline
    heads, each store's migration ledger and every table's columns equal to
    the baseline's fresh install (`reference`), no post-epic column, an
    `ok` integrity check, no segment-summary sidecar, the four provider
    tables non-empty, and (unless a rehearsal) a production-size
    conversations.db. Returns every problem."""
    data_dir = pathlib.Path(data_dir)
    try:
        actual = _store_schema(data_dir)
    except sqlite3.Error as exc:
        return [f"the stores are unreadable: {exc}"]
    problems = []
    for name, head in PRE_EPIC_HEADS.items():
        store, want = actual.get(name), (reference or {}).get(name)
        if store is None:
            problems.append(f"{name} is missing")
            continue
        label = "stats index epoch" if name == "stats.db" else "user_version"
        if store["userVersion"] != head:
            problems.append(f"{name} {label} is {store['userVersion']}, not "
                            f"{head}")
        for table, columns in sorted(store["tables"].items()):
            if PRE_EPIC_HELD_KEY in columns:
                problems.append(f"{name} table {table} carries the post-epic "
                                f"column {PRE_EPIC_HELD_KEY}")
        if want is None:
            problems.append(f"the baseline's fresh install has no {name}")
        else:
            if store["migrations"] != want["migrations"]:
                problems.append(f"{name}'s schema_migrations ledger differs "
                                "from the baseline registry")
            for table in sorted(set(store["tables"]) | set(want["tables"])):
                if store["tables"].get(table) != want["tables"].get(table):
                    problems.append(
                        f"{name} table {table} has columns "
                        f"{store['tables'].get(table)}, not the baseline's "
                        f"{want['tables'].get(table)}")
        conn = sqlite3.connect(
            f"file:{urllib.parse.quote(str(data_dir / name))}?mode=ro",
            uri=True)
        try:
            check = [row[0] for row in conn.execute("PRAGMA integrity_check")]
        finally:
            conn.close()
        if check != ["ok"]:
            problems.append(f"{name} integrity_check: {check[:5]}")
    if os.path.lexists(data_dir / "journal" / _SEGMENT_SIDECAR):
        problems.append(f"data/journal/{_SEGMENT_SIDECAR} remains after "
                        "normalization")
    for name, table in _PRE_EPIC_NONEMPTY:
        store = actual.get(name)
        if store is None or table not in store["tables"]:
            problems.append(f"{name} has no {table} table")
            continue
        conn = sqlite3.connect(
            f"file:{urllib.parse.quote(str(data_dir / name))}?mode=ro",
            uri=True)
        try:
            rows = conn.execute(
                f'SELECT EXISTS (SELECT 1 FROM "{table}")').fetchone()[0]
        finally:
            conn.close()
        if not rows:
            problems.append(f"{name} table {table} is empty")
    size = (data_dir / "conversations.db").stat().st_size if (
        data_dir / "conversations.db").exists() else 0
    if not rehearsal and size < MIN_PRODUCTION_CONVERSATION_BYTES:
        problems.append(f"conversations.db is {size} bytes, below the "
                        f"{MIN_PRODUCTION_CONVERSATION_BYTES}-byte production "
                        "minimum")
    return problems


def _rename_exclusive(src: pathlib.Path, dst: pathlib.Path) -> None:
    """renamex_np(2) with RENAME_EXCL: `dst` existing refuses (EEXIST)."""
    if sys.platform != "darwin":
        raise OSError(errno.ENOTSUP, "renamex_np(2) needs macOS")
    rename = _soak_image()._libc().renamex_np
    rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(os.fsencode(str(src)), os.fsencode(str(dst)), _RENAME_EXCL) != 0:
        err = ctypes.get_errno() or errno.EIO
        raise OSError(err, f"renamex_np({src}, {dst}, RENAME_EXCL) failed: "
                           f"{os.strerror(err)}")


def _prepare_pre_epic_fixture(args) -> pathlib.Path:
    """`--prepare-pre-epic-fixture` (#888 S1 §4.1): build F44 at `--output`
    from the read-only source `--fixture-copy`, write its provenance receipt
    exclusively at `--receipt`, and return the receipt's path. Staging is a
    sibling of F44; F44 is published by a no-clobber rename and never
    written again."""
    rehearsal = bool(getattr(args, "rehearsal", False))
    if getattr(args, "work_root", None) is None:
        raise ValueError("--prepare-pre-epic-fixture requires --work-root")
    if not rehearsal and getattr(args, "job_deadline", None) is None:
        raise ValueError("a certifying F44 runs inside the long-job envelope "
                         "(--job-deadline, --job-min-seconds); pass "
                         "--rehearsal for a non-certifying fixture")
    src = pathlib.Path(args.fixture_copy).expanduser().absolute()
    output = pathlib.Path(args.output).expanduser().absolute()
    receipt_path = pathlib.Path(args.receipt).expanduser().absolute()
    work_root = pathlib.Path(args.work_root).expanduser().resolve()
    checkpoint = getattr(args, "source_checkpoint", None)
    expect = _normalize_histogram(args.expect_projection)
    if not src.is_dir():
        raise ValueError(f"--fixture-copy {src} is not a directory")
    if not output.parent.is_dir():
        raise ValueError(f"F44's parent {output.parent} does not exist")
    for label, path in (("--output", output), ("--receipt", receipt_path)):
        if work_root not in pathlib.Path(os.path.realpath(path)).parents:
            raise ValueError(f"{label} {path} is not inside --work-root "
                             f"{work_root}")
    staging = output.parent / f".{output.name}.staging-{secrets.token_hex(6)}"
    _require_disjoint_paths(
        inputs=[src, *([checkpoint] if checkpoint is not None else [])],
        outputs=[output, receipt_path, staging])
    tmp = work_root / "tmp" / PRE_EPIC_JOB_STEP
    tmp.mkdir(parents=True, exist_ok=True)
    # The job holds the host lock from before the first hash or copy until
    # its verified teardown; the receipt names it and its record binds the
    # receipt (§4.10, §4.11).
    with _job_context(args, step=PRE_EPIC_JOB_STEP, work_root=work_root,
                      preflight=_job_preflight(
                          browser=False, candidate_sha=None,
                          fixture=src)) as job:
        source = _pre_epic_verify_source(src, checkpoint, rehearsal=rehearsal)
        receipt = {"schemaVersion": 1, "kind": PRE_EPIC_FIXTURE_KIND,
                   "certifying": not rehearsal, "startedAt": _utc_now(),
                   "baselineSha": PRE_EPIC_BASELINE, "source": source,
                   "job": None if job is None else {
                       "jobId": job.job_id, "workRoot": str(work_root)}}
        staging.mkdir()
        try:
            built = _build_pre_epic_fixture(
                src, staging, output, receipt_path, tmp, checkpoint, expect,
                source, receipt, rehearsal=rehearsal)
        finally:
            # Staging is this run's own directory: gone after the rename,
            # and removed when the build refuses part-way.
            if staging.is_dir() and not staging.is_symlink():
                shutil.rmtree(staging)
        if job is not None:
            job.record_output(built, _sha256_path(built))
    return built


def _build_pre_epic_fixture(src, staging, output, receipt_path, tmp,
                            checkpoint, expect, source, receipt, *,
                            rehearsal) -> pathlib.Path:
    """`_prepare_pre_epic_fixture`'s steps inside its new staging root."""
    (staging / "data").mkdir()
    receipt["copy"] = _pre_epic_copy_inputs(src, staging)
    receipt["projection"] = _project_journal(
        src / "data" / "journal", staging / "data" / "journal", expect)
    if _pre_epic_source_fingerprint(source) != source["fingerprint"]:
        raise ValueError("the source fingerprint changed during the copy")
    scratch = pathlib.Path(tempfile.mkdtemp(prefix="baseline-", dir=tmp))
    try:
        checkout = materialize_checkout_ref(PRE_EPIC_BASELINE,
                                            scratch / "checkout")
        binary = checkout / "bin" / "cctally"
        receipt["replay"] = _pre_epic_replay_oracle(
            binary, source_journal=src / "data" / "journal",
            projected_journal=staging / "data" / "journal",
            config_bytes=(staging / "data" / "config.json").read_bytes(),
            scratch_parent=tmp, red_required=sum(expect.values()) > 0)
        normalization = _pre_epic_normalize(binary, staging)
        reference = _pre_epic_fresh_schema(binary, tmp)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    receipt["journalAppends"] = normalization.pop("journalAppends")
    receipt["normalization"] = normalization
    problems = _pre_epic_verification_problems(
        staging / "data", reference, rehearsal=rehearsal)
    if problems:
        raise ValueError("F44 verification refused: " + "; ".join(problems))
    receipt["verification"] = {"heads": dict(PRE_EPIC_HEADS),
                               "baselineFreshSchema": reference,
                               "problems": problems}
    r0 = _population_capture(staging / "data", staging)
    problems = _population_problems("F44 R0", r0, r0)
    if problems:
        raise ValueError("; ".join(problems))
    receipt["r0"] = r0
    receipt["exclusions"] = {
        "generatedHooks": receipt["copy"]["generatedHooksExcluded"],
        "sidecar": {"copied": False,
                    "removedAfterNormalization": normalization["sidecarRemoved"]}}
    _create_exclusive_json(staging / _NORMALIZED_MARKER, {
        "schemaVersion": 1, "root": str(staging.resolve()),
        "fixtureSourceFingerprint": source["fingerprint"]})
    _rename_exclusive(staging, output)
    final = output.resolve()
    _refuse_surviving_foreign_corpus(final)
    _fixture_marker_roots(final)
    inventory = _tree_inventory(final)
    receipt["fixture"] = {"path": str(final),
                          "fingerprint": _fixture_source_fingerprint(final),
                          "contentDigest": _digest_of_inventory(inventory),
                          "inventory": inventory}
    receipt["finishedAt"] = _utc_now()
    _create_exclusive_json(receipt_path, receipt)
    return receipt_path


def _load_fixture_receipt(path: pathlib.Path, fixture_copy: pathlib.Path, *,
                          rehearsal: bool) -> "tuple[dict, str]":
    """#888 S1 §4.6 input binding: the F44 receipt at `path`, loaded strictly,
    and its SHA-256. Its F44 path must equal `fixture_copy` resolved, its
    fingerprint and content digest must equal values recomputed now, and it
    must be certifying unless `rehearsal`. Anything else raises ValueError."""
    raw = pathlib.Path(path).expanduser().read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    document = _strict_json(raw)
    if (not isinstance(document, dict) or document.get("schemaVersion") != 1
            or document.get("kind") != PRE_EPIC_FIXTURE_KIND):
        raise ValueError(f"{path} is not a schemaVersion 1 "
                         f"{PRE_EPIC_FIXTURE_KIND} receipt")
    fixture = document.get("fixture")
    if not isinstance(fixture, dict):
        raise ValueError(f"{path} records no fixture")
    copy = pathlib.Path(fixture_copy).expanduser().resolve()
    if fixture.get("path") != str(copy):
        raise ValueError(f"{path} describes F44 at {fixture.get('path')}, not "
                         f"--fixture-copy {copy}")
    if document.get("certifying") is not True and not rehearsal:
        raise ValueError(f"{path} is a non-certifying (rehearsal) F44 receipt; "
                         "only a --rehearsal run accepts it")
    if _fixture_source_fingerprint(copy) != fixture.get("fingerprint"):
        raise ValueError(f"F44 {copy}'s fingerprint differs from its receipt's")
    if _content_digest(copy) != fixture.get("contentDigest"):
        raise ValueError(f"F44 {copy}'s content digest differs from its "
                         "receipt's")
    job = document.get("job")
    if job is None:
        if not rehearsal:
            raise ValueError(f"{path} names no job record, so its "
                             "eligibility cannot be shown")
    elif not isinstance(job, dict) or not isinstance(job.get("workRoot"), str):
        raise ValueError(f"{path}'s job binding is malformed")
    else:
        problems = _eligibility_problems(job["workRoot"],
                                         job_id=job.get("jobId"),
                                         artifact_sha256=sha)
        if problems:
            raise ValueError(f"{path} is not eligible: " + "; ".join(problems))
    return document, sha


# -- #888 S1 §4.10, §4.11: the long-job envelope and evidence binding ----------

JOB_RECORD_KIND = "jobRecord"
PRODUCER_RECORD_KIND = "producerRecord"
JOB_TEARDOWNS = ("clean", "deadlineStop", "uncertain")
INVALIDATION_REASONS = ("overlap", "boundaryMismatch", "armFailure",
                        "superseded")
#: The teardown allowance before a job's deadline (§4.11).
JOB_TEARDOWN_ALLOWANCE_SECONDS = 600
#: Foreign-load samples during a measured interval (§4.11, diagnostics only).
JOB_SAMPLE_SECONDS = 30
#: TERM grace, then KILL, for one teardown pass (one shared budget).
JOB_TERM_GRACE_SECONDS = 10
JOB_KILL_SECONDS = 5
#: Where a job's children register their identities: the job's
#: `W/jobs/<job>.procs`, inherited by every child so a nested harness
#: process (an `--execute-regime` child) registers its own launches too.
JOB_PROCS_ENV = "CCTALLY_BENCH_JOB_PROCS"
#: The job's `W/tmp/<step>/`, inherited by every child the same way, so a
#: nested harness process keeps its fixture commands' and its own temporary
#: files in W (§4.11, §4.12).
JOB_TMP_ENV = "CCTALLY_BENCH_JOB_TMP"
#: The variables a job routes to its `W/tmp/<step>/` (§4.11).
_JOB_TMP_VARS = ("TMPDIR", "SQLITE_TMPDIR")
#: Provider-root overrides a fixture command must never inherit (§4.11): the
#: roots the candidate's ingest legs read besides CLAUDE_CONFIG_DIR,
#: CODEX_HOME and HOME, which `_fixture_env` sets.
_PROVIDER_ROOT_OVERRIDES = ("ANTIGRAVITY_DATA_DIR", "CLAUDE_PROJECTS_DIR",
                            "CLAUDE_SETTINGS_PATH", "CLAUDE_JSON_PATH")
_JOB_STEP = re.compile(r"[a-z0-9][a-z0-9-]*")
_JOB_ID = re.compile(r"[a-z0-9][a-z0-9-]*-\d{8}T\d{6}Z")
_RUNNER_MODULES = {}


class JobDeadline(RuntimeError):
    """The long job's stop flag is set: the deadline less the teardown
    allowance has passed, so no new work starts."""


class JobRefused(ValueError):
    """A long job refused before any work (§4.11): a busy host lock, a
    screen that is cut off or not healthy, or a preflight problem. A setup
    problem, so a paired or `--compare` run grades it `invalid`, exit 2
    (§4.14), and the producer and F44 report it as a refusal, exit 2."""


def _runner_module(name: str):
    """A runner module of this checkout's bin/ (its process primitives and
    its host screen), loaded once; the job's process ownership and host
    screen are the runner's own, never re-implemented here."""
    if name not in _RUNNER_MODULES:
        bindir = str(REPO / "bin")
        if bindir not in sys.path:
            sys.path.insert(0, bindir)
        _RUNNER_MODULES[name] = importlib.import_module(name)
    return _RUNNER_MODULES[name]


def _runner_process():
    return _runner_module(
        "_lib_runner_process")  # mirror-private-ok: runner tooling the mirror leaves out


def _runner_host():
    return _runner_module(
        "_lib_runner_host")  # mirror-private-ok: runner tooling the mirror leaves out


def _job_host_lock() -> int:
    """The runner host lock, taken at once or refused (§4.11)."""
    return _soak_image().acquire_host_lock(wait_s=0)


def _job_release_lock(fd: int) -> None:
    os.close(fd)


def _job_host_screen() -> dict:
    """One strict host-screen document from the runner's own sampler."""
    rh = _runner_host()
    return rh.screen_host(
        "strict", install_dir=rh.INSTALL_DIR,
        deadline_mono=time.monotonic() + rh.HOST_SCREEN_BUDGET_S + 1,
        cancelled=None)


def _job_discover(root, pgids, token):
    """`(owned identities, unknown pids)` of the runner's own discovery."""
    return _runner_process().discover_partial(root, pgids, token)


def _append_registry_line(path, ident, argv, by: str) -> None:
    """One `{pid, startUs, at, argv0, by}` line, appended and synced before
    the registered child's start barrier opens."""
    line = (json.dumps({"pid": ident.pid, "startUs": ident.start_us,
                        "at": _utc_now(), "argv0": str(argv[0]), "by": by},
                       sort_keys=True) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def _job_popen(launched, *, text, encoding, errors, bufsize):
    """`launched.popen` with `subprocess.Popen`'s text mode emulated, since
    the runner's spawn hands back byte pipes."""
    popen = launched.popen
    if text:
        encoding = encoding or locale.getpreferredencoding(False)
        errors = errors or "strict"
        if popen.stdin is not None:
            popen.stdin = io.TextIOWrapper(
                popen.stdin, encoding=encoding, errors=errors,
                line_buffering=bufsize == 1, write_through=True)
        for name in ("stdout", "stderr"):
            stream = getattr(popen, name)
            if stream is not None:
                setattr(popen, name, io.TextIOWrapper(
                    stream, encoding=encoding, errors=errors))
        popen.text_mode = True
    return popen


def _route_job_tmp(env: dict, tmp: pathlib.Path) -> None:
    """Keep a job child's temporary files in W (§4.11, §4.12): a TMPDIR or
    SQLITE_TMPDIR already under the job's work root (a step's own
    `W/tmp/<name>/`, a clone's `tmp`) is kept; any other value, the
    operator's inherited one included, becomes the job's `W/tmp/<step>/`.
    `JOB_TMP_ENV` carries the step's directory to a nested harness."""
    tmp = pathlib.Path(tmp)
    work_root = tmp.parent.parent
    env[JOB_TMP_ENV] = str(tmp)
    for name in _JOB_TMP_VARS:
        value = env.get(name)
        resolved = (pathlib.Path(os.path.realpath(value)) if value else None)
        if resolved is None or not (resolved == work_root
                                    or work_root in resolved.parents):
            env[name] = str(tmp)


def _spawn_registered(registry, token, argv, env, cwd, kw, *, by,
                      register=None, stop=None, tmp=None):
    """Start `argv` through the runner's `spawn` with `token`, registering its
    identity in `registry` before its start barrier opens; `stop()` true at
    registration kills it before it runs (JobDeadline). With the job's
    `tmp`, the child's temporary files stay in W (`_route_job_tmp`)."""
    text = bool(kw.pop("text", False) or kw.pop("universal_newlines", False))
    encoding, errors = kw.pop("encoding", None), kw.pop("errors", None)
    text = text or encoding is not None or errors is not None
    bufsize = kw.pop("bufsize", -1)
    kw.pop("start_new_session", None)  # spawn always starts a new session
    kw.pop("close_fds", None)
    streams = {name: kw.pop(name, None) for name in ("stdin", "stdout",
                                                     "stderr")}
    pass_fds = kw.pop("pass_fds", ())
    if kw:
        raise TypeError(f"a job launch does not support {sorted(kw)}")
    child_env = dict(os.environ if env is None else env)
    child_env[JOB_PROCS_ENV] = str(registry)
    if tmp is not None:
        _route_job_tmp(child_env, tmp)

    def on_identity(ident):
        (register or functools.partial(_append_registry_line, registry))(
            ident, argv, by)
        if stop is not None and stop():
            raise JobDeadline("the job stopped while this child launched; it "
                              "was registered and is killed before it runs")

    launched = _runner_process().spawn(
        [str(a) for a in argv], child_env, None if cwd is None else str(cwd),
        token, pass_fds=tuple(pass_fds), on_identity=on_identity, **streams)
    return launched, _job_popen(launched, text=text, encoding=encoding,
                                errors=errors, bufsize=bufsize)


class _InheritedJob:
    """A harness process started inside a job (a regime child): its launches
    register in the parent job's registry with the inherited token, so the
    parent's teardown finds them; the parent owns the stop and the record.
    Its `tmp` is the parent job's `W/tmp/<step>/` (`JOB_TMP_ENV`), so its
    fixture commands and its launches keep their temporary files in W."""

    def __init__(self, registry: str, token: str):
        self.registry, self.token = registry, token
        tmp = os.environ.get(JOB_TMP_ENV)
        self.tmp = pathlib.Path(tmp) if tmp else None

    def check_stop(self) -> None:
        return None

    def spawn(self, argv, env=None, cwd=None, **kw):
        _launched, popen = _spawn_registered(
            self.registry, self.token, argv, env, cwd, kw, by="inherited",
            tmp=self.tmp)
        return popen


class _LongJob:
    """#888 S1 §4.11's envelope around one long step: the runner host lock
    taken at once, a strict host screen, a registry of every launched child,
    a watchdog that stops the job at `deadline` less the teardown allowance,
    a teardown through the runner's own discovery and identity-bound
    termination, then the exclusive job record, then the lock's release."""

    def __init__(self, *, step: str, work_root: pathlib.Path,
                 deadline: dt.datetime, min_seconds: float, preflight=None):
        if not _JOB_STEP.fullmatch(str(step)):
            raise ValueError(f"job step {step!r} is not a lowercase name")
        if deadline.tzinfo is None:
            raise ValueError("the job deadline must be an aware UTC time")
        self.step = step
        self.work_root = pathlib.Path(work_root).expanduser().resolve()
        self.deadline = deadline.astimezone(dt.timezone.utc)
        self.min_seconds = float(min_seconds)
        self.job_id = f"{step}-{_utc_stamp()}"
        self.token = secrets.token_hex(16)
        self.outputs = []
        self.samples = []
        self.jobs_dir = self.work_root / "jobs"
        self.registry = self.jobs_dir / f"{self.job_id}.procs"
        self.record_path = self.jobs_dir / f"{self.job_id}.json"
        self.tmp = self.work_root / "tmp" / step
        #: `preflight(job)` returns §4.11's preflight reading; it runs under
        #: the lock before any work, and its reading lands in the record.
        self._preflight = preflight
        self.preflight = None
        self._saved_tmp = None
        self._stop = threading.Event()
        self._stopped_at = None
        self._timer = None
        self._lock_fd = None
        self._acquired_at = None
        self._screen = None
        self._launched = []
        self._watchdog = None
        self._mutex = threading.Lock()

    # -- entry ------------------------------------------------------------

    def __enter__(self):
        global _ACTIVE_JOB
        if _ACTIVE_JOB is not None:
            raise ValueError("a long job is already active in this process")
        if self.min_seconds < JOB_TEARDOWN_ALLOWANCE_SECONDS:
            raise ValueError(
                f"--job-min-seconds {self.min_seconds:g} does not include the "
                f"{JOB_TEARDOWN_ALLOWANCE_SECONDS} s teardown allowance")
        window = (self.deadline - dt.datetime.now(dt.timezone.utc)
                  ).total_seconds()
        if window < self.min_seconds:
            raise ValueError(
                f"the job window ({window:.0f} s to {self.deadline:%Y-%m-%dT%H:%M:%SZ}) "
                f"is shorter than --job-min-seconds {self.min_seconds:g}")
        if not self.work_root.is_dir():
            raise ValueError(f"--work-root {self.work_root} is not a directory")
        for path in (self.registry, self.record_path):
            if os.path.lexists(path):
                raise ValueError(f"{path} exists; a job id is never reused")
        try:
            self._lock_fd = _job_host_lock()
        except _soak_image().ImageRefusal as exc:
            # A busy lock ends the job; the Mac checks again later.
            raise JobRefused(
                f"the runner host lock is unavailable: {exc}") from exc
        self._acquired_at = _utc_now()
        try:
            try:
                self._screen = _job_host_screen()
            except _runner_host().ScreenCutoff as exc:
                raise JobRefused(
                    f"the strict host screen was cut off: {exc}") from exc
            verdict = (self._screen or {}).get("verdict")
            if verdict != "healthy":
                raise JobRefused(
                    f"the strict host screen reads {verdict!r}, not healthy: "
                    f"{(self._screen or {}).get('reasons')}")
            if self._preflight is not None:
                self.preflight = self._preflight(self)
                problems = (self.preflight or {}).get("problems")
                if problems:
                    raise JobRefused("the job preflight refused: "
                                     + "; ".join(problems))
            self.jobs_dir.mkdir(exist_ok=True)
            _create_exclusive(self.registry, b"")
            self.tmp.mkdir(parents=True, exist_ok=True)
        except BaseException:
            _job_release_lock(self._lock_fd)
            self._lock_fd = None
            raise
        delay = max(0.0, (self.deadline - dt.datetime.now(dt.timezone.utc)
                          ).total_seconds() - JOB_TEARDOWN_ALLOWANCE_SECONDS)
        self._timer = threading.Timer(delay, self._expire)
        self._timer.daemon = True
        self._timer.start()
        self._route_tmp()
        _ACTIVE_JOB = self
        return self

    # -- temporary files (§4.11, §4.12: nothing outside W) ------------------

    def _route_tmp(self) -> None:
        """For the job's life, every temporary file goes to `W/tmp/<step>/`:
        the harness's own `tempfile` directories and every child, launched
        or not, through the inherited TMPDIR and SQLITE_TMPDIR."""
        self._saved_tmp = (tempfile.tempdir, {
            name: os.environ.get(name) for name in (*_JOB_TMP_VARS,
                                                    JOB_TMP_ENV)})
        tempfile.tempdir = str(self.tmp)
        for name in (*_JOB_TMP_VARS, JOB_TMP_ENV):
            os.environ[name] = str(self.tmp)

    def _restore_tmp(self) -> None:
        if self._saved_tmp is None:
            return
        tempdir, saved = self._saved_tmp
        self._saved_tmp = None
        tempfile.tempdir = tempdir
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    # -- the stop flag ----------------------------------------------------

    def _expire(self) -> None:
        """The watchdog: set the stop flag, then stop every owned process so
        a controller blocked on a child returns and meets the flag."""
        self._stopped_at = _utc_now()
        self._stop.set()
        try:
            self._watchdog = self._terminate(popens=())
        except Exception as exc:  # noqa: BLE001 - recorded; teardown decides
            self._watchdog = {"error": repr(exc)}

    def check_stop(self) -> None:
        if self._stop.is_set():
            raise JobDeadline(
                f"job {self.job_id} stopped at its deadline less the "
                f"{JOB_TEARDOWN_ALLOWANCE_SECONDS} s teardown allowance")

    def wait(self, seconds: float) -> None:
        """Sleep up to `seconds`, raising JobDeadline once the flag is set."""
        self.check_stop()
        self._stop.wait(max(0.0, seconds))
        self.check_stop()

    # -- launches ---------------------------------------------------------

    def _register(self, ident, argv, by: str) -> None:
        _append_registry_line(self.registry, ident, argv, by)

    def spawn(self, argv, env=None, cwd=None, **kw):
        """`subprocess.Popen`'s contract through the runner's `spawn`: a new
        session behind a start barrier, the job token in the environment,
        the identity registered before the barrier opens."""
        self.check_stop()
        with self._mutex:
            launched, popen = _spawn_registered(
                self.registry, self.token, argv, env, cwd, dict(kw),
                by="harness", register=self._register,
                stop=self._stop.is_set, tmp=self.tmp)
            self._launched.append(launched)
            return popen

    def record_output(self, path, sha256: str) -> None:
        """Bind an output's path and sha256 into the job record; an output
        lies under the work root."""
        resolved = pathlib.Path(os.path.realpath(path))
        if self.work_root not in resolved.parents:
            raise ValueError(f"output {resolved} is not under the work root "
                             f"{self.work_root}")
        if not isinstance(sha256, str) or not _HEX64.fullmatch(sha256):
            raise ValueError(f"output {resolved} has no sha256")
        self.outputs.append({"path": str(resolved), "sha256": sha256})

    def sample_foreign_load(self) -> dict:
        """The top processes by CPU now (diagnostics, never graded)."""
        done = subprocess.run(["ps", "-A", "-r", "-o", "pid=,pcpu=,comm="],
                              capture_output=True, text=True, errors="replace",
                              timeout=30)
        top = []
        for line in done.stdout.splitlines()[:10]:
            parts = line.split(None, 2)
            if len(parts) == 3:
                with contextlib.suppress(ValueError):
                    top.append({"pid": int(parts[0]), "cpu": float(parts[1]),
                                "command": parts[2]})
        sample = {"at": _utc_now(), "top": top, "exitCode": done.returncode}
        self.samples.append(sample)
        return sample

    @contextlib.contextmanager
    def sampling(self, interval: float = JOB_SAMPLE_SECONDS):
        """Foreign-load samples every `interval` seconds while the block runs
        (a measured interval)."""
        done = threading.Event()

        def run():
            while True:
                with contextlib.suppress(Exception):
                    self.sample_foreign_load()
                if done.wait(interval):
                    return

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            yield self
        finally:
            done.set()
            thread.join(timeout=60)

    # -- teardown ---------------------------------------------------------

    def _read_registry(self):
        rp = _runner_process()
        entries, malformed = [], 0
        for line in self.registry.read_bytes().splitlines():
            try:
                entry = json.loads(line)
                rp.Identity(int(entry["pid"]), int(entry["startUs"]))
            except (ValueError, KeyError, TypeError):
                malformed += 1
                continue
            entries.append(entry)
        return entries, malformed

    def _find(self):
        """(owned, unknown) identity sets: the registered children still the
        same process, plus the runner's discovery by recorded group and
        token; a pid whose ownership cannot be proven is unknown."""
        rp = _runner_process()
        entries, _malformed = self._read_registry()
        owned, unknown = set(), set()
        for entry in entries:
            recorded = rp.Identity(int(entry["pid"]), int(entry["startUs"]))
            try:
                current = rp.identity(recorded.pid)
            except rp.OwnershipUnknown:
                unknown.add(recorded.pid)
                continue
            if current == recorded:
                owned.add(recorded)
        root = rp.identity(os.getpid())
        found, pids = _job_discover(root, {int(e["pid"]) for e in entries},
                                    self.token)
        owned |= set(found)
        owned_pids = {ident.pid for ident in owned}
        unknown |= {int(pid) for pid in pids}
        return owned, {rp.Identity(pid, -1) for pid in unknown
                       if pid not in owned_pids}

    def _terminate(self, *, popens) -> dict:
        rp = _runner_process()
        now = time.monotonic()
        termination, timing = rp.terminate_within(
            self._find, grace_end=now + JOB_TERM_GRACE_SECONDS,
            end=now + JOB_TERM_GRACE_SECONDS + JOB_KILL_SECONDS,
            popens=popens)
        return {"at": _utc_now(),
                "survivors": sorted(i.pid for i in termination.survivors),
                "unknown": sorted(i.pid for i in termination.unknown),
                "timing": {key: None if value is None else round(value, 3)
                           for key, value in dict(timing).items()}}

    def __exit__(self, exc_type, exc, tb):
        global _ACTIVE_JOB
        if self._timer is not None:
            self._timer.cancel()
            # A watchdog pass already running finishes before the teardown.
            self._timer.join(timeout=JOB_TERM_GRACE_SECONDS
                             + JOB_KILL_SECONDS + 60)
        try:
            try:
                popens = [launched.popen for launched in self._launched
                          if launched.popen.returncode is None]
                discovery = self._terminate(popens=popens)
            except Exception as error:  # noqa: BLE001 - uncertain, recorded
                discovery = {"error": repr(error), "survivors": [],
                             "unknown": []}
            entries, malformed = self._read_registry()
            uncertain = bool(discovery.get("error") or discovery["survivors"]
                             or discovery["unknown"] or malformed)
            if uncertain:
                teardown = "uncertain"
            elif self._stop.is_set():
                teardown = "deadlineStop"
            else:
                teardown = "clean"
            if exc_type is None:
                outcome, error_text = "complete", None
            else:
                outcome, error_text = "failed", f"{exc_type.__name__}: {exc}"
            record = {
                "schemaVersion": 1, "kind": JOB_RECORD_KIND,
                "jobId": self.job_id, "step": self.step,
                "teardown": teardown, "outcome": outcome, "error": error_text,
                "workRoot": str(self.work_root),
                "lock": {"acquiredAt": self._acquired_at,
                         "releasedAt": None},
                "screen": self._screen, "preflight": self.preflight,
                "deadline": self.deadline.isoformat().replace("+00:00", "Z"),
                "minSeconds": self.min_seconds,
                "stoppedAt": self._stopped_at, "watchdog": self._watchdog,
                "samples": self.samples, "registry": entries,
                "registryMalformedLines": malformed,
                "discovery": discovery, "outputs": self.outputs}
            # The release follows the record's creation; the record carries
            # the time it was written as the release bound.
            record["lock"]["releasedAt"] = _utc_now()
            _create_exclusive_json(self.record_path, record)
        finally:
            _ACTIVE_JOB = None
            self._restore_tmp()
            if self._lock_fd is not None:
                fd, self._lock_fd = self._lock_fd, None
                _job_release_lock(fd)
        return False


def _job_context(args, *, step: str, work_root: "pathlib.Path | None",
                 preflight=None):
    """The step's `_LongJob` when `--job-deadline` is given, else a context
    yielding None (no lock, plain launches). `preflight(job)` is §4.11's
    preflight (`_job_preflight`), run under the lock before any work."""
    deadline = getattr(args, "job_deadline", None)
    if deadline is None:
        return contextlib.nullcontext(None)
    root = work_root if work_root is not None else getattr(args, "work_root",
                                                           None)
    if root is None:
        raise ValueError("--job-deadline needs --work-root")
    minimum = getattr(args, "job_min_seconds", None)
    if minimum is None:
        raise ValueError("--job-deadline needs --job-min-seconds (the step "
                         "estimate plus the 600 s teardown allowance)")
    return _LongJob(step=step, work_root=root, deadline=deadline,
                    min_seconds=minimum, preflight=preflight)


def _job_sleep(seconds: float) -> None:
    """`time.sleep` for the controller's long loops (census and sampling
    waits): inside a job it raises JobDeadline once the stop flag is set."""
    job = _active_job()
    if isinstance(job, _LongJob):
        job.wait(seconds)
    else:
        time.sleep(seconds)


def _launch(argv, env=None, cwd=None, **kw):
    """Every harness launch site: a plain `subprocess.Popen` outside a job,
    the job's registered `spawn` inside one (§4.11)."""
    job = _active_job()
    if job is None:
        if env is not None:
            kw["env"] = env
        if cwd is not None:
            kw["cwd"] = cwd
        return subprocess.Popen(argv, **kw)
    return job.spawn(argv, env, cwd, **kw)


def _launch_run(argv, **kw):
    """`subprocess.run` through `_launch`: unchanged outside a job."""
    job = _active_job()
    if job is None:
        return subprocess.run(argv, **kw)
    stdin_data = kw.pop("input", None)
    timeout = kw.pop("timeout", None)
    check = kw.pop("check", False)
    if kw.pop("capture_output", False):
        kw["stdout"] = kw["stderr"] = subprocess.PIPE
    if stdin_data is not None:
        kw["stdin"] = subprocess.PIPE
    env, cwd = kw.pop("env", None), kw.pop("cwd", None)
    proc = job.spawn(argv, env, cwd, **kw)
    try:
        stdout, stderr = proc.communicate(stdin_data, timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise
    except BaseException:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise
    done = subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
    if check:
        done.check_returncode()
    return done


# -- eligibility and the invalidation ledger (§4.10) --------------------------

def _invalidation_ledger(work_root) -> pathlib.Path:
    return pathlib.Path(work_root).expanduser().resolve() / "jobs" / \
        "invalidations.jsonl"


def _append_invalidation(work_root, *, reason: str, job_id: "str | None",
                         artifact_sha256: "str | None", note: str,
                         since: "str | None" = None) -> None:
    """Append one entry to `W/jobs/invalidations.jsonl` (never edited).
    `overlap` names a job; `armFailure` an artifact; `superseded` an artifact
    or a job; `boundaryMismatch` a job or, with `since` (the last good
    check's UTC time), every job that ran after it."""
    if reason not in INVALIDATION_REASONS:
        raise ValueError(f"invalidation reason {reason!r} is not one of "
                         f"{INVALIDATION_REASONS}")
    if job_id is not None and not _JOB_ID.fullmatch(str(job_id)):
        raise ValueError(f"{job_id!r} is not a job id")
    if artifact_sha256 is not None and not _HEX64.fullmatch(
            str(artifact_sha256)):
        raise ValueError("the artifact digest is not 64 lowercase hex digits")
    if since is not None and _parse_stamp(since) is None:
        raise ValueError(f"since {since!r} is not a UTC ISO time")
    needs = {"overlap": job_id is not None,
             "armFailure": artifact_sha256 is not None,
             "superseded": job_id is not None or artifact_sha256 is not None,
             "boundaryMismatch": job_id is not None or since is not None}
    if not needs[reason]:
        raise ValueError(f"a {reason} entry does not name what it invalidates")
    if not str(note).strip():
        raise ValueError("an invalidation needs a note")
    entry = {"schemaVersion": 1, "at": _utc_now(), "reason": reason,
             "jobId": job_id, "artifactSha256": artifact_sha256,
             "note": str(note), "since": since}
    path = _invalidation_ledger(work_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT
                 | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        os.write(fd, (json.dumps(entry, sort_keys=True) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)


def _load_job_record(work_root, job_id: str) -> "tuple[dict | None, list[str]]":
    """The job record `W/jobs/<job_id>.json`, loaded strictly, and its
    problems."""
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        return None, [f"{job_id!r} is not a job id"]
    path = pathlib.Path(work_root).expanduser().resolve() / "jobs" / \
        f"{job_id}.json"
    try:
        record = _strict_json(path.read_bytes())
    except (OSError, ValueError) as exc:
        return None, [f"job record {path} is unreadable: {exc}"]
    problems = []
    if record.get("schemaVersion") != 1 or record.get("kind") != JOB_RECORD_KIND:
        problems.append(f"{path} is not a schemaVersion 1 {JOB_RECORD_KIND}")
    if record.get("jobId") != job_id:
        problems.append(f"{path} names job {record.get('jobId')!r}")
    if record.get("teardown") != "clean":
        problems.append(f"job {job_id}'s teardown is "
                        f"{record.get('teardown')!r}, not clean")
    if record.get("outcome") != "complete":
        problems.append(f"job {job_id}'s outcome is "
                        f"{record.get('outcome')!r}, not complete")
    if not isinstance(record.get("outputs"), list):
        problems.append(f"job {job_id} binds no outputs")
    return record, problems


def _eligibility_problems(work_root, *, job_id: str,
                          artifact_sha256: str) -> "list[str]":
    """#888 S1 §4.10: why an artifact of `job_id` may not be used: a job
    record that is missing, not clean or does not bind the artifact, or a
    ledger entry naming the artifact or its job. Empty means eligible.
    A `boundaryMismatch` entry with `since` has no upper bound: it voids every
    job of this W released after `since`, later ones included, because a
    failed boundary check retires W. A re-prepared F44 goes into a new W
    (`W/f44` is never overwritten)."""
    record, problems = _load_job_record(work_root, job_id)
    if record is None:
        return problems
    outputs = record.get("outputs") if isinstance(record.get("outputs"),
                                                  list) else []
    if artifact_sha256 not in {o.get("sha256") for o in outputs
                               if isinstance(o, dict)}:
        problems.append(f"job {job_id}'s record does not bind the artifact "
                        f"{str(artifact_sha256)[:12]}…")
    released = _parse_stamp((record.get("lock") or {}).get("releasedAt"))
    path = _invalidation_ledger(work_root)
    try:
        lines = path.read_bytes().splitlines() if path.exists() else []
    except OSError as exc:
        return problems + [f"the invalidation ledger {path} is unreadable: "
                           f"{exc}"]
    for number, line in enumerate(lines, start=1):
        try:
            entry = _strict_json(line)
            reason = entry["reason"]
        except (ValueError, KeyError) as exc:
            problems.append(f"invalidation ledger line {number} is malformed: "
                            f"{exc}")
            continue
        named_job = entry.get("jobId") == job_id
        named_artifact = entry.get("artifactSha256") == artifact_sha256
        hit = False
        if reason == "overlap":
            hit = named_job
        elif reason == "armFailure":
            hit = named_artifact
        elif reason == "superseded":
            hit = named_artifact or (entry.get("artifactSha256") is None
                                     and named_job)
        elif reason == "boundaryMismatch":
            since = _parse_stamp(entry.get("since"))
            hit = named_job or (since is not None and (
                released is None or released > since))
        else:
            problems.append(f"invalidation ledger line {number} has the "
                            f"unknown reason {reason!r}")
        if hit:
            problems.append(f"invalidated by a {reason} entry at "
                            f"{entry.get('at')}: {entry.get('note')}")
    return problems


# -- the producer record (§4.6) -------------------------------------------------

def _producer_record_problems(document) -> "list[str]":
    """Shape problems of a producer-record document."""
    if not isinstance(document, dict):
        return ["the producer record is not an object"]
    problems = []
    if document.get("schemaVersion") != 1 or \
            document.get("kind") != PRODUCER_RECORD_KIND:
        problems.append(f"not a schemaVersion 1 {PRODUCER_RECORD_KIND}")
    if not isinstance(document.get("jobId"), str) or not _JOB_ID.fullmatch(
            document["jobId"]):
        problems.append("jobId is not a job id")

    def bound(value, label, *keys):
        if not isinstance(value, dict):
            problems.append(f"{label} is missing")
            return
        for key in keys:
            text = value.get(key)
            if key in ("sha256", "digest"):
                if not isinstance(text, str) or not _HEX64.fullmatch(text):
                    problems.append(f"{label}.{key} is not a sha256")
            elif not isinstance(text, str) or not os.path.isabs(text):
                problems.append(f"{label}.{key} is not an absolute path")

    bound(document.get("manifest"), "manifest", "path", "sha256")
    bound(document.get("p0"), "p0", "path", "sha256", "digest")
    if not isinstance(document.get("fixtureReceiptSha256"), str) or \
            not _HEX64.fullmatch(document["fixtureReceiptSha256"]):
        problems.append("fixtureReceiptSha256 is not a sha256")
    if not isinstance(document.get("candidateSha"), str) or not re.fullmatch(
            r"[0-9a-f]{40}", document["candidateSha"]):
        problems.append("candidateSha is not a full commit id")
    if type(document.get("certifying")) is not bool:
        problems.append("certifying is not a boolean")
    if "r20Schedule" not in document:
        problems.append("r20Schedule is missing")
    direct = document.get("directSoak")
    if not isinstance(direct, dict) or not {"regimeQuiet",
                                            "statsRebuild"} <= set(direct):
        problems.append("directSoak needs regimeQuiet and statsRebuild")
    probes = document.get("probes")
    if not isinstance(probes, dict):
        problems.append("probes is not an object")
    else:
        for name, probe in sorted(probes.items()):
            bound(probe, f"probes.{name}", "measurementFile", "sha256")
    return problems


def _write_producer_record(path: pathlib.Path, document: dict) -> str:
    """Create the producer record exclusively (§4.6) after checking its
    schema; its sha256."""
    problems = _producer_record_problems(document)
    if problems:
        raise ValueError("producer record refused: " + "; ".join(problems))
    return _create_exclusive_json(path, document)


def _load_producer_record(path, *, manifest_path,
                          fixture_receipt_sha256: str, candidate_sha: str,
                          work_root, rehearsal: bool = False,
                          expect_sha256: "str | None" = None) -> dict:
    """#888 S1 §4.6's consumer validation, steps 1-4 (and 5 with
    `expect_sha256`, the digest the preflight bound): load the record
    strictly; recompute P0's digest from p0.json's map and every raw
    document's sha256 from its file; match the manifest, the F44 receipt
    and the candidate SHA; and require the producer's eligible job record to
    bind this record, the manifest and p0.json at their paths. Returns
    `{"path", "sha256", "record"}`; any problem raises ValueError."""
    path = pathlib.Path(path).expanduser().resolve()
    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    try:
        record = _strict_json(raw)
    except ValueError as exc:
        raise ValueError(f"producer record {path}: {exc}") from None
    problems = _producer_record_problems(record)
    if problems:
        raise ValueError(f"producer record {path}: " + "; ".join(problems))
    if expect_sha256 is not None and sha != expect_sha256:
        problems.append("the producer record changed since the preflight "
                        "bound it")

    def file_sha(label, file_path, expected):
        try:
            actual = _sha256_path(file_path)
        except OSError as exc:
            problems.append(f"{label} {file_path} is unreadable: {exc}")
            return None
        if actual != expected:
            problems.append(f"{label} {file_path}'s sha256 differs from the "
                            "record's")
        return actual

    manifest = pathlib.Path(manifest_path).expanduser().resolve()
    if str(manifest) != record["manifest"]["path"]:
        problems.append(f"the record names manifest {record['manifest']['path']}, "
                        f"not {manifest}")
    file_sha("manifest", manifest, record["manifest"]["sha256"])
    if record["fixtureReceiptSha256"] != fixture_receipt_sha256:
        problems.append("the record binds a different F44 receipt")
    if record["candidateSha"] != candidate_sha:
        problems.append(f"the record is for candidate {record['candidateSha']}, "
                        f"not {candidate_sha}")
    if record["certifying"] is not True and not rehearsal:
        problems.append("a non-certifying producer record without --rehearsal")
    p0_path = pathlib.Path(record["p0"]["path"])
    if file_sha("p0.json", p0_path, record["p0"]["sha256"]) is not None:
        try:
            p0 = _strict_json(p0_path.read_bytes())
            digest = _population_digest(p0["providers"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            problems.append(f"p0.json {p0_path} is malformed: {exc}")
        else:
            if digest != record["p0"]["digest"] or digest != p0.get("digest"):
                problems.append("P0's digest does not recompute from its map")
    for name, probe in sorted(record["probes"].items()):
        file_sha(f"probe {name} measurement file",
                 pathlib.Path(probe["measurementFile"]), probe["sha256"])
    job_id = record["jobId"]
    problems.extend(_eligibility_problems(work_root, job_id=job_id,
                                          artifact_sha256=sha))
    job, _job_problems = _load_job_record(work_root, job_id)
    bound = {(o.get("path"), o.get("sha256")) for o in (
        (job or {}).get("outputs") or []) if isinstance(o, dict)}
    for label, item in (("the producer record", (str(path), sha)),
                        ("the manifest", (record["manifest"]["path"],
                                          record["manifest"]["sha256"])),
                        ("p0.json", (record["p0"]["path"],
                                     record["p0"]["sha256"]))):
        if item not in bound:
            problems.append(f"job record {job_id} does not bind {label} "
                            f"{item[0]} at the presented digest")
    if problems:
        raise ValueError(f"producer record {path} refused: "
                         + "; ".join(problems))
    return {"path": str(path), "sha256": sha, "record": record}


def _job_preflight_problems(*, checkout, candidate_sha: "str | None", volume,
                            needed_bytes: int, browser: bool = True
                            ) -> "list[str]":
    """#888 S1 §4.11's preflight before a job measures: the sustained
    observer's browser dependencies (`browser`), the candidate tree exactly
    at `candidate_sha` (when the step has a candidate), the baseline commit
    object present, and the free space on `volume`."""
    problems = []
    checkout = pathlib.Path(checkout)
    if browser:
        if shutil.which("node") is None:
            problems.append("node is not on PATH (the sustained observer)")
        else:
            resolved = subprocess.run(
                ["node", "-e", "require('module').createRequire(require("
                 "'path').resolve('dashboard/web/package.json'))"
                 ".resolve('@playwright/test')"],
                cwd=REPO, capture_output=True, text=True, errors="replace",
                timeout=60)
            if resolved.returncode != 0:
                problems.append("@playwright/test does not resolve from "
                                "dashboard/web: " + resolved.stderr[-300:])
        if not (REPO / "bench" / "dashboard-soak-browser.mjs").is_file():
            problems.append("bench/dashboard-soak-browser.mjs is missing")
        browsers = pathlib.Path(_sustained_observer_env(dict(os.environ))[
            "PLAYWRIGHT_BROWSERS_PATH"])
        if not any(browsers.glob("chromium*")):
            problems.append(f"no Chromium under {browsers}")
    if candidate_sha is not None:
        tree = _candidate_tree_identity_problem(checkout, candidate_sha)
        if tree:
            problems.append(tree)
    present = subprocess.run(
        ["git", "-C", str(checkout), "cat-file", "-e",
         f"{PRE_EPIC_BASELINE}^{{commit}}"], capture_output=True, text=True)
    if present.returncode != 0:
        problems.append(f"the baseline commit {PRE_EPIC_BASELINE} is absent")
    try:
        free = shutil.disk_usage(volume).free
    except OSError as exc:
        problems.append(f"free space on {volume} is unreadable: {exc}")
    else:
        if free < int(needed_bytes):
            problems.append(f"{volume} has {free} bytes free, below the "
                            f"{int(needed_bytes)} the step needs")
    return problems


def _job_free_space_need(fixture) -> int:
    """The free space a step needs on its job volume (§4.11): twice the
    fixture's apparent size, one full copy-on-write divergence of the step's
    retained roots plus a vacuum's rewrite. A floor, not a bound; 0 for a
    step with no fixture (a synthetic or `--small-pipeline` run)."""
    if fixture is None:
        return 0
    total = 0
    for directory, _dirs, files in os.walk(pathlib.Path(fixture)):
        for name in files:
            with contextlib.suppress(OSError):
                info = os.lstat(os.path.join(directory, name))
                if stat.S_ISREG(info.st_mode):
                    total += info.st_size
    return 2 * total


def _job_preflight(*, browser: bool, candidate_sha: "str | None", fixture):
    """The `preflight(job)` a step passes to `_job_context` (§4.11). The
    paired, `--compare` and producer jobs run every check; F44 preparation
    launches no browser and measures no candidate, so it checks the baseline
    object and the free space only. Returns the recorded reading; any
    problem refuses the job (`JobRefused`) before it does any work."""

    def preflight(job) -> dict:
        needed = _job_free_space_need(fixture)
        problems = _job_preflight_problems(
            checkout=REPO, candidate_sha=candidate_sha, volume=job.work_root,
            needed_bytes=needed, browser=browser)
        try:
            free = shutil.disk_usage(job.work_root).free
        except OSError:
            free = None
        return {"at": _utc_now(), "browser": browser,
                "candidateSha": candidate_sha, "volume": str(job.work_root),
                "freeBytes": free, "neededBytes": needed,
                "problems": list(problems)}

    return preflight


def _retention_state(data_dir: pathlib.Path, now_utc: dt.datetime) -> dict:
    """Read the copied store's effective retention and pre-run due state."""
    try:
        config = json.loads((data_dir / "config.json").read_text())
    except (OSError, ValueError):
        config = {}
    block = config.get("conversation") if isinstance(config, dict) else None
    raw_days = block.get("retention_days", 90) if isinstance(block, dict) else 90
    try:
        days = int(raw_days) if not isinstance(raw_days, bool) else None
    except (TypeError, ValueError):
        days = None
    if days is None or days < 0:
        return {"days": None, "dueAtStart": None}
    path = data_dir / "conversations.db"
    if not path.is_file():
        return {"days": days, "dueAtStart": None}
    try:
        uri = f"file:{urllib.parse.quote(str(path))}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
            row = conn.execute(
                "SELECT value FROM cache_meta WHERE key=?",
                ("conversation_retention_last_prune_at",),
            ).fetchone()
    except sqlite3.Error:
        return {"days": days, "dueAtStart": None}
    if row is None or not row[0]:
        return {"days": days, "dueAtStart": True}
    try:
        last = dt.datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return {"days": days, "dueAtStart": True}
    if last.tzinfo is None or last.utcoffset() is None:
        last = last.replace(tzinfo=dt.timezone.utc)
    return {
        "days": days,
        "dueAtStart": (now_utc - last).total_seconds() >= 24 * 60 * 60,
    }


def _make_retention_due(
    data_dir: pathlib.Path, now_utc: dt.datetime,
) -> None:
    """Age only the isolated clone's throttle so due retention is exercised."""
    due_marker = (now_utc - dt.timedelta(days=2)).isoformat()
    with contextlib.closing(sqlite3.connect(data_dir / "conversations.db")) as conn:
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("conversation_retention_last_prune_at", due_marker),
        )
        conn.commit()


def _reclaim_record_pending(state) -> "tuple[bool, int]":
    """Whether a durable reclaim record still asks for reclaim, and its
    backlog. A #901 record (`policy_version`) carries the pacing ledger for
    good, so its presence means nothing: it is pending only while its episode
    is eligible. A legacy record (a pre-#901 binary) is pending whenever it
    exists. Malformed records raise, so callers fail closed."""
    if not isinstance(state, dict):
        raise ValueError("malformed reclaim backlog")
    if state.get("policy_version") is not None:
        raw = state.get("unreclaimed_bytes", 0)
        pending = state.get("eligible") is True
    else:
        if "unreclaimed_bytes" not in state:
            raise ValueError("malformed reclaim backlog")
        raw = state["unreclaimed_bytes"]
        pending = True
    try:
        backlog = int(raw or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("malformed reclaim backlog") from exc
    if backlog < 0:
        raise ValueError("malformed reclaim backlog")
    return pending, backlog


def _read_reclaim_record(conn) -> "dict | None":
    row = conn.execute(
        "SELECT value FROM cache_meta WHERE key=?",
        ("conversation_retention_reclaim_pending",),
    ).fetchone()
    if row is None or not row[0]:
        return None
    try:
        return json.loads(row[0])
    except (TypeError, ValueError) as exc:
        raise ValueError("malformed reclaim backlog") from exc


def _reclaim_record_is_legacy(data_dir: pathlib.Path) -> bool:
    path = data_dir / "conversations.db"
    uri = f"file:{urllib.parse.quote(str(path))}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        state = _read_reclaim_record(conn)
    return isinstance(state, dict) and state.get("policy_version") is None


def _require_no_reclaim_backlog(data_dir: pathlib.Path) -> dict:
    """Fail closed unless the copied conversation store has no reclaim
    backlog: an empty freelist and no durable record still asking for one."""
    path = data_dir / "conversations.db"
    uri = f"file:{urllib.parse.quote(str(path))}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        state = _read_reclaim_record(conn)
        if state is not None:
            pending, backlog = _reclaim_record_pending(state)
            if pending:
                raise ValueError(f"reclaim backlog remains: {backlog} bytes")
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    if freelist:
        raise ValueError(f"reclaim backlog remains: {freelist * page_size} freelist bytes")
    return {"pendingBytes": 0, "freelistBytes": 0}


def _reclaim_backlog_snapshot(data_dir: pathlib.Path) -> dict:
    """Record the copied store's reclaim state without judging it.

    ``pendingBytes`` is the durable record's backlog while that record still
    asks for reclaim (None otherwise) and ``freelistBytes`` the physical
    freelist; the two differ once a compaction has emptied the freelist
    behind a record the product has not yet updated.
    """
    path = data_dir / "conversations.db"
    uri = f"file:{urllib.parse.quote(str(path))}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        state = _read_reclaim_record(conn)
        pending = None
        if state is not None:
            asks, backlog = _reclaim_record_pending(state)
            pending = backlog if asks else None
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    return {"pendingBytes": pending, "freelistBytes": freelist * page_size}


def _compact_reclaim_backlog(
    binary: pathlib.Path, env: dict[str, str], data_dir: pathlib.Path, *,
    timeout_seconds: float, run=None,
) -> dict:
    """Drain a copied store's reclaim backlog with the product's compaction.

    Production reclaim is paced (#901: at most 4 MiB of maintenance writes a
    minute, and only above 2 GiB and 20% free), and the pre-#901 binary went
    dormant below ``LEGACY_RECLAIM_ESCALATION_BYTES`` until its next daily run,
    so it cannot bring a multi-GB clone to zero inside any setup bound: the
    2026-09-24 full-size copy drained about 143 pages a second and needed about
    19 hours just to reach dormancy. ``cctally db vacuum --db conversations`` is
    the product's documented manual remedy. It leaves the durable pending
    record behind, which the product clears on its next reclaim pass. Below the
    escalation threshold that pass waits a day, so only then is the clone's
    throttle aged to make it the next one. The caller runs the dashboard and
    waits for the record to clear.
    """
    try:
        _require_no_reclaim_backlog(data_dir)
    except ValueError:
        pass
    else:
        return {"ran": False}
    before = _reclaim_backlog_snapshot(data_dir)
    family_before = _conversation_family_bytes(data_dir)
    started = time.monotonic()
    runner = subprocess.run if run is None else run
    try:
        result = runner(
            [str(binary), "db", "vacuum", "--db", "conversations"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "conversation compaction exceeded its setup bound") from exc
    duration = time.monotonic() - started
    if result.returncode != 0:
        raise RuntimeError(
            "conversation compaction failed: " + (result.stderr or "")[-2000:])
    after = _reclaim_backlog_snapshot(data_dir)
    family_after = _conversation_family_bytes(data_dir)
    if after["freelistBytes"]:
        raise RuntimeError(
            f"conversation compaction left {after['freelistBytes']} freelist bytes")
    made_due = (_reclaim_record_is_legacy(data_dir)
                and after["pendingBytes"] is not None
                and after["pendingBytes"] < LEGACY_RECLAIM_ESCALATION_BYTES)
    if made_due:
        _make_retention_due(data_dir, dt.datetime.now(dt.timezone.utc))
    return {
        "ran": True,
        "command": "cctally db vacuum --db conversations",
        "durationSeconds": round(duration, 3),
        "pendingBytesBefore": before["pendingBytes"] or 0,
        "freelistBytesBefore": before["freelistBytes"],
        "familyBytesBefore": family_before,
        "familyBytesAfter": family_after,
        "reclaimedBytes": family_before - family_after,
        "stalePendingBytes": after["pendingBytes"],
        "retentionMadeDue": made_due,
    }


def _retention_payload_bytes(data_dir: pathlib.Path) -> int:
    """Count retained transcript payload bytes, excluding index overhead."""
    path = data_dir / "conversations.db"
    uri = f"file:{urllib.parse.quote(str(path))}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        claude = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(text) + LENGTH(blocks_json)), 0) "
            "FROM conversation_messages"
        ).fetchone()[0]
        codex = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(payload_json)), 0) "
            "FROM codex_conversation_events"
        ).fetchone()[0]
    return int(claude) + int(codex)


def _conversation_family_bytes(data_dir: pathlib.Path) -> int:
    base = data_dir / "conversations.db"
    return sum(path.stat().st_size for path in (
        base, pathlib.Path(f"{base}-wal"), pathlib.Path(f"{base}-shm"),
    ) if path.exists())


def _collect_retention_phases(live, phases: dict) -> None:
    """Fold one dashboard's published maintenance ring into ``phases``."""
    if live.proc.poll() is not None:
        raise RuntimeError("retention dashboard exited")
    status, raw, _latency = _request(live.port, "/api/debug/backend")
    if status == 200:
        tick = (_strict_json(raw).get("tick") or {})
        for phase in tick.get("maintenance") or ():
            phases[int(phase["seq"])] = phase


def _settle_reclaim_backlog(
    root: pathlib.Path, binary: pathlib.Path, env: dict[str, str],
    sync_interval: float, *, deadline: float,
) -> dict:
    """Leave a stopped clone with no reclaim backlog, using only the product.

    Compacts with ``_compact_reclaim_backlog`` and, when that leaves the
    product's durable record behind, runs the real dashboard until the
    product's own reclaim pass clears it. Returns the compaction record with
    the settle dashboard's maintenance phases.
    """
    data_dir = root / "data"
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError("reclaim settle reached its setup bound before compaction")
    compaction = _compact_reclaim_backlog(
        binary, env, data_dir,
        timeout_seconds=min(RECLAIM_COMPACTION_TIMEOUT_SECONDS, remaining))
    phases = {}
    settle_started = time.monotonic()
    if compaction["ran"]:
        with _live_regime_dashboard(
            root, binary, env, sync_interval, admit_initial_sync=False,
        ) as live:
            while time.monotonic() < deadline:
                _collect_retention_phases(live, phases)
                try:
                    _require_no_reclaim_backlog(data_dir)
                except (ValueError, sqlite3.Error):
                    pass
                else:
                    break
                _job_sleep(0.5)
            else:
                raise RuntimeError(
                    "compacted reclaim record was not cleared before setup bound")
    return {**compaction,
            "settleSeconds": round(time.monotonic() - settle_started, 3),
            "settleMaintenancePhases": [phases[key] for key in sorted(phases)]}


# ── #862 §9.1 R20: candidate retention when due (protocols 2 and 3) ────────
#
# The #857 prepass waited for a `reclaim` ring phase after its first delete,
# which the #901 product never reaches at full size: it starts reclaim only
# above 2 GiB and 20 % free, and paces deletion at 4 MiB/min (spec §2.2). The
# protocol below bounds the due population through the retention setting,
# computes it with the CANDIDATE's own functions, and validates completion,
# the product's reclaim decision and settlement from durable state.

RETENTION_PROTOCOL = "retention-when-due/2"
#: The paced duration is each due group's deletion reservation, computed by
#: the candidate's own `deletion_reservation` from the store's geometry
#: (F + A x rows + B x M_cap, §5.4), at the write budget's rate. At full size
#: that is the measured ≈ 24 min a group (M0: one every ≈ 22.8 min, #862
#: §2.2); on a small store it is seconds, so the same rule scales.
RETENTION_PACED_SLACK_SECONDS = 15 * 60
#: The first deletion visit must compute (nearly) the census cutoff: no group
#: outside the census may become due within this long after the census.
RETENTION_CENSUS_MARGIN_SECONDS = 60 * 60
RETENTION_MAX_DAYS = 16384
RETENTION_THROTTLE_SECONDS = 24 * 60 * 60
RETENTION_NOT_ELIGIBLE_LABEL = "product reclaim not eligible"
MAINTENANCE_RING_CAPACITY = 16
_FAR_FUTURE_CUTOFF = "9999-12-31T23:59:59Z"

_RETENTION_CENSUS_BODY = r'''
import datetime, sqlite3, urllib.parse
retention = importlib.import_module("_lib_conversation_retention")
path, mode, arg = sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
conn = sqlite3.connect("file:" + urllib.parse.quote(path) + "?mode=ro",
                       uri=True)
PAYLOAD = {
    ("claude", False): ("SELECT COUNT(*), COALESCE(SUM(LENGTH(text) + "
                        "LENGTH(blocks_json)), 0) FROM conversation_messages "
                        "WHERE session_id = ?"),
    ("claude", True): ("SELECT COUNT(*), COALESCE(SUM(LENGTH(text) + "
                       "LENGTH(blocks_json)), 0) FROM conversation_messages "
                       "WHERE session_id IS NULL AND source_path = ?"),
    ("codex", False): ("SELECT COUNT(*), COALESCE(SUM(LENGTH(payload_json)), 0) "
                       "FROM codex_conversation_events WHERE conversation_key = ?"),
    ("codex", True): ("SELECT COUNT(*), COALESCE(SUM(LENGTH(payload_json)), 0) "
                      "FROM codex_conversation_events "
                      "WHERE conversation_key IS NULL AND source_path = ?"),
}
def key(group):
    return [group.provider, bool(group.by_path), group.value]
budget = importlib.import_module("_lib_write_budget")
def describe(groups):
    out = []
    geometry = retention.deletion_geometry(conn)
    for group in groups:
        rows, payload = conn.execute(
            PAYLOAD[(group.provider, bool(group.by_path))],
            (group.value,)).fetchone()
        charged = int(retention.group_row_count(conn, group))
        out.append({"key": key(group), "rows": int(rows),
                    "candidateRows": charged,
                    "payloadBytes": int(payload),
                    "reservationBytes": int(retention.deletion_reservation(
                        charged, page_count=geometry.page_count,
                        usable_size=geometry.usable_size,
                        page_size=geometry.page_size))})
    return out
def meta(name):
    row = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                       (name,)).fetchone()
    return None if row is None else row[0]
record = retention.read_reclaim_pending(conn)
continuation = (record or {}).get("continuation_cutoff") if isinstance(
    record, dict) else None
applied = meta(retention.APPLIED_CUTOFF_KEY)
all_groups = [key(g) for g in retention.expired_groups(
    conn, "9999-12-31T23:59:59Z")]
out = {"appliedCutoff": applied, "continuationCutoff": continuation,
       "lastPruneAt": meta("conversation_retention_last_prune_at"),
       "allGroups": all_groups,
       "record": None if not isinstance(record, dict) else {
           k: record.get(k) for k in ("eligible", "op_seq",
                                      "unreclaimed_bytes", "policy_version",
                                      "continuation_cutoff")}}
if mode == "census":
    visit = datetime.datetime.fromisoformat(arg["visitAt"])
    # The pacing state the pass inherits (review F6): debt already on the
    # allowance delays the first group, so the stated bound includes it.
    state = retention.PacingState.from_record(
        record if isinstance(record, dict) else None, visit)
    available = int(state.available(visit))
    episode = bool(isinstance(record, dict) and record.get("eligible") is True)
    out["pacing"] = {
        "policyVersion": None if not isinstance(record, dict)
        else record.get("policy_version"),
        "balanceBytes": int(state.balance_bytes),
        "asOf": state.as_of.isoformat(),
        "availableAtVisitBytes": available,
        "debtBytes": max(0, -available),
        "reclaimEpisodeActive": bool(retention.reclaim_episode_active(
            retention.store_geometry(conn), episode)),
    }
    def cutoff_for(days):
        return continuation or retention._cutoff_iso(
            visit - datetime.timedelta(days=int(days)))
    probes = {}
    def due(days):
        if days not in probes:
            probes[days] = retention.expired_groups(conn, cutoff_for(days))
        return probes[days]
    low, high = 1, int(arg["maxDays"])
    if not due(low):
        out.update({"days": None, "probedDays": sorted(probes)})
    else:
        # The largest D with a non-empty due set: the smallest population
        # the retention setting can bound (due sets shrink as D grows).
        while low < high:
            mid = (low + high + 1) // 2
            if due(mid):
                low = mid
            else:
                high = mid - 1
        chosen = low
        for step in range(int(arg["marginRetries"]) + 1):
            days = chosen - step
            if days < 1:
                break
            cutoff = cutoff_for(days)
            groups = due(days)
            later = datetime.datetime.strptime(
                cutoff, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc) + datetime.timedelta(
                seconds=int(arg["marginSeconds"]))
            beyond = retention.expired_groups(
                conn, later.strftime("%Y-%m-%dT%H:%M:%SZ"))
            if {tuple(key(g)) for g in beyond} == {tuple(key(g)) for g in groups}:
                break
        else:
            days = None
        if days is None or days < 1:
            out.update({"days": None, "probedDays": sorted(probes),
                        "marginRefused": True})
        else:
            cutoff = cutoff_for(days)
            merged = (applied if isinstance(applied, str) and applied
                      and retention._sqlite_order(cutoff)
                      <= retention._sqlite_order(applied) else cutoff)
            out.update({"days": days, "visitAt": arg["visitAt"],
                        "rateBytesPerMinute": int(
                            budget.MAINTENANCE_RATE_BYTES_PER_MINUTE),
                        "cutoff": cutoff, "mergedAppliedCutoff": merged,
                        "groups": describe(due(days)),
                        "probedDays": sorted(probes)})
elif mode == "post":
    applied_now = arg["cutoff"] if applied is None else max(
        (applied, arg["cutoff"]), key=retention._sqlite_order)
    out["expiredAtApplied"] = [key(g) for g in retention.expired_groups(
        conn, applied_now)]
    out["appliedCutoffChecked"] = applied_now
elif mode == "reclaim":
    geometry = retention.store_geometry(conn)
    episode = bool(isinstance(record, dict) and record.get("eligible") is True)
    out["eligible"] = bool(retention.reclaim_episode_active(geometry, episode))
    out["episodeActive"] = episode
    out["freeBytes"] = None if geometry is None else geometry.free_bytes
    out["pageCount"] = None if geometry is None else geometry.page_count
    out["ratio"] = (None if geometry is None or not geometry.page_count
                    else geometry.freelist_count / geometry.page_count)
    out["thresholds"] = {"startBytes": retention.RECLAIM_START_BYTES,
                         "startRatio": retention.RECLAIM_START_RATIO,
                         "stopBytes": retention.RECLAIM_STOP_BYTES,
                         "stopRatio": retention.RECLAIM_STOP_RATIO}
conn.close()
_emit(out)
'''


def _retention_census(checkout: pathlib.Path, env: dict, db: pathlib.Path,
                      mode: str, arg: dict, *, run=None) -> dict:
    """The candidate module's own population, reclaim and expiry answers,
    read-only, in a separate interpreter bound to the candidate's bin/."""
    out = _tree_child(checkout, _RETENTION_CENSUS_BODY,
                      [db, mode, json.dumps(arg, sort_keys=True)], env,
                      run=run, timeout=RECLAIM_COMPACTION_TIMEOUT_SECONDS)
    out.pop("sysPath", None)
    out.pop("modules", None)
    return out


def _retention_stated_bound(groups, rate_bytes_per_minute,
                            debt_bytes: int = 0) -> float:
    """Seconds to delete ``groups`` at the paced rate: the debt the
    allowance already carries at the census, repaid first, then every
    group's reservation, plus the slack. Reclaim chunks are excluded from
    the stated bound: the product plans each chunk's charge inside its own
    transaction, so it cannot be stated before launch. The duration gate
    adds the reclaim charge the ring then records
    (`_retention_duration_limit`)."""
    reserved = sum(int(group["reservationBytes"]) for group in groups)
    return ((int(debt_bytes) + reserved) / float(rate_bytes_per_minute) * 60
            + RETENTION_PACED_SLACK_SECONDS)


#: The measured deletion may exceed the stated bound by this much: the
#: harness detects completion by polling durable state every 0.5 s and
#: launches the dashboard inside the measured span (setup, not product
#: pacing). Stated before launch like the bound.
RETENTION_DURATION_TOLERANCE_SECONDS = 60.0


def _retention_duration_limit(bound_seconds: float, reclaim_charged_bytes: int,
                              rate_bytes_per_minute) -> float:
    """The measured deletion's ceiling: the stated bound, the allowance the
    pass's own reclaim chunks consumed (charged in the ring), and the
    stated tolerance."""
    return (float(bound_seconds)
            + int(reclaim_charged_bytes) / float(rate_bytes_per_minute) * 60
            + RETENTION_DURATION_TOLERANCE_SECONDS)


def _retention_choice(census: dict) -> dict:
    """The setting `D` and the paced duration stated before launch, from the
    candidate's census. Refuses an empty due set, a census whose cutoff a
    later visit could move into another group, and a stated bound beyond
    the setup bound (an integer `D` can jump from no group to several, so the
    stated bound, not a group count, is the constraint)."""
    if census.get("days") is None:
        raise ValueError(
            "no retention setting bounds a non-empty due set"
            + (" with the census margin" if census.get("marginRefused") else ""))
    groups = census.get("groups") or []
    if not groups:
        raise ValueError("the chosen retention setting has an empty due set")
    for group in groups:
        if group["rows"] != group["candidateRows"]:
            raise ValueError(
                f"census row count disagrees with the candidate for {group['key']}")
    rows = sum(group["rows"] for group in groups)
    pacing = census.get("pacing")
    if not isinstance(pacing, dict) or type(pacing.get("debtBytes")) is not int:
        raise ValueError("the census did not record the allowance's pacing state")
    bound = _retention_stated_bound(groups, census["rateBytesPerMinute"],
                                    pacing["debtBytes"])
    if bound > RETENTION_PREPASS_TIMEOUT_SECONDS:
        raise ValueError(
            f"the paced bound {bound:.0f} s for {len(groups)} group(s) exceeds "
            f"the {RETENTION_PREPASS_TIMEOUT_SECONDS} s setup bound")
    return {"days": int(census["days"]), "cutoff": census["cutoff"],
            "groupCount": len(groups), "rows": rows,
            "payloadBytes": sum(group["payloadBytes"] for group in groups),
            "statedBoundSeconds": bound}


#: #888 S1 §4.12: the census sweep's coarse step, and the finer step it
#: refines to between two coarse visits whose answers differ.
R20_SWEEP_STEP_SECONDS = 30 * 60
R20_SWEEP_REFINED_STEP_SECONDS = 5 * 60
#: The producer's work after R20 (template staging, the direct soak, every
#: regime and upgrade probe) that the sweep must leave room for before the
#: job deadline. A stated estimate, not a measured bound: the job deadline
#: still stops the run if the work takes longer.
R20_REMAINING_PRODUCER_ESTIMATE_SECONDS = 8 * 60 * 60


def _r20_census_arg(visit_at: dt.datetime) -> dict:
    return {"visitAt": visit_at.isoformat(), "maxDays": RETENTION_MAX_DAYS,
            "marginSeconds": RETENTION_CENSUS_MARGIN_SECONDS,
            "marginRetries": 8}


def _r20_sweep_row(visit_at: dt.datetime, census: dict) -> dict:
    """One hypothetical visit's answer: admissible when `_retention_choice`
    accepts the census at that visit."""
    try:
        choice = _retention_choice(census)
    except (KeyError, TypeError, ValueError) as exc:
        choice, refusal = None, str(exc)
    else:
        refusal = None
    return {
        "visitAt": visit_at.isoformat(), "admissible": choice is not None,
        "days": census.get("days"),
        "groupKeys": sorted(list(group["key"])
                            for group in census.get("groups") or []),
        "statedBoundSeconds": None if choice is None
        else choice["statedBoundSeconds"],
        "debtBytes": (census.get("pacing") or {}).get("debtBytes"),
        "pacing": census.get("pacing"),
        "refusal": refusal,
    }


def _r20_signature(row: dict):
    return (row["admissible"], row["days"],
            json.dumps(row["groupKeys"], sort_keys=True))


def _r20_census_schedule(checkout: pathlib.Path, env: dict,
                         data_dir: pathlib.Path, *, start: dt.datetime,
                         end: dt.datetime, run=None) -> dict:
    """#888 S1 §4.12 step 1: sweep the candidate's R20 census over
    hypothetical visits from ``start`` to ``end`` on one read-only snapshot,
    at 30-minute steps refined to 5 minutes between two visits whose answers
    differ, and choose the earliest admissible visit. The admissible window
    runs to the next sampled visit with a different answer (or one refined
    step past the sweep's end). Refuses, before anything is deleted, when no
    visit is admissible."""
    data_dir = pathlib.Path(data_dir)
    scratch = pathlib.Path(tempfile.mkdtemp(
        prefix="retention-sweep-", dir=data_dir.parent.parent))
    try:
        for suffix in ("", "-wal", "-shm"):
            source = pathlib.Path(f"{data_dir / 'conversations.db'}{suffix}")
            if source.exists():
                _clone_or_copy2(str(source),
                                str(scratch / f"conversations.db{suffix}"))
        db = scratch / "conversations.db"
        rows = {}

        def sample(visit_at):
            key = visit_at.isoformat()
            if key not in rows:
                rows[key] = (visit_at, _r20_sweep_row(visit_at, _retention_census(
                    checkout, env, db, "census", _r20_census_arg(visit_at),
                    run=run)))
            return rows[key][1]

        coarse = [start]
        step = dt.timedelta(seconds=R20_SWEEP_STEP_SECONDS)
        while coarse[-1] + step <= end:
            coarse.append(coarse[-1] + step)
        if coarse[-1] < end:
            coarse.append(end)
        for visit_at in coarse:
            sample(visit_at)
        fine = dt.timedelta(seconds=R20_SWEEP_REFINED_STEP_SECONDS)
        for before, after in zip(coarse, coarse[1:]):
            if _r20_signature(sample(before)) == _r20_signature(sample(after)):
                continue
            visit_at = before + fine
            while visit_at < after:
                sample(visit_at)
                visit_at += fine
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    ordered = [rows[key] for key in sorted(rows, key=lambda k: rows[k][0])]
    sweep = [row for _visit, row in ordered]
    chosen = next((index for index, row in enumerate(sweep)
                   if row["admissible"]), None)
    if chosen is None:
        raise ValueError(
            f"no admissible R20 visit between {start.isoformat()} and "
            f"{end.isoformat()}: " + "; ".join(sorted({
                str(row["refusal"]) for row in sweep})))
    row = sweep[chosen]
    signature = _r20_signature(row)
    until = next((ordered[index][0] for index in range(chosen + 1, len(ordered))
                  if _r20_signature(sweep[index]) != signature), None)
    if until is None:
        until = ordered[-1][0] + fine
    return {
        "schemaVersion": 1, "window": {"start": start.isoformat(),
                                       "end": end.isoformat()},
        "stepSeconds": R20_SWEEP_STEP_SECONDS,
        "refinedStepSeconds": R20_SWEEP_REFINED_STEP_SECONDS,
        "sweep": [{k: v for k, v in item.items() if k != "pacing"}
                  for item in sweep],
        "visitAt": row["visitAt"], "admissibleUntil": until.isoformat(),
        "days": row["days"], "groupKeys": row["groupKeys"],
        "statedBoundSeconds": row["statedBoundSeconds"],
        "pacing": row["pacing"],
        "setupBoundSeconds": RETENTION_PREPASS_TIMEOUT_SECONDS,
    }


def _r20_visit_recheck(schedule: dict, census: dict, *,
                       visit_at: dt.datetime) -> dict:
    """#888 S1 §4.12 step 2: the census at the actual visit must give the
    chosen group set, `D` (the margin held) and the allowance's durable state
    (policy version, balance and its stamp), a stated bound no larger than
    the chosen one, inside the setup bound, at a visit inside the admissible
    window. Raises before any deletion otherwise. Allowance accrued between
    the chosen and the actual visit only lowers the debt, so the bound is
    compared as an upper limit, not for equality."""
    problems = []
    start = _parse_stamp(schedule.get("visitAt"))
    until = _parse_stamp(schedule.get("admissibleUntil"))
    if start is None or until is None or not start <= visit_at < until:
        problems.append(
            f"the visit {visit_at.isoformat()} is outside the admissible window "
            f"{schedule.get('visitAt')} to {schedule.get('admissibleUntil')}")
    try:
        choice = _retention_choice(census)
    except (KeyError, TypeError, ValueError) as exc:
        choice = None
        problems.append(f"the census at the visit is not admissible: {exc}")
    keys = sorted(list(group["key"]) for group in census.get("groups") or [])
    if keys != schedule.get("groupKeys"):
        problems.append("the due group set changed since the census sweep")
    if census.get("days") != schedule.get("days") or census.get("marginRefused"):
        problems.append("the retention setting D or its margin changed")
    chosen, now = schedule.get("pacing") or {}, census.get("pacing") or {}
    # Without a durable record the allowance starts at full credit as of
    # each census's own visit, so only a recorded state carries its stamp.
    fields = ("policyVersion", "balanceBytes") + (
        ("asOf",) if chosen.get("policyVersion") is not None else ())
    if any(chosen.get(field) != now.get(field) for field in fields):
        problems.append("the pacing allowance's durable state changed")
    if choice is not None and not (
            choice["statedBoundSeconds"] <= float(
                schedule.get("statedBoundSeconds") or 0)
            and choice["statedBoundSeconds"]
            <= RETENTION_PREPASS_TIMEOUT_SECONDS):
        problems.append("the stated bound grew past the chosen bound")
    if problems:
        raise ValueError("R20 visit recheck refused: " + "; ".join(problems))
    return {"matched": True, "visitAt": visit_at.isoformat(),
            "groupKeys": keys, "days": census.get("days"),
            "statedBoundSeconds": choice["statedBoundSeconds"],
            "pacing": now}


def _retention_durable_state(data_dir: pathlib.Path) -> dict:
    """The conversation store's retention facts, read-only: the visit stamp,
    the applied cutoff, the reclaim record and the freelist."""
    path = data_dir / "conversations.db"
    uri = f"file:{urllib.parse.quote(str(path))}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        def meta(name):
            row = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                               (name,)).fetchone()
            return None if row is None else row[0]
        record = _read_reclaim_record(conn)
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
        stamp = meta("conversation_retention_last_prune_at")
        applied = meta("conversation_retention_applied_cutoff")
    return {
        "lastPruneAt": stamp, "appliedCutoff": applied,
        "continuationCutoff": (record or {}).get("continuation_cutoff")
        if isinstance(record, dict) else None,
        "recordPresent": record is not None,
        "recordEligible": (record or {}).get("eligible")
        if isinstance(record, dict) else None,
        "opSeq": (record or {}).get("op_seq") if isinstance(record, dict) else None,
        "freelistBytes": freelist * page_size, "pageCount": page_count,
        "pageSize": page_size,
    }


def _parse_stamp(value) -> "dt.datetime | None":
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


class _MaintenanceRingReader:
    """Folds ONE dashboard process's `/api/debug/backend` maintenance ring
    into one ordered log and records any read whose window could have
    wrapped. The ring's sequence numbers are per process and start at 1
    (`_lib_tick_stats.record_maintenance_phase`), so each dashboard gets its
    own reader (review F5): two processes' rows share sequence numbers. The
    ring holds 16 records and evicts only when full, so a read whose oldest
    row is past the last seen sequence number (0 before the first read) has
    lost records unseen."""

    def __init__(self):
        self.rows: dict[int, dict] = {}
        self.gaps: list = []
        self.reads = 0
        self.last_max: "int | None" = None

    def fold(self, rows) -> None:
        rows = [row for row in rows or () if isinstance(row, dict)
                and type(row.get("seq")) is int]
        self.reads += 1
        if rows:
            low = min(row["seq"] for row in rows)
            seen = 0 if self.last_max is None else self.last_max
            if low > seen + 1:
                self.gaps.append([seen, low])
            for row in rows:
                self.rows[row["seq"]] = row
            high = max(row["seq"] for row in rows)
            self.last_max = high if self.last_max is None else max(
                self.last_max, high)

    def read(self, live) -> None:
        if live.proc.poll() is not None:
            raise RuntimeError("retention dashboard exited")
        status, raw, _latency = _request(live.port, "/api/debug/backend")
        if status == 200:
            self.fold((_strict_json(raw).get("tick") or {}).get("maintenance"))

    def ordered(self) -> list:
        return [self.rows[seq] for seq in sorted(self.rows)]


def _retention_deletion_complete(state: dict, started: dt.datetime,
                                 cutoff: str) -> bool:
    stamp = _parse_stamp(state.get("lastPruneAt"))
    applied = state.get("appliedCutoff")
    return (stamp is not None and stamp >= started
            and state.get("continuationCutoff") is None
            and isinstance(applied, str) and applied >= cutoff)


def _run_retention_when_due(args, receipt: dict, *, stop_after_first_delete=False,
                            census_run=None, schedule=None) -> dict:
    """#862 §9.1 R20 protocol 2 on the isolated copy, then protocol 3's
    configuration restore. ``stop_after_first_delete`` is the deliberately
    unfinished control: the dashboard stops after its first deletion, and
    the validator must reject the receipt. With a ``schedule`` (#888 S1
    §4.12) the pass waits for the chosen visit and rechecks the census there
    before it changes anything."""
    root = pathlib.Path(args.root).expanduser().resolve()
    data_dir = root / "data"
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    fingerprint = receipt["fixtureSourceFingerprint"]
    if _fixture_source_fingerprint(args.fixture_copy) != fingerprint:
        raise RuntimeError("operator fixture provenance changed before retention")
    binary = checkout / "bin" / "cctally"
    env = _fixture_env(root, production_shaped=True)
    config_path = data_dir / "config.json"
    original_config = config_path.read_bytes() if config_path.exists() else None
    original_days = _retention_days_of(data_dir)
    inherited = _reclaim_backlog_snapshot(data_dir)
    before_state = _retention_durable_state(data_dir)
    payload_before = _retention_payload_bytes(data_dir)
    family_before = _conversation_family_bytes(data_dir)
    # The census runs on a pre-pass snapshot (a CoW clone where available),
    # read-only, through the candidate's own module.
    if schedule is not None:
        chosen_visit = _parse_stamp(schedule.get("visitAt"))
        if chosen_visit is None:
            raise ValueError("the R20 schedule names no visit")
        while dt.datetime.now(dt.timezone.utc) < chosen_visit:
            _job_sleep(min(60.0, (chosen_visit - dt.datetime.now(
                dt.timezone.utc)).total_seconds() + 0.01))
    snapshot_dir = pathlib.Path(tempfile.mkdtemp(
        prefix="retention-census-", dir=root.parent))
    try:
        for suffix in ("", "-wal", "-shm"):
            source = pathlib.Path(f"{data_dir / 'conversations.db'}{suffix}")
            if source.exists():
                target = snapshot_dir / f"conversations.db{suffix}"
                _clone_or_copy2(str(source), str(target))
        visit_at = dt.datetime.now(dt.timezone.utc)
        census = _retention_census(checkout, env, snapshot_dir / "conversations.db",
                                   "census", {
                                       "visitAt": visit_at.isoformat(),
                                       "maxDays": RETENTION_MAX_DAYS,
                                       "marginSeconds": RETENTION_CENSUS_MARGIN_SECONDS,
                                       "marginRetries": 8,
                                   }, run=census_run)
    finally:
        shutil.rmtree(snapshot_dir, ignore_errors=True)
    recheck = None if schedule is None else _r20_visit_recheck(
        schedule, census, visit_at=visit_at)
    choice = _retention_choice(census)
    census_keys = {tuple(group["key"]) for group in census["groups"]}
    all_before = {tuple(group) for group in census["allGroups"]}
    _set_retention_days(data_dir, choice["days"])
    _make_retention_due(data_dir, dt.datetime.now(dt.timezone.utc))
    started_at = dt.datetime.now(dt.timezone.utc)
    started = time.monotonic()
    deadline = started + RETENTION_PREPASS_TIMEOUT_SECONDS
    ring = _MaintenanceRingReader()
    stopped_early = False
    deletion_seconds = None
    reclaim_decision = None
    try:
        with _live_regime_dashboard(
            root, binary, env, args.sync_interval, admit_initial_sync=False,
        ) as live:
            while time.monotonic() < deadline:
                ring.read(live)
                if stop_after_first_delete and any(
                        row.get("phase") == "delete" and row.get("outcome") == "ok"
                        for row in ring.rows.values()):
                    stopped_early = True
                    break
                state = _retention_durable_state(data_dir)
                if _retention_deletion_complete(state, started_at, choice["cutoff"]):
                    break
                _job_sleep(0.5)
            else:
                raise RuntimeError(
                    "the due deletion did not complete before its setup bound")
            deletion_seconds = time.monotonic() - started
            ring.read(live)
            if not stopped_early:
                reclaim_decision = _retention_census(
                    checkout, env, data_dir / "conversations.db", "reclaim", {},
                    run=census_run)
                if reclaim_decision["eligible"]:
                    while time.monotonic() < deadline:
                        ring.read(live)
                        state = _retention_durable_state(data_dir)
                        if (state.get("recordEligible") is not True and any(
                                row.get("phase") == "reclaim"
                                and row.get("outcome") == "ok"
                                and int(row.get("pages_reclaimed") or 0) > 0
                                for row in ring.rows.values())):
                            break
                        _job_sleep(0.5)
                    else:
                        raise RuntimeError(
                            "the eligible reclaim did not finish before its setup bound")
    finally:
        # Protocol 3: the measured arms keep the #857 configuration.
        if original_config is None:
            config_path.unlink(missing_ok=True)
        else:
            config_path.write_bytes(original_config)
    after_delete = _retention_durable_state(data_dir)
    post = _retention_census(checkout, env, data_dir / "conversations.db", "post",
                             {"cutoff": choice["cutoff"]}, run=census_run)
    all_after = {tuple(group) for group in post["allGroups"]}
    payload_after_delete = _retention_payload_bytes(data_dir)
    eligible_before_vacuum = after_delete.get("recordEligible") is True
    compaction = {"ran": False}
    visit_flipped = None
    settle_seconds = 0.0
    # The settle visit is another dashboard process with its own ring.
    settle_ring = _MaintenanceRingReader()
    if not stopped_early:
        compaction = _compact_reclaim_backlog(
            binary, env, data_dir,
            timeout_seconds=RECLAIM_COMPACTION_TIMEOUT_SECONDS)
        settle_started = time.monotonic()
        if eligible_before_vacuum:
            visit_flipped = False
            with _live_regime_dashboard(
                root, binary, env, args.sync_interval, admit_initial_sync=False,
            ) as live:
                settle_deadline = time.monotonic() + RECLAIM_SETTLE_TIMEOUT_SECONDS
                while time.monotonic() < settle_deadline:
                    settle_ring.read(live)
                    if _retention_durable_state(data_dir).get(
                            "recordEligible") is not True:
                        visit_flipped = True
                        break
                    _job_sleep(0.5)
        settle_seconds = time.monotonic() - settle_started
    final = _retention_durable_state(data_dir)
    payload_after = _retention_payload_bytes(data_dir)
    family_after = _conversation_family_bytes(data_dir)
    if _fixture_source_fingerprint(args.fixture_copy) != fingerprint:
        raise RuntimeError("operator fixture provenance changed during retention")
    operations = ring.ordered()
    deletes = [row for row in operations if row.get("phase") == "delete"]
    reclaims = [row for row in operations if row.get("phase") == "reclaim"]
    reclaim_charged = sum(int(row.get("charged_bytes") or 0) for row in reclaims
                          if row.get("outcome") == "ok")
    stamp = _parse_stamp(final.get("lastPruneAt"))
    now = dt.datetime.now(dt.timezone.utc)
    measurements = {
        "protocol": RETENTION_PROTOCOL,
        "durationSeconds": time.monotonic() - started,
        "days": choice["days"],
        "originalDays": original_days,
        "configurationRestored": (
            (config_path.read_bytes() if config_path.exists() else None)
            == original_config),
        "census": {
            "visitAt": census.get("visitAt"), "cutoff": choice["cutoff"],
            "pacing": census.get("pacing"),
            "mergedAppliedCutoff": census.get("mergedAppliedCutoff"),
            "appliedCutoffBefore": census.get("appliedCutoff"),
            "continuationCutoffBefore": census.get("continuationCutoff"),
            "lastPruneBefore": census.get("lastPruneAt"),
            "recordBefore": census.get("record"),
            "probedDays": census.get("probedDays"),
            "groups": census["groups"],
            "rateBytesPerMinute": census.get("rateBytesPerMinute"),
            "groupCount": choice["groupCount"], "rows": choice["rows"],
            "payloadBytes": choice["payloadBytes"],
            "allGroupCount": len(all_before),
            "marginSeconds": RETENTION_CENSUS_MARGIN_SECONDS,
        },
        "statedBoundSeconds": choice["statedBoundSeconds"],
        "setupBoundSeconds": RETENTION_PREPASS_TIMEOUT_SECONDS,
        "r20Recheck": recheck,
        "durationGate": {
            "toleranceSeconds": RETENTION_DURATION_TOLERANCE_SECONDS,
            "reclaimChargedBytes": reclaim_charged,
            "limitSeconds": _retention_duration_limit(
                choice["statedBoundSeconds"], reclaim_charged,
                census["rateBytesPerMinute"]),
        },
        "deletion": {
            "stoppedEarly": stopped_early,
            "durationSeconds": deletion_seconds,
            "startedAt": started_at.isoformat(),
            "lastPruneAfter": after_delete.get("lastPruneAt"),
            "appliedCutoffAfter": after_delete.get("appliedCutoff"),
            "continuationCutoffAfter": after_delete.get("continuationCutoff"),
            "expiredAtApplied": len(post["expiredAtApplied"]),
            "censusKeysRemaining": sorted(
                list(key) for key in census_keys & all_after),
            "otherGroupsMissing": sorted(
                list(key) for key in (all_before - census_keys) - all_after),
            "unexpectedGroups": sorted(
                list(key) for key in all_after - all_before),
            "deletedPayloadBytes": payload_before - payload_after_delete,
            "deleteOperations": deletes,
            "okDeleteCount": sum(row.get("outcome") == "ok" for row in deletes),
            # #1136 review F12: an unknown durable charge is never a zero
            # one; any makes the total unknown.
            "chargedBytes": (None if any(
                row.get("outcome") == "ok" and row.get("charged_bytes") is None
                for row in deletes) else sum(int(row.get("charged_bytes") or 0)
                                             for row in deletes)),
            "unknownCharges": sum(
                1 for row in deletes if row.get("outcome") == "ok"
                and row.get("charged_bytes") is None),
            "deletedRowsRing": sum(int(row.get("rows") or 0) for row in deletes),
            "opSeqBefore": before_state.get("opSeq"),
            "opSeqAfter": after_delete.get("opSeq"),
            "ringReads": ring.reads,
            "ringGaps": ring.gaps,
        },
        "reclaimDecision": None if reclaim_decision is None else {
            **{key: reclaim_decision.get(key) for key in (
                "eligible", "episodeActive", "freeBytes", "pageCount",
                "ratio", "thresholds")},
            "label": (None if reclaim_decision.get("eligible")
                      else RETENTION_NOT_ELIGIBLE_LABEL),
            "reclaimOperations": reclaims,
        },
        "compaction": compaction,
        "settlement": {
            "durationSeconds": settle_seconds,
            "ringReads": settle_ring.reads,
            "ringGaps": settle_ring.gaps,
            "operations": settle_ring.ordered(),
            "eligibleBeforeVacuum": eligible_before_vacuum,
            "visitFlipped": visit_flipped,
            "freelistBytes": final.get("freelistBytes"),
            "recordEligible": final.get("recordEligible"),
            "continuationCutoff": final.get("continuationCutoff"),
            "stampAgeSeconds": (None if stamp is None
                                else (now - stamp).total_seconds()),
        },
        "familyBytesBefore": family_before,
        "familyBytesAfter": family_after,
        "reclaimedBytes": family_before - family_after,
        "deletedPayloadBytes": payload_before - payload_after,
        "inheritedPendingBytes": inherited["pendingBytes"] or 0,
        "inheritedFreelistBytes": inherited["freelistBytes"],
    }
    finished_at = dt.datetime.now(dt.timezone.utc)
    return {
        "provenance": {
            "host": receipt["measurementHost"],
            "fixtureSourceFingerprint": fingerprint,
            "startedAt": started_at.isoformat(),
            "finishedAt": finished_at.isoformat(),
            "command": {"argv": [sys.executable, *sys.argv], "exitCode": 0},
        },
        "execution": {"durationMs": measurements["durationSeconds"] * 1000,
                      "stdout": "", "stderr": ""},
        "measurements": measurements,
    }


def _retention_when_due_problems(metrics: dict) -> "list[str]":
    """Validate R20 protocol 2's receipt from its durable-state observations
    alone: the census, durable completion with the deleted key set equal to
    the census set, the product's reclaim decision and its effect, and
    settlement. Returns every problem; empty means verified."""
    problems = []
    if metrics.get("protocol") != RETENTION_PROTOCOL:
        return [f"retention protocol is not {RETENTION_PROTOCOL}"]
    census = metrics.get("census") or {}
    groups = census.get("groups") or []
    if not groups:
        problems.append("the census due set is empty")
    rows = sum(int(group.get("rows") or 0) for group in groups)
    payload = sum(int(group.get("payloadBytes") or 0) for group in groups)
    if census.get("groupCount") != len(groups) or census.get("rows") != rows \
            or census.get("payloadBytes") != payload:
        problems.append("the census totals do not match its groups")
    if any(group.get("rows") != group.get("candidateRows") for group in groups):
        problems.append("a census group's rows disagree with the candidate's count")
    bound = metrics.get("statedBoundSeconds")
    pacing = census.get("pacing")
    if not (isinstance(pacing, dict) and type(pacing.get("debtBytes")) is int
            and pacing["debtBytes"] >= 0):
        problems.append("the census did not record the allowance's pacing state")
    try:
        expected_bound = _retention_stated_bound(
            groups, census.get("rateBytesPerMinute"),
            (pacing or {}).get("debtBytes") or 0)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        expected_bound = None
    if not (_finite_nonnegative(bound) and expected_bound is not None
            and math.isclose(float(bound), expected_bound)
            and float(bound) <= RETENTION_PREPASS_TIMEOUT_SECONDS):
        problems.append("the stated paced bound is missing, wrong or over the setup bound")
    # #888 S1 §4.13: the bound the pass ran under is recorded and checked on
    # load, so a receipt cannot carry a relaxed bound.
    setup = metrics.get("setupBoundSeconds")
    if not (type(setup) is not bool and _finite_nonnegative(setup)
            and setup == RETENTION_PREPASS_TIMEOUT_SECONDS
            and _finite_nonnegative(bound) and float(setup) >= float(bound)):
        problems.append(
            f"setupBoundSeconds is missing or is not the "
            f"{RETENTION_PREPASS_TIMEOUT_SECONDS} s setup bound at or above "
            "the stated bound")
    if not (type(metrics.get("days")) is int and metrics["days"] >= 1):
        problems.append("the retention setting D is missing")
    if metrics.get("configurationRestored") is not True:
        problems.append("the original retention configuration was not restored")
    deletion = metrics.get("deletion") or {}
    cutoff = census.get("cutoff")
    started = _parse_stamp(deletion.get("startedAt"))
    stamp = _parse_stamp(deletion.get("lastPruneAfter"))
    if deletion.get("stoppedEarly"):
        problems.append("the deletion pass was stopped before durable completion")
    if started is None or stamp is None or stamp < started:
        problems.append("the visit stamp is not at or after the pass's start")
    if deletion.get("continuationCutoffAfter") is not None:
        problems.append("a continuation cutoff remains after the pass")
    applied = deletion.get("appliedCutoffAfter")
    if not (isinstance(applied, str) and isinstance(cutoff, str) and applied >= cutoff):
        problems.append("the applied cutoff is before the census cutoff")
    if deletion.get("expiredAtApplied") != 0:
        problems.append("expired groups remain at the applied cutoff")
    if deletion.get("censusKeysRemaining"):
        problems.append(f"{len(deletion['censusKeysRemaining'])} census group(s) "
                        "were not deleted")
    if deletion.get("otherGroupsMissing"):
        problems.append(f"{len(deletion['otherGroupsMissing'])} group(s) outside "
                        "the census were deleted")
    if deletion.get("unexpectedGroups"):
        problems.append("groups appeared during the pass")
    if deletion.get("deletedPayloadBytes") != payload:
        problems.append("deleted payload bytes do not match the census")
    if deletion.get("ringGaps"):
        problems.append("the maintenance ring wrapped between reads")
    operations = deletion.get("deleteOperations")
    if not isinstance(operations, list) or not all(
            isinstance(row, dict) for row in operations):
        problems.append("the ring's delete operations are not retained")
        operations = []
    ok_deletes = [row for row in operations if row.get("outcome") == "ok"]
    if (deletion.get("okDeleteCount") != len(ok_deletes)
            or deletion.get("deletedRowsRing") != sum(
                int(row.get("rows") or 0) for row in operations)):
        problems.append("the ring's delete totals are not its retained operations")
    if deletion.get("okDeleteCount") != len(groups):
        problems.append("the ring's successful deletions do not match the census groups")
    if deletion.get("deletedRowsRing") != rows:
        problems.append("the ring's deleted rows do not match the census rows")
    decision = metrics.get("reclaimDecision")
    reclaim_charged = sum(
        int(row.get("charged_bytes") or 0)
        for row in ((decision or {}).get("reclaimOperations") or ())
        if isinstance(row, dict) and row.get("outcome") == "ok")
    gate = metrics.get("durationGate") or {}
    duration = deletion.get("durationSeconds")
    try:
        limit = _retention_duration_limit(
            float(bound), reclaim_charged, census.get("rateBytesPerMinute"))
    except (TypeError, ValueError, ZeroDivisionError):
        limit = None
    if not (gate.get("toleranceSeconds") == RETENTION_DURATION_TOLERANCE_SECONDS
            and gate.get("reclaimChargedBytes") == reclaim_charged
            and limit is not None and _finite_nonnegative(gate.get("limitSeconds"))
            and math.isclose(float(gate["limitSeconds"]), limit)):
        problems.append("the duration gate is missing or not the stated bound's")
    if not _finite_nonnegative(duration) or limit is None or float(duration) > limit:
        problems.append("the measured deletion duration is unmeasured or over the "
                        "stated bound plus its tolerance")
    if not isinstance(decision, dict) or not isinstance(decision.get("eligible"), bool):
        problems.append("the product's reclaim decision is missing")
    else:
        reclaims = decision.get("reclaimOperations") or []
        if decision["eligible"]:
            if not any(row.get("outcome") == "ok"
                       and int(row.get("pages_reclaimed") or 0) > 0
                       for row in reclaims):
                problems.append("eligible reclaim recorded no reclaim/ok phase "
                                "with pages reclaimed")
        else:
            if reclaims:
                problems.append("a reclaim phase ran although reclaim was not eligible")
            if decision.get("label") != RETENTION_NOT_ELIGIBLE_LABEL:
                problems.append("an ineligible reclaim is not labelled")
    settlement = metrics.get("settlement") or {}
    if settlement.get("ringGaps"):
        problems.append("the settle visit's maintenance ring wrapped between reads")
    if settlement.get("eligibleBeforeVacuum") and not (
            type(settlement.get("ringReads")) is int and settlement["ringReads"] > 0):
        problems.append("the settle visit's maintenance ring was never read")
    if any(isinstance(row, dict) and row.get("phase") == "delete"
           for row in settlement.get("operations") or ()):
        problems.append("the settle visit deleted rows outside the census pass")
    if settlement.get("freelistBytes") != 0:
        problems.append("settlement left freelist pages")
    if settlement.get("recordEligible") is True:
        problems.append("settlement left an eligible reclaim record")
    if settlement.get("continuationCutoff") is not None:
        problems.append("settlement left a continuation cutoff")
    age = settlement.get("stampAgeSeconds")
    if not (_finite_nonnegative(age) and float(age) < RETENTION_THROTTLE_SECONDS):
        problems.append("the settled visit stamp is not fresh")
    if settlement.get("eligibleBeforeVacuum") and settlement.get("visitFlipped") is not True:
        problems.append("no dashboard visit cleared the eligible record after compaction")
    before = metrics.get("familyBytesBefore")
    after = metrics.get("familyBytesAfter")
    if not (type(before) is int and type(after) is int
            and metrics.get("reclaimedBytes") == before - after):
        problems.append("reclaimedBytes does not equal the family-byte change")
    if metrics.get("deletedPayloadBytes") != payload:
        problems.append("the pass's deleted payload bytes do not match the census")
    return problems


def _defer_clone_retention(data_dir: pathlib.Path) -> dict:
    """Retention off and the visit stamp now, for a staged clone's rebuild;
    a missing config.json (the product defaults) is restored as missing."""
    config_path = data_dir / "config.json"
    original = config_path.read_bytes() if config_path.exists() else None
    config = {} if original is None else _strict_json(original)
    if not isinstance(config, dict) or not isinstance(
            config.setdefault("conversation", {}), dict):
        raise ValueError("the clone's retention configuration is not an object")
    days = config["conversation"].get("retention_days")
    config["conversation"]["retention_days"] = 0
    _set_meta(data_dir / "conversations.db",
              "conversation_retention_last_prune_at",
              dt.datetime.now(dt.timezone.utc).isoformat())
    config_path.write_text(json.dumps(config, sort_keys=True) + "\n")
    return {"config": original, "retentionDays": days,
            "configSha256": None if original is None
            else hashlib.sha256(original).hexdigest()}


def _restore_clone_configuration(data_dir: pathlib.Path, deferred: dict) -> bool:
    config_path = data_dir / "config.json"
    if deferred["config"] is None:
        config_path.unlink(missing_ok=True)
    else:
        config_path.write_bytes(deferred["config"])
    current = config_path.read_bytes() if config_path.exists() else None
    return current == deferred["config"]


def _quiet_arm_admission_problems(data_dir: pathlib.Path, arm_seconds: float, *,
                                  now: "dt.datetime | None" = None) -> "list[str]":
    """R20 protocol 3: before a quiet measurement arm, the staged store has
    a completed due pass, no continuation, no eligible reclaim, an empty
    freelist, and a visit stamp young enough that the 24 h throttle covers
    the whole arm."""
    state = _retention_durable_state(data_dir)
    now = dt.datetime.now(dt.timezone.utc) if now is None else now
    problems = []
    if state.get("continuationCutoff") is not None:
        problems.append("a retention continuation is pending")
    if state.get("recordEligible") is True:
        problems.append("reclaim is eligible")
    if state.get("freelistBytes"):
        problems.append(f"{state['freelistBytes']} freelist bytes remain")
    # #862 Task B (Codex Q1): a completed due pass applied its cutoff (the
    # product merges it as each deletion commits and again when the visit
    # completes, `_stamp_retention_complete`). A fresh stamp alone is not
    # one: cold preparation writes the stamp when it defers retention.
    if _parse_stamp(state.get("appliedCutoff")) is None:
        problems.append("no completed due retention pass applied a cutoff")
    stamp = _parse_stamp(state.get("lastPruneAt"))
    if stamp is None:
        problems.append("the retention visit stamp is absent")
    elif (now - stamp).total_seconds() + float(arm_seconds) >= RETENTION_THROTTLE_SECONDS:
        problems.append("the visit throttle would expire inside the arm")
    return problems


def _frontier_expiry_from_checkout(checkout: pathlib.Path) -> float | None:
    """Read the literal runtime policy without importing a foreign checkout."""
    try:
        tree = ast.parse(
            (checkout / "bin" / "_lib_ingest_frontier.py").read_text())
    except (OSError, SyntaxError):
        return None
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(target, ast.Name) and
                   target.id == "FRONTIER_CERTIFICATE_MAX_AGE_SECONDS"
                   for target in node.targets):
            continue
        if isinstance(node.value, ast.Constant) and isinstance(
            node.value.value, (int, float)) and not isinstance(
            node.value.value, bool):
            value = float(node.value.value)
            return value if math.isfinite(value) else None
        return None
    return None


def _fixture_env(
    root: pathlib.Path, *, production_shaped: bool = False,
) -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        "CCTALLY_DATA_DIR": str(root / "data"),
        "CLAUDE_CONFIG_DIR": str(root / "claude"),
        "CODEX_HOME": ",".join(str(path) for path in sorted(root.glob("codex-*"))),
        "HOME": str(root / "home"),
        "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        "CCTALLY_DISABLE_TELEMETRY": "1",
    })
    # #888 S1 §4.11: a provider root the invoking shell pointed elsewhere
    # must never reach a fixture command; inside a job its temporary files
    # go to the job's W/tmp/<step>/ on the external volume.
    for name in _PROVIDER_ROOT_OVERRIDES:
        env.pop(name, None)
    job = _active_job()
    if job is not None and job.tmp is not None:
        # A `_LongJob`, or a regime child inside one (`_InheritedJob`).
        env["TMPDIR"] = env["SQLITE_TMPDIR"] = str(job.tmp)
    if production_shaped:
        # A production copy must exercise current retention, windows and
        # freshness. Inheriting a fixture pin can move all three out of the
        # copied population and make a large-store run vacuous.
        env.pop("CCTALLY_AS_OF", None)
    else:
        env["CCTALLY_AS_OF"] = "2026-01-07T00:00:00Z"
    return env


def _isolated_frontier_hook_documents(
    binary: pathlib.Path, root: pathlib.Path,
    *, hook_key_root: pathlib.Path | None = None,
) -> dict[pathlib.Path, str]:
    """Render the exact hook files installed by this soak harness."""
    claude_command = f"{shlex.quote(str(binary))} hook-tick"
    settings_path = root / "home" / ".claude" / "settings.json"
    expected = {
        settings_path: json.dumps({
            "hooks": {
                event: [{
                    "matcher": "*" if event == "PostToolBatch" else "",
                    "hooks": [{
                        "type": "command", "command": claude_command,
                    }],
                }]
                for event in ("PostToolBatch", "Stop", "SubagentStop")
            },
        }, indent=2, sort_keys=True) + "\n",
    }

    codex_command = (
        f"{shlex.quote(str(binary))} hook-tick --foreground --source codex")
    codex_payload = json.dumps({
        "hooks": {
            event: [{"hooks": [{
                "type": "command", "command": codex_command, "timeout": 30,
            }]}]
            for event in ("Stop", "SubagentStop")
        },
    }, indent=2, sort_keys=True) + "\n"
    for codex_home in sorted(root.glob("codex-*")):
        if not (codex_home / "sessions").is_dir():
            continue
        hooks_path = codex_home / "hooks.json"
        config_path = codex_home / "config.toml"
        state_rows = []
        for token in ("stop", "subagent_stop"):
            key_path = ((hook_key_root / codex_home.name / "hooks.json")
                        if hook_key_root is not None else hooks_path)
            key = f"{key_path}:{token}:0:0"
            state_rows.append(
                f"{json.dumps(key)} = {{ trusted_hash = "
                f"\"cctally-soak-isolated\", enabled = true }}")
        expected[hooks_path] = codex_payload
        expected[config_path] = (
            "[hooks.state]\n" + "\n".join(state_rows) + "\n")
    return expected


def _prepare_isolated_frontier_hooks(
    binary: pathlib.Path, root: pathlib.Path,
) -> None:
    """Refresh recognized generated hooks and log inside a disposable clone.

    A normalized source may carry documents from an earlier checkout and
    measurement root. Validate every existing document against that recorded
    origin before changing any file in the clone.
    """
    binary = pathlib.Path(binary).expanduser().resolve()
    root = pathlib.Path(root).expanduser().resolve()
    expected = _isolated_frontier_hook_documents(binary, root)
    log_path = root / "dashboard-soak.log"
    if any(path.is_symlink() or (path.exists() and not path.is_file())
           for path in expected) or (
        log_path.is_symlink() or (log_path.exists() and not log_path.is_file())
    ):
        raise ValueError("unrecognized pre-existing isolated measurement artifact")
    existing = {path: path.read_text() for path in expected if path.is_file()}
    if existing and set(existing) != set(expected):
        raise ValueError("incomplete pre-existing isolated measurement hook set")

    old_expected = {}
    marker_path = root / ".cctally-soak-normalized.json"
    if marker_path.is_symlink():
        raise ValueError("invalid prior hook provenance")
    if marker_path.is_file():
        try:
            marker = json.loads(marker_path.read_text())
            origin_root = pathlib.Path(marker["root"])
            fingerprint = marker["fixtureSourceFingerprint"]
            base_fields = {"schemaVersion", "root", "fixtureSourceFingerprint"}
            retained_fields = base_fields | {
                "retainedPriorSourceRoot", "retainedPriorSourceSha256"}
            if (set(marker) not in (base_fields, retained_fields)
                    or marker["schemaVersion"] != 1
                    or not origin_root.is_absolute()
                    or not isinstance(fingerprint, str)
                    or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None):
                raise ValueError("invalid prior hook provenance")
            if set(marker) == retained_fields:
                prior_root = pathlib.Path(marker["retainedPriorSourceRoot"])
                prior_digest = marker["retainedPriorSourceSha256"]
                if (origin_root != root or not prior_root.is_absolute()
                        or prior_root.is_symlink()
                        or prior_root.resolve() != prior_root
                        or prior_root == root
                        or not isinstance(prior_digest, str)
                        or re.fullmatch(r"[0-9a-f]{64}", prior_digest) is None
                        or _source_tree_digest(prior_root) != prior_digest):
                    raise ValueError("invalid prior hook provenance")
            if existing:
                settings_path = root / "home" / ".claude" / "settings.json"
                settings = json.loads(existing[settings_path])
                old_command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
                command = shlex.split(old_command)
                old_binary = pathlib.Path(command[0])
                if (command[1:] != ["hook-tick"]
                        or not old_binary.is_absolute()
                        or old_binary.name != "cctally"
                        or old_binary.parent.name != "bin"):
                    raise ValueError("invalid prior hook provenance")
                old_expected = _isolated_frontier_hook_documents(
                    old_binary, root, hook_key_root=origin_root)
        except (KeyError, IndexError, TypeError, ValueError, OSError) as exc:
            raise ValueError("invalid prior hook provenance") from exc

    for path, payload in existing.items():
        if payload != expected[path] and payload != old_expected.get(path):
            raise ValueError(
                f"unrecognized pre-existing isolated measurement hook document: {path}")
    if log_path.exists() and (
        not old_expected or set(existing) != set(expected)
    ):
        raise ValueError("unrecognized pre-existing isolated measurement log")

    if log_path.exists():
        log_path.unlink()
    # A changed Codex hook command must re-record its trust, as Codex itself
    # does when the user re-trusts the edited hook: the product reads a
    # `hooks.json` newer than its `config.toml` as `installed_unverified` and
    # certifies nothing (#862 M1 D1). A rebind to another binary changes only
    # the command, so `config.toml`'s bytes are the same and must be written
    # anyway; `expected` lists each `config.toml` after its `hooks.json`.
    rewrite = {path for path, payload in expected.items()
               if existing.get(path) != payload}
    rewrite |= {path.with_name("config.toml") for path in rewrite
                if path.name == "hooks.json"}
    for path, payload in expected.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if path in rewrite:
            path.write_text(payload)


def _copy_stress_sources(root: pathlib.Path) -> list[pathlib.Path]:
    created = []
    claude_sources = sorted((root / "claude" / "projects").rglob("*.jsonl"))
    codex_sources = sorted(root.glob("codex-*/sessions/**/*.jsonl"))
    if claude_sources:
        target = root / "claude" / "projects" / "soak-added" / "soak.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(claude_sources[0], target)
        created.append(target)
    if codex_sources:
        codex_root = next(
            parent for parent in codex_sources[0].parents
            if parent.name.startswith("codex-"))
        target = codex_root / "sessions" / "soak-added" / "soak.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(codex_sources[0], target)
        created.append(target)
    return created


def _cleanup_stress_sources(paths: list[pathlib.Path]) -> None:
    for path in paths:
        try:
            path.unlink()
        except FileNotFoundError:
            continue


def _rotate_codex_accounts(root: pathlib.Path) -> dict[pathlib.Path, bytes]:
    """Rotate scratch auth identities so account-scoped caches re-key live."""
    auth_paths = sorted(root.glob("codex-*/auth.json"))
    if len(auth_paths) < 2:
        return {}
    originals = {path: path.read_bytes() for path in auth_paths}
    for index, path in enumerate(auth_paths):
        path.write_bytes(originals[auth_paths[(index + 1) % len(auth_paths)]])
    return originals


def _restore_codex_accounts(originals: dict[pathlib.Path, bytes]) -> None:
    for path, payload in originals.items():
        path.write_bytes(payload)


def _set_offline_config(env: dict[str, str], binary: pathlib.Path) -> None:
    _launch_run(
        [str(binary), "config", "set", "update.check.enabled", "false"],
        env=env, stdout=subprocess.DEVNULL, check=True,
    )


def _foreground_stats_rebuild(binary: pathlib.Path, env: dict[str, str],
                              what: str):
    """A copied store keeps its source build's stats epoch. The candidate's
    first stats read would detach the product's epoch rebuild and refuse
    with "retry shortly", so run the manual product form in the foreground
    before anything reads the index. Returns the completed process."""
    try:
        stats = _launch_run(
            [str(binary), "db", "rebuild", "--db", "stats", "--json"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=STATS_INDEX_REBUILD_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "stats index rebuild exceeded its setup bound") from exc
    if stats.returncode != 0:
        raise RuntimeError(
            f"{what} stats index rebuild failed: "
            + (stats.stderr or stats.stdout)[-2000:])
    return stats


# #888 S1 D7: the bound on the opens that finish a copied store's pending
# cache migrations (050 saves 50,000 Claude rows per open, so the full-size
# corpus's 550,054 rows need 11), and each open's own setup bound.
CACHE_MIGRATION_DRAIN_MAX_OPENS = 120
CACHE_MIGRATION_DRAIN_OPEN_TIMEOUT_SECONDS = 1800

_CACHE_MIGRATION_DRAIN_BODY = r'''
import hashlib
c = _tree()
cache = c._load_sibling("_cctally_cache")
db = c._load_sibling("_cctally_db")
conn = cache.open_cache_db()
try:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    done = set()
    for table in ("schema_migrations", "schema_migrations_skipped"):
        done |= {row[0] for row in conn.execute(f"SELECT name FROM {table}")}
    meta = conn.execute("SELECT key, value FROM cache_meta ORDER BY key").fetchall()
finally:
    conn.close()
registry = [m.name for m in db._CACHE_MIGRATIONS]
_emit({"userVersion": version, "registrySize": len(registry),
       "pending": [name for name in registry if name not in done],
       "metaDigest": hashlib.sha256(
           json.dumps(meta, default=str).encode()).hexdigest()})
'''


def _drain_pending_cache_migrations(binary: pathlib.Path,
                                    env: dict[str, str]) -> dict:
    """#888 S1 D7: finish the build's own upgrade of a copied store.

    A chunked cache migration stays pending across opens (050 saves 50,000
    Claude rows per open), and while any migration is pending the dispatcher
    holds user_version, so the candidate refuses Codex history
    (`_require_codex_tier_migration`) and `cache-sync --rebuild` exits 3.
    Opens the cache through the build's own opener, in a tree child bound to
    `binary`'s checkout, until user_version reaches the registry: what a
    user's next commands do after an upgrade. Raises when an open changes
    nothing or the bound runs out. Returns the record of the opens."""
    checkout = pathlib.Path(binary).parent.parent
    started = time.monotonic()
    states: list[dict] = []
    for _ in range(CACHE_MIGRATION_DRAIN_MAX_OPENS):
        try:
            answer = _tree_child(
                checkout, _CACHE_MIGRATION_DRAIN_BODY, [], env,
                run=_launch_run,
                timeout=CACHE_MIGRATION_DRAIN_OPEN_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                "a cache migration open exceeded its setup bound") from exc
        state = {key: answer.get(key) for key in
                 ("userVersion", "registrySize", "pending", "metaDigest")}
        if (isinstance(state["userVersion"], int)
                and state["userVersion"] == state["registrySize"]):
            record = {"opens": len(states) + 1,
                      "seconds": round(time.monotonic() - started, 3),
                      "first": (states or [state])[0], "last": state}
            print(f"production clone cache migrations: {record['opens']} "
                  f"open(s), user_version {record['first']['userVersion']}"
                  f" -> {state['userVersion']} in {record['seconds']} s",
                  file=sys.stderr, flush=True)
            return record
        if states and state == states[-1]:
            raise RuntimeError(
                f"a cache open made no progress: pending {state['pending']}, "
                f"user_version {state['userVersion']} of "
                f"{state['registrySize']}")
        states.append(state)
    raise RuntimeError(
        f"pending cache migrations did not finish within "
        f"{CACHE_MIGRATION_DRAIN_MAX_OPENS} opens: {states[-1]['pending']}")


def _stats_rebuild_record(stats, *, sidecar_present: bool) -> dict:
    """#888 S1 §4.6: the candidate's first `db rebuild --db stats --json` on
    a clone, kept (no longer discarded) with whether the segment-summary
    sidecar existed when it started. Its `segmentElision` counters are the
    elision proof."""
    try:
        result = _strict_json((getattr(stats, "stdout", None) or "").encode())
        parse_error = None
    except ValueError as exc:
        result, parse_error = None, str(exc)
    return {"sidecarPresent": bool(sidecar_present),
            "exitCode": getattr(stats, "returncode", None), "result": result,
            "parseError": parse_error}


def _stats_rebuild_problems(record) -> "list[str]":
    """#888 S1 §4.6's elision proof over a retained `statsRebuild` record,
    every problem INVALID: a missing record, a sidecar present when the
    rebuild started, or an elision counter (`elidedSegments`) that is not
    the integer 0. A segment with no summary is scanned, so a clone without
    the sidecar proves every projected segment was read."""
    if not isinstance(record, dict):
        return ["the first stats rebuild's record is not retained"]
    problems = []
    if record.get("sidecarPresent") is not False:
        problems.append("the journal's segment-summary sidecar existed (or was "
                        "unrecorded) when the first stats rebuild started")
    result = record.get("result")
    elision = result.get("segmentElision") if isinstance(result, dict) else None
    elided = elision.get("elidedSegments") if isinstance(elision, dict) else None
    if type(elided) is not int or elided != 0:
        problems.append(f"the first stats rebuild's elidedSegments is "
                        f"{elided!r}, not the integer 0")
    return problems


def _initialize_production_clone(
    binary: pathlib.Path, env: dict[str, str], data_dir: pathlib.Path,
    fixture_fingerprint: str,
) -> dict:
    """Rebuild relocated derived stores while preserving retention due state.
    Returns the first stats rebuild's record (`_stats_rebuild_record`)."""
    conversations = data_dir / "conversations.db"
    marker = None
    marker_present = False
    with contextlib.closing(sqlite3.connect(conversations)) as conn:
        row = conn.execute(
            "SELECT value FROM cache_meta WHERE key=?",
            ("conversation_retention_last_prune_at",),
        ).fetchone()
        if row is not None:
            marker_present = True
            marker = row[0]

    sidecar_present = os.path.lexists(data_dir / "journal" / _SEGMENT_SIDECAR)
    stats_rebuild = _stats_rebuild_record(
        _foreground_stats_rebuild(binary, env, "production clone"),
        sidecar_present=sidecar_present)
    _drain_pending_cache_migrations(binary, env)

    result = _launch_run(
        [str(binary), "cache-sync", "--rebuild", "--source", "all"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "production clone cache rebuild failed: " + result.stderr[-2000:])

    with contextlib.closing(sqlite3.connect(conversations)) as conn:
        if marker_present:
            conn.execute(
                "INSERT INTO cache_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("conversation_retention_last_prune_at", marker),
            )
        else:
            conn.execute(
                "DELETE FROM cache_meta WHERE key=?",
                ("conversation_retention_last_prune_at",),
            )
        conn.commit()
    marker = {
        "schemaVersion": 1,
        "root": str(data_dir.parent.resolve()),
        "fixtureSourceFingerprint": fixture_fingerprint,
    }
    (data_dir.parent / ".cctally-soak-normalized.json").write_text(
        json.dumps(marker, sort_keys=True) + "\n")
    return stats_rebuild


def _initialize_deferred_retention_clone(
    binary: pathlib.Path, env: dict[str, str], data_dir: pathlib.Path,
    fixture_fingerprint: str,
) -> dict:
    """Keep the copied corpus intact until the recorded retention prepass.

    A from-zero cache rebuild forces transcript pruning even when the daily
    throttle is fresh. Disable retention only around that rebuild, then
    restore the clone's exact configuration before the dashboard starts.
    """
    config_path = data_dir / "config.json"
    original_config = config_path.read_bytes()
    config = _strict_json(original_config)
    if not isinstance(config, dict):
        raise ValueError("copied fixture config is not an object")
    conversation = config.setdefault("conversation", {})
    if not isinstance(conversation, dict):
        raise ValueError("copied fixture conversation config is not an object")
    conversation["retention_days"] = 0
    with contextlib.closing(sqlite3.connect(data_dir / "conversations.db")) as conn:
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("conversation_retention_last_prune_at",
             dt.datetime.now(dt.timezone.utc).isoformat()),
        )
        conn.commit()
    config_path.write_text(json.dumps(config, sort_keys=True) + "\n")
    try:
        return _initialize_production_clone(
            binary, env, data_dir, fixture_fingerprint)
    finally:
        config_path.write_bytes(original_config)


def _vacuum_small_fixture_rebuild_freelist(
    binary: pathlib.Path, env: dict[str, str], data_dir: pathlib.Path,
) -> None:
    """Drain pages freed by small-fixture normalization before its probes."""
    try:
        _require_no_reclaim_backlog(data_dir)
        return
    except ValueError as exc:
        if "freelist bytes" not in str(exc):
            raise
    result = _launch_run(
        [str(binary), "db", "vacuum", "--db", "conversations"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "small fixture rebuild-page vacuum failed: " + result.stderr[-2000:])
    _require_no_reclaim_backlog(data_dir)


def _prepared_clone_matches(
    root: pathlib.Path, fixture_fingerprint: str,
) -> bool:
    try:
        marker = json.loads(
            (root / ".cctally-soak-normalized.json").read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(marker, dict):
        return False
    base_marker = {
            "schemaVersion": 1,
            "root": str(root.resolve()),
            "fixtureSourceFingerprint": fixture_fingerprint,
        }
    prior_root = marker.get("retainedPriorSourceRoot")
    prior_digest = marker.get("retainedPriorSourceSha256")
    if prior_root is not None or prior_digest is not None:
        if (not isinstance(prior_root, str) or
                not isinstance(prior_digest, str) or
                len(prior_digest) != 64 or
                not pathlib.Path(prior_root).is_absolute() or
                pathlib.Path(prior_root).is_symlink() or
                pathlib.Path(prior_root).resolve() == root.resolve()):
            return False
        base_marker["retainedPriorSourceRoot"] = prior_root
        base_marker["retainedPriorSourceSha256"] = prior_digest
    structure_matches = (
        marker == base_marker
        and (root / "data" / "cache.db").is_file()
        and (root / "data" / "conversations.db").is_file()
        and (root / "claude" / "projects").is_dir()
        and bool(list(root.glob("codex-*/sessions")))
    )
    if not structure_matches:
        return False
    try:
        _retained_prior_roots(root, marker)
        return bool(_prepared_source_cursor_evidence(root))
    except (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError):
        return False


RETAINED_PRIOR_CHAIN_LIMIT = 8


def _retained_prior_roots(
    root: pathlib.Path, marker: dict, *, verify_digests: bool = True,
) -> list[pathlib.Path]:
    """The verified prior roots whose transcript cursors a clone may retain.

    #862 I8d H5. A clone of a clone keeps the conversation cursors of every
    root its lineage was ever re-rooted from, because only
    `conversation_source_files` keeps rows across a re-root. Each marker
    names one prior root, and each prior root's own marker names the next,
    so the lineage is a chain the harness wrote. Every link must bind its
    own root, name a distinct absolute non-symlink root, and still hold the
    exact source bytes, names and mtimes its digest recorded; a missing,
    malformed, looping or longer-than-RETAINED_PRIOR_CHAIN_LIMIT chain
    refuses. What this protects is unchanged from the one-link form: a
    retained row is only ever accepted against a still-present source whose
    content is proven to be the one that row was ingested from.
    ``verify_digests=False`` walks and binds the chain without rehashing the
    sources, for a caller whose admission already hashed them."""
    roots: list[pathlib.Path] = []
    seen = {str(pathlib.Path(root).resolve())}
    current = marker
    while "retainedPriorSourceRoot" in current or "retainedPriorSourceSha256" in current:
        prior_text = current.get("retainedPriorSourceRoot")
        digest = current.get("retainedPriorSourceSha256")
        if (not isinstance(prior_text, str) or not isinstance(digest, str)
                or not _HEX64.fullmatch(digest)):
            raise ValueError("retained prior source provenance is malformed")
        prior = pathlib.Path(prior_text)
        if (not prior.is_absolute() or prior.is_symlink() or not prior.is_dir()
                or str(prior.resolve()) in seen):
            raise ValueError("retained prior source provenance changed")
        if len(roots) >= RETAINED_PRIOR_CHAIN_LIMIT:
            raise ValueError("retained prior source chain is too long")
        if verify_digests and _source_tree_digest(prior) != digest:
            raise ValueError("retained prior source bytes changed")
        seen.add(str(prior.resolve()))
        roots.append(prior)
        marker_path = prior / _NORMALIZED_MARKER
        if marker_path.is_symlink() or not marker_path.is_file():
            break  # the lineage starts at this root
        current = _strict_json(marker_path.read_bytes())
        keys = set(current) if isinstance(current, dict) else None
        if (keys not in (_MARKER_BASE_KEYS, _MARKER_BASE_KEYS | _MARKER_RETAINED_KEYS)
                or current.get("schemaVersion") != 1
                or current.get("root") != prior_text):
            raise ValueError("retained prior root's marker does not bind it")
    return roots


def _prepared_source_cursor_evidence(root: pathlib.Path) -> dict:
    """Require both derived stores to describe the current source generation."""
    # #862 I8g H6: a sustained regime that ran on this root left its own
    # targets in it; they are no part of the prepared population.
    harness = _harness_written_sources(root)
    claude = [path for path in sorted((root / "claude" / "projects").rglob("*.jsonl"))
              if str(path) not in harness]
    codex = [path for path in sorted(root.glob("codex-*/sessions/**/*.jsonl"))
             if str(path) not in harness]
    if not claude or not codex:
        raise ValueError("prepared clone lacks a provider source population")
    expected = {}
    for provider, paths in (("claude", claude), ("codex", codex)):
        entries = {}
        for path in paths:
            if not path.is_file() or path.is_symlink():
                raise ValueError("prepared source is missing or symlinked")
            entries[str(path)] = path.stat()
        expected[provider] = entries
    marker = _strict_json((root / ".cctally-soak-normalized.json").read_bytes())
    prior_expected = {}
    for prior_root in _retained_prior_roots(root, marker, verify_digests=False):
        for path in claude:
            old = prior_root / path.relative_to(root)
            if old.is_symlink() or not old.is_file():
                raise ValueError("retained prior Claude source is missing")
            prior_expected[str(old)] = old.stat()
    rails = (
        ("cache.db", "session_files", "claude", False, False),
        ("cache.db", "codex_session_files", "codex", True, True),
        ("conversations.db", "conversation_source_files", "claude", True, False),
        ("conversations.db", "codex_conversation_source_files", "codex", True, False),
    )
    evidence = {}
    for db_name, table, provider, has_inode, has_complete in rails:
        columns = "path,size_bytes,mtime_ns,last_byte_offset"
        if has_inode:
            columns += ",inode"
        if has_complete:
            columns += ",ingest_complete"
        uri = (root / "data" / db_name).resolve().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
            rows = [row for row in
                    conn.execute(f"SELECT {columns} FROM {table}").fetchall()
                    if row[0] not in harness]
        if len(rows) < len(expected[provider]):
            raise ValueError(f"{table} source population is incomplete")
        seen = set()
        retained_prior = 0
        for row in rows:
            path, size, mtime, offset = row[:4]
            st = expected[provider].get(path)
            if st is None and table == "conversation_source_files":
                st = prior_expected.get(path)
                if st is not None:
                    retained_prior += 1
            if (st is None or path in seen or size != st.st_size or
                    mtime != st.st_mtime_ns or offset != st.st_size):
                raise ValueError(f"{table} cursor identity or offset mismatches source")
            seen.add(path)
            if has_inode and row[4] != st.st_ino:
                raise ValueError(f"{table} inode mismatches source")
            if has_complete and row[5] != 1:
                raise ValueError(f"{table} ingest is incomplete")
        if not set(expected[provider]).issubset(seen):
            raise ValueError(f"{table} source population is incomplete")
        if len(rows) != len(expected[provider]) + retained_prior:
            raise ValueError(f"{table} source population has unexpected rows")
        evidence[table] = len(expected[provider])
        if retained_prior:
            evidence["retainedPriorClaudeConversationSources"] = retained_prior
    uri = (root / "data" / "cache.db").resolve().as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        markers = dict(conn.execute(
            "SELECT key,value FROM cache_meta WHERE key IN "
            "('claude_ingest_walk_complete',"
            "'dashboard_codex_full_walk_complete')"))
    claude_marker = markers.get("claude_ingest_walk_complete")
    try:
        claude_finished = dt.datetime.fromisoformat(str(claude_marker))
    except ValueError as exc:
        raise ValueError("prepared clone lacks caught-up cache markers") from exc
    if (set(markers) != {"claude_ingest_walk_complete",
                         "dashboard_codex_full_walk_complete"}
            or claude_finished.tzinfo is None
            or markers["dashboard_codex_full_walk_complete"] != "1"):
        raise ValueError("prepared clone lacks caught-up cache markers")
    evidence["cacheMarkers"] = markers
    return evidence


# -- #888 S1 §4.3, §4.7, §4.9, §4.14: quiet paired arms and graded verdicts ----

#: The quiet production-copy protocol of the paired arms (§4.3).
QUIET_PROTOCOL = "pairedQuietV1"
#: `run_soak` roles (§4.3). The paired roles measure the deferred-retention
#: corpus; `producerDirect` the verified R20 root; `preparedRegime` is the
#: `--execute-regime` child; anything else is `synthetic`.
PAIRED_ROLES = ("pairedBefore", "pairedAfter", "compareCandidate")
SOAK_ROLES = ("synthetic", *PAIRED_ROLES, "producerDirect", "preparedRegime")
#: The candidate's forced-retention debt key
#: (`bin/_lib_conversation_retention.py`); a tree whose source does not
#: define it (`2eb71fe`) cannot arm it.
FORCED_RETENTION_DEBT_KEY = "codex_conversation_forced_retention_owed"
#: A quiet arm's admission budget beyond its quiet and measured seconds: the
#: dashboard's initial sync (bounded at 1,800 s), the manual-refresh and
#: memory-settle phases and the shutdown, all before the shutdown capture.
QUIET_ARM_ALLOWANCE_SECONDS = 3600
_RECLAIM_RECORD_KEY = "conversation_retention_reclaim_pending"


def _module_constant(path: pathlib.Path, name: str):
    """A literal module-level constant of a checkout's source, read without
    importing it; None when the file or the assignment is absent."""
    try:
        tree = ast.parse(path.read_text())
    except (OSError, SyntaxError, ValueError):
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == name
                for target in node.targets):
            if isinstance(node.value, ast.Constant):
                return node.value.value
            return None
    return None


def _checkout_quiet_sources(checkout: pathlib.Path) -> dict:
    """#888 S1 §4.3's source evidence for a tree: whether its dashboards
    publish a maintenance ring (`_lib_tick_stats.record_maintenance_phase`)
    and whether it defines the forced-retention debt. `2eb71fe` does
    neither, so its ring checks are `notApplicable`."""
    checkout = pathlib.Path(checkout)
    try:
        tick = ast.parse((checkout / "bin" / "_lib_tick_stats.py").read_text())
        ring = any(isinstance(node, ast.FunctionDef)
                   and node.name == "record_maintenance_phase"
                   for node in tick.body)
    except (OSError, SyntaxError, ValueError):
        ring = False
    debt = _module_constant(checkout / "bin" / "_lib_conversation_retention.py",
                            "FORCED_RETENTION_DEBT_KEY")
    if debt is not None and debt != FORCED_RETENTION_DEBT_KEY:
        raise ValueError(f"{checkout} names the forced-retention debt "
                         f"{debt!r}, not {FORCED_RETENTION_DEBT_KEY!r}")
    return {"ringPublished": ring, "debtKeyDefined": debt is not None}


def _conversation_freelist_bytes(data_dir: pathlib.Path) -> int:
    uri = f"file:{urllib.parse.quote(str(data_dir / 'conversations.db'))}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        return (int(conn.execute("PRAGMA freelist_count").fetchone()[0])
                * int(conn.execute("PRAGMA page_size").fetchone()[0]))


def _quiet_state(data_dir: pathlib.Path) -> dict:
    """The raw retention facts a quiet arm records at admission and at
    shutdown, read-only: the visit stamp, the applied cutoff, the reclaim
    record's text, the freelist and the forced-retention debt's value."""
    uri = f"file:{urllib.parse.quote(str(data_dir / 'conversations.db'))}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        def meta(name):
            row = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                               (name,)).fetchone()
            return None if row is None else row[0]
        freelist = (int(conn.execute("PRAGMA freelist_count").fetchone()[0])
                    * int(conn.execute("PRAGMA page_size").fetchone()[0]))
        return {"lastPruneAt": meta("conversation_retention_last_prune_at"),
                "appliedCutoff": meta("conversation_retention_applied_cutoff"),
                "reclaimRecordText": meta(_RECLAIM_RECORD_KEY),
                "freelistBytes": freelist,
                "debt": meta(FORCED_RETENTION_DEBT_KEY)}


def _quiet_admission_facts(data_dir: pathlib.Path, arm_seconds: float, *,
                           debt_key_defined: bool,
                           now: "dt.datetime | None" = None) -> dict:
    """The raw facts a validator needs to recompute an admission verdict:
    the state, the admission time, the arm's budget and whether the tree
    defines the forced-retention debt (§4.3)."""
    now = dt.datetime.now(dt.timezone.utc) if now is None else now
    return {**_quiet_state(data_dir),
            "admittedAt": now.isoformat().replace("+00:00", "Z"),
            "budgetSeconds": float(arm_seconds),
            "debtKeyDefined": bool(debt_key_defined)}


def _reclaim_record_of(facts: dict) -> "tuple[dict | None, str | None]":
    text = facts.get("reclaimRecordText")
    if text in (None, ""):
        return None, None
    try:
        record = json.loads(text)
    except (TypeError, ValueError):
        return None, "the reclaim record is malformed"
    if not isinstance(record, dict):
        return None, "the reclaim record is malformed"
    return record, None


def _admission_verdict(facts, *, completed_pass: bool) -> "list[str]":
    """An admission verdict recomputed from its raw facts. The deferred form
    (paired roles, small regimes) refuses a continuation, eligible reclaim,
    a non-zero freelist, a missing stamp, a stamp whose age plus the arm's
    budget reaches the 24 h throttle, and an armed forced-retention debt on
    a tree that defines it; `completed_pass` adds #862's completed-due-pass
    requirement (`producerDirect`, full-size regimes). A deferral stamp is
    never a completed pass."""
    if not isinstance(facts, dict):
        return ["the admission facts are not retained"]
    problems = []
    record, malformed = _reclaim_record_of(facts)
    if malformed:
        problems.append(malformed)
    elif record is not None:
        if record.get("continuation_cutoff") is not None:
            problems.append("a retention continuation is pending")
        try:
            pending, _backlog = _reclaim_record_pending(record)
        except ValueError:
            problems.append("the reclaim record is malformed")
        else:
            if pending:
                problems.append("reclaim is eligible")
    freelist = facts.get("freelistBytes")
    if type(freelist) is not int or freelist != 0:
        problems.append(f"{freelist!r} freelist bytes remain")
    if completed_pass and _parse_stamp(facts.get("appliedCutoff")) is None:
        problems.append("no completed due retention pass applied a cutoff")
    stamp = _parse_stamp(facts.get("lastPruneAt"))
    admitted = _parse_stamp(facts.get("admittedAt"))
    budget = facts.get("budgetSeconds")
    if stamp is None:
        problems.append("the retention visit stamp is absent")
    elif admitted is None or isinstance(budget, bool) or \
            not _finite_nonnegative(budget):
        problems.append("the admission time or the arm's budget is unrecorded")
    elif (admitted - stamp).total_seconds() + float(budget) >= \
            RETENTION_THROTTLE_SECONDS:
        problems.append("the visit throttle would expire inside the arm")
    defined = facts.get("debtKeyDefined")
    if type(defined) is not bool:
        problems.append("whether the tree defines the forced-retention debt "
                        "is unrecorded")
    elif defined and facts.get("debt") not in (None, ""):
        problems.append("the forced-retention debt is armed")
    return problems


def _deferred_quiet_admission_problems(data_dir: pathlib.Path,
                                       arm_seconds: float, *,
                                       debt_key_defined: bool) -> "list[str]":
    """#888 S1 §4.3's deferred admission for the paired roles and small
    regime clones, read from the store now (`_admission_verdict`)."""
    return _admission_verdict(
        _quiet_admission_facts(data_dir, arm_seconds,
                               debt_key_defined=debt_key_defined),
        completed_pass=False)


def _ring_observation(phase: str, diagnostic) -> dict:
    """One raw `tick.maintenance` read of a quiet arm's dashboard; `rows` is
    None when the read carried no ring at all."""
    tick = diagnostic.get("tick") if isinstance(diagnostic, dict) else None
    rows = tick.get("maintenance") if isinstance(tick, dict) else None
    return {"phase": phase,
            "rows": json.loads(json.dumps(rows)) if isinstance(rows, list)
            else None}


def _quiet_ring_problems(ring) -> "list[str]":
    """The ring verdict recomputed from the raw observations (§4.3): INVALID
    on any `delete` or `reclaim` row of any outcome, a malformed row, a gap
    (`_MaintenanceRingReader`'s rule, so a first observation above seq 1 is
    one), a missing ring on a publishing tree, or observations that do not
    run from the dashboard's first read to a final read before shutdown. A
    tree that publishes no ring is `notApplicable`."""
    if not isinstance(ring, dict) or type(ring.get("applicable")) is not bool:
        return ["the maintenance ring's applicability is unrecorded"]
    if ring["applicable"] is False:
        return []
    observations = ring.get("observations")
    if not isinstance(observations, list) or not observations:
        return ["the maintenance ring was never observed"]
    problems = []
    phases = [o.get("phase") if isinstance(o, dict) else None
              for o in observations]
    if phases[0] != "initial":
        problems.append("the ring observations do not start at the "
                        "dashboard's first read")
    if phases[-1] != "final":
        problems.append("no final ring observation follows the measured "
                        "interval")
    reader = _MaintenanceRingReader()
    for phase, observation in zip(phases, observations):
        rows = observation.get("rows") if isinstance(observation, dict) else None
        if not isinstance(rows, list):
            problems.append(f"the {phase} read carried no maintenance ring")
            continue
        malformed = [row for row in rows if not (
            isinstance(row, dict) and type(row.get("seq")) is int
            and isinstance(row.get("phase"), str))]
        if malformed:
            problems.append(f"the {phase} read carried {len(malformed)} "
                            "malformed ring row(s)")
        reader.fold(rows)
    for low, high in reader.gaps:
        problems.append(f"the ring lost records between seq {low} and {high}")
    for row in reader.ordered():
        if row.get("phase") in ("delete", "reclaim"):
            problems.append(f"the ring shows a retention {row['phase']} phase "
                            f"({row.get('outcome')!r}, seq {row['seq']})")
    return problems


def _quiet_checks(quiet: dict, role, reference) -> dict:
    """Every check of a `pairedQuiet` or `regimeQuiet` object, recomputed
    from its raw facts: admission, population, ring, stamps, recovery."""
    checks = {}
    paired = role in PAIRED_ROLES
    checks["admission"] = _admission_verdict(
        quiet.get("admission"), completed_pass=not paired)
    population = []
    stress = quiet.get("stressSources")
    shutdown = quiet.get("populationShutdown")
    if not isinstance(stress, list) or not all(isinstance(p, str)
                                               for p in stress):
        population.append("the stress-source exclusion list is missing")
    elif not isinstance(shutdown, dict) or sorted(
            shutdown.get("excluded") or []) != sorted(stress):
        population.append("the shutdown capture does not exclude exactly the "
                          "stress sources")
    admission = quiet.get("populationAdmission")
    if reference is not None:
        population.extend(_population_problems(
            f"{role} admission", admission, reference))
    elif quiet.get("populationReferenceDigest") is not None:
        population.append("no population reference was given to recompute "
                          "the admission check against")
    population.extend(_population_problems(f"{role} shutdown", shutdown,
                                           admission))
    checks["population"] = population
    checks["ring"] = _quiet_ring_problems(quiet.get("ring"))
    stamps = []
    first = quiet.get("admission")
    last = quiet.get("shutdownState")
    if not isinstance(first, dict) or not isinstance(last, dict):
        stamps.append("the admission or shutdown retention state is missing")
    else:
        for key, label in (("lastPruneAt", "prune stamp (lastPruneAt)"),
                           ("appliedCutoff", "applied cutoff")):
            if first.get(key) != last.get(key):
                stamps.append(f"the {label} changed during the arm: "
                              f"{first.get(key)!r} -> {last.get(key)!r}")
        before_record, _bad = _reclaim_record_of(first)
        after_record, _bad = _reclaim_record_of(last)
        if (before_record or {}).get("op_seq") != (after_record or {}).get(
                "op_seq"):
            stamps.append("the reclaim record's op_seq changed during the arm")
    checks["stamps"] = stamps
    recovery = quiet.get("recovery")
    checks["recovery"] = [] if recovery is None or not paired else (
        [] if isinstance(recovery, dict)
        and recovery.get("retentionDeferred") is True
        and recovery.get("configRestored") is True
        else ["the recovery rebuild did not run deferred with the "
              "configuration restored"])
    return checks


def _paired_quiet_problems(receipt: dict, reference: "dict | None") -> "list[str]":
    """#888 S1 §4.3: the quiet evidence of a paired arm (`pairedQuiet`) or
    of the producer's direct soak (`regimeQuiet`), every verdict recomputed
    from the raw facts against `reference` (R0 or P0), never trusted; a
    stored verdict that disagrees with the recomputation is a problem."""
    role = receipt.get("role") if isinstance(receipt, dict) else None
    key = "regimeQuiet" if role == "producerDirect" else "pairedQuiet"
    quiet = receipt.get(key) if isinstance(receipt, dict) else None
    if not isinstance(quiet, dict):
        return [f"the arm's {key} evidence is missing"]
    problems = []
    if quiet.get("protocol") != QUIET_PROTOCOL or quiet.get("role") != role:
        problems.append(f"{key} is not {QUIET_PROTOCOL} evidence for the "
                        f"{role} role")
    checks = _quiet_checks(quiet, role, reference)
    for name in sorted(checks):
        problems.extend(checks[name])
    if role in PAIRED_ROLES and quiet.get("recovery") is None and \
            ((receipt.get("stress") or {}).get("cacheRebuild") is True):
        problems.append("the arm's recovery rebuild left no deferral record")
    if quiet.get("checks") != checks:
        problems.append(f"the stored {key} verdict disagrees with its "
                        "recomputation")
    return problems


def _arm_cpu_statistics(samples) -> dict:
    """#888 S1 §4.7: an arm's nearest-rank p99 and maximum of `cpuPercent`
    over its retained samples, with the count; `{"unmeasured": reason}`
    when a sample is missing or non-finite."""
    if not isinstance(samples, list) or not samples:
        return {"unmeasured": "no process samples are retained"}
    values = []
    for row in samples:
        value = row.get("cpuPercent") if isinstance(row, dict) else None
        if isinstance(value, bool) or not _finite_nonnegative(value):
            return {"unmeasured": "a CPU sample is missing or non-finite"}
        values.append(float(value))
    return {"p99": nearest_rank_p99(values), "max": max(values),
            "sampleCount": len(values)}


def _arm_cpu_problems(receipt: dict, label: str) -> "list[str]":
    """INVALID problems of one arm's CPU record: samples that cannot give a
    statistic, or a reported `armCpu` (a falsified p99 included) that is not
    the recomputation. Gating the candidate's p99 stays `evaluate_receipt`'s."""
    receipt = receipt if isinstance(receipt, dict) else {}
    recomputed = _arm_cpu_statistics(receipt.get("samples"))
    if "unmeasured" in recomputed:
        return [f"the {label}'s CPU statistics are unmeasured: "
                f"{recomputed['unmeasured']}"]
    if receipt.get("armCpu") != recomputed:
        return [f"the {label}'s reported armCpu {receipt.get('armCpu')!r} "
                f"is not the recomputed {recomputed!r}"]
    return []


def _receipt_verdict(*, fail, invalid) -> "tuple[str, int]":
    """#888 S1 §4.14: `invalid` (exit 2) on any invalid problem, whatever
    else holds; else `fail` (exit 1) on any fail problem; else `pass`."""
    if invalid:
        return "invalid", 2
    if fail:
        return "fail", 1
    return "pass", 0


@contextlib.contextmanager
def _retention_deferred_config(data_dir: pathlib.Path):
    """`conversation.retention_days` 0 around a rebuild, the original
    configuration bytes restored on success and on failure; yields the
    record the receipt keeps."""
    config_path = data_dir / "config.json"
    original = config_path.read_bytes() if config_path.exists() else None
    config = {} if original is None else _strict_json(original)
    if not isinstance(config, dict) or not isinstance(
            config.setdefault("conversation", {}), dict):
        raise ValueError("the clone's retention configuration is not an object")
    config["conversation"]["retention_days"] = 0
    record = {"retentionDeferred": True, "configRestored": False,
              "configSha256": None if original is None
              else hashlib.sha256(original).hexdigest()}
    config_path.write_text(json.dumps(config, sort_keys=True) + "\n")
    try:
        yield record
    finally:
        if original is None:
            config_path.unlink(missing_ok=True)
        else:
            config_path.write_bytes(original)
        current = config_path.read_bytes() if config_path.exists() else None
        record["configRestored"] = current == original
        if current != original:
            raise RuntimeError("the clone's configuration was not restored")


def run_soak(args, *, role: str = "synthetic",
             population_reference: "dict | None" = None) -> dict:
    """One measured dashboard arm. `role` (#888 S1 §4.3) selects how a
    production copy is initialized, admitted, observed and recovered: the
    paired roles defer retention through initialization and recovery, are
    admitted deferred and capture their population against
    `population_reference` (R0 or P0); `producerDirect` reuses the verified
    R20 root (its `statsRebuild` is the prepass's,
    `args.prepared_stats_rebuild`), is admitted against #862's completed
    pass and keeps today's recovery, its shutdown capture checked against
    its admission capture (and against `population_reference` when given);
    `synthetic` and `preparedRegime` keep today's behaviour."""
    if role not in SOAK_ROLES:
        raise ValueError(f"unknown soak role {role!r}")
    if role == "preparedRegime" and not getattr(args, "reuse_prepared_root",
                                                 False):
        raise ValueError("preparedRegime measures a prepared clone; it is "
                         "never re-initialized")
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    binary = checkout / "bin" / "cctally"
    if not binary.is_file():
        raise ValueError(f"checkout has no bin/cctally: {checkout}")
    root = pathlib.Path(args.root).expanduser().resolve()
    fixture_source = getattr(args, "fixture_copy", None)
    source_fingerprint = (
        _fixture_source_fingerprint(fixture_source) if fixture_source else None)
    reuse_prepared = bool(getattr(args, "reuse_prepared_root", False))
    if reuse_prepared:
        if not fixture_source or not _prepared_clone_matches(
            root, source_fingerprint
        ):
            raise ValueError("prepared production clone is missing or mismatched")
        fixture_kind = "isolatedProductionCopy"
    else:
        fixture_kind = _prepare_fixture(
            root, fixture_source, args.scale, args.seed)
    if fixture_source and _fixture_source_fingerprint(fixture_source) != source_fingerprint:
        raise RuntimeError("operator fixture copy changed during materialization")
    env = _fixture_env(root, production_shaped=fixture_source is not None)
    _set_offline_config(env, binary)
    if fixture_source is not None:
        _prepare_isolated_frontier_hooks(binary, root)
    data_dir = root / "data"
    source_conversation_store_bytes = (data_dir / "conversations.db").stat().st_size
    paired = role in PAIRED_ROLES
    stats_rebuild = None
    if fixture_source is not None and not reuse_prepared:
        if paired or getattr(args, "defer_retention_for_evidence", False):
            # #888 S1 §4.3: a paired arm measures the corpus as copied; it
            # never ages the throttle (`_make_retention_due`).
            stats_rebuild = _initialize_deferred_retention_clone(
                binary, env, data_dir, source_fingerprint)
        else:
            stats_rebuild = _initialize_production_clone(
                binary, env, data_dir, source_fingerprint)
            _make_retention_due(data_dir, dt.datetime.now(dt.timezone.utc))
    elif reuse_prepared:
        stats_rebuild = getattr(args, "prepared_stats_rebuild", None)
    # #888 S1 §4.3: the quiet evidence of a production copy's paired arm or
    # the producer's direct soak.
    quiet = None
    if fixture_source is not None and (paired or role == "producerDirect"):
        quiet = _quiet_arm_admit(
            args, role, binary, env, root, data_dir, checkout,
            population_reference)
    stress_sources: list[str] = []
    ring_observations: list[dict] = []
    retention = _retention_state(data_dir, dt.datetime.now(dt.timezone.utc))
    sqlite_before = _sqlite_settings(data_dir)
    log_path = root / "dashboard-soak.log"
    log = log_path.open("w+", encoding="utf-8")
    created: list[pathlib.Path] = []
    auth_originals: dict[pathlib.Path, bytes] = {}
    sampling = contextlib.ExitStack()
    proc = _launch(
        [sys.executable, str(binary), "dashboard", "--port", "0",
         "--host", "127.0.0.1", "--no-browser", "--sync-interval",
         str(args.sync_interval), "--tz", "Etc/UTC"],
        stdout=subprocess.PIPE, stderr=log, text=True, bufsize=1, env=env,
    )
    # §4.11: the dashboard start is inside the guarded region, so a startup
    # failure also stops the dashboard.
    try:
        selector = selectors.DefaultSelector()
        assert proc.stdout is not None
        selector.register(proc.stdout, selectors.EVENT_READ)
        port = None
        startup = []
        deadline = time.monotonic() + 180
        while port is None and time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            for key, _mask in selector.select(timeout=0.2):
                line = key.fileobj.readline()
                if not line:
                    continue
                startup.append(line.rstrip())
                match = re.search(r"localhost:(\d+)", line)
                if match:
                    port = int(match.group(1))
                    break
        selector.close()
        if port is None:
            log.seek(0)
            raise RuntimeError(
                f"dashboard did not bind: stdout={startup!r} stderr={log.read()!r}")

        initial_debug, initial_ready_latency = _wait_for_initial_sync(port)
        diagnosis_503_count, initial_diagnosis_latency = _wait_for_diagnosis(port)
        injected_503_count, recovery_latency = _exercise_diagnosis_recovery(
            port, data_dir)
        diagnosis_503_count += injected_503_count

        samples = []
        api_latency = [
            initial_ready_latency, *initial_diagnosis_latency, *recovery_latency,
        ]
        reconnect_latency = []
        rail_latency = []
        live_tail_latency = []
        reader_latency = []
        diagnostics = [initial_debug]
        ring_observations.append(_ring_observation("initial", initial_debug))
        added = rebuilt = rebuild_executed = False
        rebuild_due = False
        rebuild_recovery = None
        mutation_started: float | None = None
        mutation_from_tick_seq: int | None = None
        mutation_to_render_ms: float | None = None
        memory_admission_measured = False
        memory_admission_targets: dict[str, int] = {}
        memory_admission_observed: dict[str, int] = {}
        initial_tick_seq = int(
            (initial_debug.get("tick") or {}).get("tick_seq", 0))
        queued_status, queued_body, queued_response_latency = _post(
            port, "/api/sync?refresh=0&queue=1")
        manual_queued_latency = _settle_manual_refresh(
            port, queued_status, queued_body, queued_response_latency,
            initial_debug)
        manual_refresh_latency, manual_refresh_refused = (
            _synchronous_refreshes(port))
        large_reader_exercised = False
        quiet_window = None
        job = _active_job()
        if isinstance(job, _LongJob):
            # §4.11: foreign-load samples during the measured interval.
            sampling.enter_context(job.sampling())
        quiet_window = _measure_quiet_window(
            port, proc, getattr(args, "quiet_seconds", 180.0))
        started = time.monotonic()
        while time.monotonic() - started < args.duration_seconds:
            elapsed = time.monotonic() - started
            if not added and elapsed >= args.duration_seconds / 3:
                mutation_started = time.monotonic()
                mutation_from_tick_seq = int(
                    samples[-1]["tickSeq"] if samples else initial_tick_seq)
                created = _copy_stress_sources(root)
                # §4.2: the soak's only input writes, excluded from the
                # shutdown capture and persisted with it.
                stress_sources.extend(
                    path.relative_to(root).as_posix() for path in created)
                auth_originals = _rotate_codex_accounts(root)
                added = True
            if not rebuilt and elapsed >= args.duration_seconds * 2 / 3:
                _cleanup_stress_sources(created)
                created = []
                _restore_codex_accounts(auth_originals)
                auth_originals = {}
                if not getattr(args, "skip_rebuild_stress", False):
                    rebuild_due = True
                rebuilt = True

            for host_header in ("127.0.0.1", "invalid.example"):
                status, _body, latency = _request(
                    port, "/api/data", host_header=host_header)
                if status != 200:
                    raise RuntimeError(f"/api/data answered {status}")
                api_latency.append(latency)
                reconnect_latency.append(
                    _sse_reconnect(port, host_header=host_header))
            status, body, latency = _request(
                port, "/api/conversations?limit=25")
            if status not in (200, 404):
                raise RuntimeError(
                    f"/api/conversations answered {status}: {body[:400]!r}")
            api_latency.append(latency)
            rail_latency.append(latency)
            if not large_reader_exercised and status == 200:
                browse = json.loads(body)
                conversations = browse.get("conversations") or []
                if conversations:
                    session_id = str(conversations[0].get("session_id") or "")
                    if session_id:
                        encoded = urllib.parse.quote(session_id, safe="")
                        live_tail_latency.append(_sse_reconnect(
                            port, path=f"/api/conversation/{encoded}/events"))
                        for suffix in ("?limit=500", "/outline"):
                            status, detail, detail_latency = _request(
                                port, f"/api/conversation/{encoded}{suffix}")
                            if status != 200:
                                raise RuntimeError(
                                    f"large reader {suffix} answered {status}: "
                                    f"{detail[:400]!r}")
                            reader_latency.append(detail_latency)
                        large_reader_exercised = True
            status, body, latency = _request(port, DIAGNOSIS_PATH)
            if status == 503:
                diagnosis_503_count += 1
            elif status != 200:
                raise RuntimeError(
                    f"{DIAGNOSIS_PATH} answered {status}: {body[:400]!r}")
            api_latency.append(latency)

            status, raw, latency = _request(port, "/api/debug/backend")
            if status != 200:
                raise RuntimeError(f"debug endpoint answered {status}")
            api_latency.append(latency)
            diagnostic = json.loads(raw)
            diagnostics.append(diagnostic)
            ring_observations.append(_ring_observation("sample", diagnostic))
            process_sample = _process_sample(proc.pid)
            memory = diagnostic.get("memory") or {}
            latest_tick = ((diagnostic.get("tick") or {}).get("records") or [])
            if (
                mutation_to_render_ms is None
                and mutation_started is not None
                and latest_tick
                and int(latest_tick[-1].get("seq") or -1)
                    > int(mutation_from_tick_seq or -1)
                and latest_tick[-1].get("dispatch") == "full"
            ):
                mutation_to_render_ms = (
                    time.monotonic() - mutation_started) * 1000
            samples.append({
                "elapsedSeconds": round(elapsed, 3),
                **process_sample,
                "diskBytes": _disk_bytes(data_dir),
                "ownerEstimatedBytes": int(memory.get("ownerEstimatedBytes", 0)),
                "ownerCeilingBytes": int(memory.get("ownerCeilingBytes", 0)),
                "tickSeq": int((diagnostic.get("tick") or {}).get("tick_seq", 0)),
                "dispatch": latest_tick[-1].get("dispatch") if latest_tick else None,
            })
            remaining = args.sample_seconds
            while remaining > 0 and proc.poll() is None:
                chunk = min(0.25, remaining)
                _job_sleep(chunk)
                remaining -= chunk
            if proc.poll() is not None:
                raise RuntimeError(f"dashboard exited early with {proc.returncode}")
        final_transient, final_latency = _wait_for_diagnosis(port, timeout=60)
        diagnosis_503_count += final_transient
        api_latency.extend(final_latency)
        # The source aggregate is verified off the publisher thread. Wait for
        # the latest stress generation so a zero/stale counter cannot pass as
        # memory evidence. Baseline checkouts predate this field and are not
        # held to a contract they do not implement.
        # The two deep measurements are deliberately serialized and each is
        # capped at 25% of one core. Give the second owner enough time to prove
        # the post-stress generation without trading that CPU bound for speed.
        admission_deadline = time.monotonic() + 120
        while time.monotonic() < admission_deadline:
            status, raw, _latency = _request(port, "/api/debug/backend")
            if status != 200:
                raise RuntimeError("debug endpoint unavailable during memory settle")
            diagnostic = json.loads(raw)
            owners = (diagnostic.get("memory") or {}).get("owners") or {}
            measured_owners = {
                name: owners[name]
                for name in (
                    "codexSourceAccelerators", "snapshotAccelerators")
                if name in owners
            }
            if not measured_owners:
                memory_admission_measured = True
                break
            if not memory_admission_targets:
                memory_admission_targets = {
                    name: int(owner.get("currentGeneration", 0))
                    for name, owner in measured_owners.items()
                }
            for name, owner in measured_owners.items():
                measured_generation = int(owner.get("measuredGeneration", -1))
                if (
                    int(owner.get("estimatedBytes", 0) or 0) > 0
                    and measured_generation >= memory_admission_targets[name]
                    and int(owner.get("measurementErrorCount", 0) or 0) == 0
                ):
                    memory_admission_observed[name] = measured_generation
            diagnostics.append(diagnostic)
            ring_observations.append(_ring_observation("settle", diagnostic))
            if set(memory_admission_observed) == set(memory_admission_targets):
                memory_admission_measured = True
                break
            time.sleep(0.25)
        if quiet is not None:
            # §4.3: the final ring observation, after the measured interval
            # and before shutdown.
            status, raw, _latency = _request(port, "/api/debug/backend")
            ring_observations.append(_ring_observation(
                "final", json.loads(raw) if status == 200 else None))
    finally:
        sampling.close()
        _cleanup_stress_sources(created)
        _restore_codex_accounts(auth_originals)
        if proc.poll() is None:
            proc.terminate()
        shutdown_started = time.monotonic()
        try:
            proc.wait(timeout=15)
            clean = proc.returncode == 0
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            clean = False
        shutdown_seconds = time.monotonic() - shutdown_started
        log.close()

    if quiet is not None:
        # §4.2, §4.3: the shutdown capture, before any recovery rebuild.
        _quiet_arm_shutdown(quiet, root, data_dir, stress_sources,
                            ring_observations)
    # Transcript recovery deliberately refuses to replace conversations.db
    # while any process has the DB family open. Finish the live measurement,
    # stop its dashboard, then rebuild and prove a new dashboard can publish.
    if rebuild_due:
        rebuild_command = [str(binary), "cache-sync", "--rebuild", "--source",
                           "all"]
        if paired and fixture_source is not None:
            # §4.3: a paired arm's recovery rebuild runs with retention
            # deferred; the original configuration bytes are back before
            # the unmeasured recovery dashboard starts.
            with _retention_deferred_config(data_dir) as deferral:
                result = _launch_run(
                    rebuild_command, env=env, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE, text=True)
            if quiet is not None:
                quiet["recovery"] = deferral
        else:
            result = _launch_run(
                rebuild_command, env=env, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, text=True,
            )
        if result.returncode != 0:
            raise RuntimeError(
                "post-dashboard cache rebuild failed: "
                + result.stderr[-2000:])
        with _live_regime_dashboard(
            root, binary, env, args.sync_interval,
            diagnostic_path=root / "post-rebuild-initial-sync-diagnostics.json",
            diagnostic_phase="post-rebuild",
        ) as recovered:
            status, _body, latency = _request(recovered.port, "/api/data")
            if status != 200:
                raise RuntimeError(
                    f"post-rebuild dashboard /api/data answered {status}")
            rebuild_recovery = {"apiStatus": status, "apiLatencyMs": latency}
        rebuild_executed = True

    latest = diagnostics[-1] if diagnostics else {}
    tick = latest.get("tick") or {}
    retention["ran"] = any(
        row.get("phase") == "delete" and row.get("outcome") == "ok"
        for diagnostic in diagnostics
        for row in (diagnostic.get("tick") or {}).get("maintenance", ())
    )
    main_duty = _cpu_duty(tick.get("records"))
    conversation_duty = _cpu_duty(tick.get("conversation_sync"))
    combined_samples = [
        duty for duty in (_combined_cpu_duty(row) for row in diagnostics)
        if duty is not None
    ]
    combined = max(combined_samples) if combined_samples else None
    owners = _peak_memory_owners(diagnostics)
    tick_measurements = _tick_measurements(samples, diagnostics)
    warm = samples[len(samples) // 2:]
    disk_io_duty = None
    if len(warm) >= 2:
        elapsed_span = float(warm[-1]["elapsedSeconds"]) - float(
            warm[0]["elapsedSeconds"])
        if elapsed_span > 0:
            first_ops = int(warm[0]["diskReadOps"]) + int(warm[0]["diskWriteOps"])
            last_ops = int(warm[-1]["diskReadOps"]) + int(warm[-1]["diskWriteOps"])
            disk_io_duty = max(0, last_ops - first_ops) / elapsed_span
    receipt = {
        "schemaVersion": 1,
        "checkout": str(checkout),
        "measurementHost": socket.gethostname(),
        "checkoutRef": getattr(args, "checkout_label", None),
        "role": role,
        "scale": args.scale,
        "fixtureKind": fixture_kind,
        "fixtureSourceFingerprint": source_fingerprint,
        "conversationStoreBytes": source_conversation_store_bytes,
        "retention": retention,
        "frontierPolicy": {
            "expirySeconds": _frontier_expiry_from_checkout(checkout),
            "trustEnabled": False,  # requires separate hook-effectiveness receipt
        },
        "seed": args.seed,
        "durationSeconds": args.duration_seconds,
        "sampleSeconds": args.sample_seconds,
        # §4.9: the two settings a strict `--compare` also matches.
        "syncInterval": args.sync_interval,
        "quietSeconds": getattr(args, "quiet_seconds", 180.0),
        "ceilings": {
            "processRssBytes": PROCESS_CEILING_BYTES,
            "rssSlopeBytesPerSecond": RSS_SLOPE_CEILING_BYTES_PER_SECOND,
            "combinedCpuDuty": COMBINED_CPU_DUTY_CEILING,
            "processCpuPercentP99": PROCESS_CPU_PERCENT_CEILING,
            "apiP95Ms": API_P95_CEILING_MS,
            "threadCount": THREAD_COUNT_CEILING,
            "diskIoOpsPerSecond": DISK_IO_OPS_PER_SECOND_CEILING,
        },
        "samples": samples,
        "graphs": {
            "rss": sparkline(row["rssBytes"] for row in samples),
            "ownerBytes": sparkline(row["ownerEstimatedBytes"] for row in samples),
            "cpu": sparkline(row["cpuPercent"] for row in samples),
            "disk": sparkline(row["diskBytes"] for row in samples),
        },
        "postWarmupRssSlopeBytesPerSecond": linear_slope(
            warm, "elapsedSeconds", "rssBytes"),
        "postWarmupRssSlopeConfidence": linear_slope_confidence_bound(
            warm, "elapsedSeconds", "rssBytes"),
        "owners": owners,
        "memoryAdmission": {
            "targetGenerations": memory_admission_targets,
            "measuredGenerations": memory_admission_observed,
        },
        "mainCpuDuty": main_duty,
        "conversationCpuDuty": conversation_duty,
        "combinedCpuDuty": combined,
        "diskIoOpsPerSecond": disk_io_duty,
        "publishPeriodsNs": [
            row.get("period_ns") for row in tick.get("records", ())
            if row.get("period_ns") is not None
        ],
        "conversationPeriodsNs": [
            row.get("period_ns") for row in tick.get("conversation_sync", ())
            if row.get("period_ns") is not None
        ],
        "apiLatencyMs": api_latency,
        **tick_measurements,
        "quietWindow": quiet_window,
        "idleCpuPercent": (quiet_window or {}).get("cpuPercent"),
        "mutationToRenderMs": mutation_to_render_ms,
        "externalEvidenceVerified": False,
        "apiP95Ms": percentile(api_latency, 0.95),
        "reconnectLatencyMs": reconnect_latency,
        "railLatencyMs": rail_latency,
        "liveTailLatencyMs": live_tail_latency,
        "readerLatencyMs": reader_latency,
        "manualRefreshLatencyMs": manual_refresh_latency,
        "manualRefreshRefusedLatencyMs": manual_refresh_refused,
        "queuedRefreshLatencyMs": [manual_queued_latency],
        "sqliteBefore": sqlite_before,
        "sqliteAfter": _sqlite_settings(data_dir),
        "stress": {
            "privacyVariants": True,
            "providerSourceAddRemove": added,
            "accountIdentityRotation": added,
            "diagnosisTransient503Count": diagnosis_503_count,
            "diagnosisRecovered": diagnosis_503_count > 0,
            "cacheRebuild": rebuild_executed,
            "cacheRebuildAfterShutdown": rebuild_executed,
            "cacheRebuildRecovery": rebuild_recovery,
            "bothProvidersConfigured": bool(env["CODEX_HOME"]),
            "largeReader": large_reader_exercised,
            "manualRefresh": (
                len(manual_refresh_latency) == MANUAL_REFRESH_SAMPLES
                and queued_status == 202),
            "dedicatedLiveTail": bool(live_tail_latency),
            "memoryAdmissionMeasured": memory_admission_measured,
        },
        "shutdown": {
            "clean": clean,
            "seconds": round(shutdown_seconds, 3),
            "rssReleased": proc.poll() is not None,
        },
    }
    # §4.7: this arm's own CPU statistics, recomputed by every consumer.
    receipt["armCpu"] = _arm_cpu_statistics(samples)
    # §4.6: the first stats rebuild on this clone (the prepass's for a
    # reused root), the elision proof's evidence.
    receipt["statsRebuild"] = stats_rebuild
    if quiet is not None:
        quiet["checks"] = _quiet_checks(quiet, role, population_reference)
        quiet["problems"] = [problem for name in sorted(quiet["checks"])
                             for problem in quiet["checks"][name]]
        receipt["regimeQuiet" if role == "producerDirect" else
                "pairedQuiet"] = quiet
    receipt["problems"] = evaluate_receipt(receipt)
    return receipt


def _quiet_arm_admit(args, role: str, binary: pathlib.Path, env: dict,
                     root: pathlib.Path, data_dir: pathlib.Path,
                     checkout: pathlib.Path, reference) -> dict:
    """#888 S1 §4.3 steps 2-4 before a quiet arm's dashboard starts: the
    paired roles' settlement vacuum, the admission (refused with ValueError,
    its raw facts kept) and the admission population capture."""
    sources = _checkout_quiet_sources(checkout)
    paired = role in PAIRED_ROLES
    settlement = None
    if paired:
        freelist = _conversation_freelist_bytes(data_dir)
        settlement = {"freelistBytesBefore": freelist, "vacuumed": False}
        if freelist:
            # Setup, applied symmetrically to both arms and recorded.
            done = _launch_run(
                [str(binary), "db", "vacuum", "--db", "conversations"],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True)
            settlement.update(vacuumed=True, exitCode=done.returncode)
            if done.returncode != 0:
                raise RuntimeError("the arm's settlement vacuum failed: "
                                   + (done.stderr or "")[-2000:])
        settlement["freelistBytesAfter"] = _conversation_freelist_bytes(data_dir)
    budget = (float(args.duration_seconds)
              + float(getattr(args, "quiet_seconds", 180.0))
              + QUIET_ARM_ALLOWANCE_SECONDS)
    facts = _quiet_admission_facts(
        data_dir, budget, debt_key_defined=sources["debtKeyDefined"])
    if paired:
        problems = _admission_verdict(facts, completed_pass=False)
    else:
        problems = _quiet_arm_admission_problems(data_dir, budget)
        if sources["debtKeyDefined"] and facts.get("debt") not in (None, ""):
            problems.append("the forced-retention debt is armed")
    if problems:
        raise ValueError(f"{role} quiet admission refused: "
                         + "; ".join(problems))
    try:
        admission_capture = _population_capture(data_dir, root)
    except PopulationCaptureError as exc:
        admission_capture = {"error": str(exc)}
    return {
        "protocol": QUIET_PROTOCOL, "role": role, "sources": sources,
        "settlement": settlement, "admission": facts,
        "populationAdmission": admission_capture,
        "populationReferenceDigest": None if reference is None
        else reference.get("digest"),
        "ring": {"applicable": sources["ringPublished"], "observations": []},
        "recovery": None,
    }


def _quiet_arm_shutdown(quiet: dict, root: pathlib.Path,
                        data_dir: pathlib.Path, stress_sources: list,
                        ring_observations: list) -> None:
    """The shutdown half of a quiet arm's evidence: the retention state, the
    population without the stress sources, and the ring observations."""
    quiet["shutdownState"] = _quiet_state(data_dir)
    quiet["stressSources"] = sorted(stress_sources)
    try:
        quiet["populationShutdown"] = _population_capture(
            data_dir, root, exclude=stress_sources)
    except PopulationCaptureError as exc:
        quiet["populationShutdown"] = {"error": str(exc)}
    quiet["ring"]["observations"] = list(ring_observations)


def _comparison(before: dict, after: dict) -> dict:
    def peak(receipt):
        return max((row["rssBytes"] for row in receipt.get("samples", ())), default=0)
    def metric(receipt, field, q):
        values = receipt.get(field) or []
        if field.endswith("PeriodsNs"):
            values = [float(value) / 1_000_000 for value in values]
        return percentile(values, q)
    result = {
        "beforePeakRssBytes": peak(before),
        "afterPeakRssBytes": peak(after),
        "peakRssDeltaBytes": peak(after) - peak(before),
        "beforeApiP95Ms": before.get("apiP95Ms"),
        "afterApiP95Ms": after.get("apiP95Ms"),
        "beforeCombinedCpuDuty": before.get("combinedCpuDuty"),
        "afterCombinedCpuDuty": after.get("combinedCpuDuty"),
        "beforeGraphs": before.get("graphs"),
        "afterGraphs": after.get("graphs"),
        # Reported, not graded: the graded refreshes are the accepted ones.
        "beforeManualRefreshRefused": len(
            before.get("manualRefreshRefusedLatencyMs") or ()),
        "afterManualRefreshRefused": len(
            after.get("manualRefreshRefusedLatencyMs") or ()),
    }
    for label, field in (
        ("Publish", "publishPeriodsNs"),
        ("Conversation", "conversationPeriodsNs"),
        ("Reconnect", "reconnectLatencyMs"),
        ("Rail", "railLatencyMs"),
        ("LiveTail", "liveTailLatencyMs"),
        ("Reader", "readerLatencyMs"),
        ("ManualRefresh", "manualRefreshLatencyMs"),
    ):
        for suffix, q in (("P50Ms", 0.50), ("P95Ms", 0.95)):
            result[f"before{label}{suffix}"] = metric(before, field, q)
            result[f"after{label}{suffix}"] = metric(after, field, q)
    return result


def _comparison_problems(comparison: dict) -> list[str]:
    """Fail closed on a no-slower regression outside measurement resolution."""
    return _comparison_problem_entries(comparison)


def _comparison_problem_classes(comparison: dict) -> "tuple[list[str], list[str]]":
    """The paired tolerances' problems as (fail, invalid) (#888 S1 §4.14): a
    slowdown beyond tolerance is a `fail`; an unmeasured side is `invalid`."""
    entries = _comparison_problem_entries(comparison, classified=True)
    return ([p for verdict, p in entries if verdict == "fail"],
            [p for verdict, p in entries if verdict == "invalid"])


def _comparison_problem_entries(comparison: dict, *, classified: bool = False):
    problems = []
    for label in (
        "Publish", "Conversation", "Reconnect", "Rail", "LiveTail",
        "Reader", "ManualRefresh",
    ):
        for suffix in ("P50Ms", "P95Ms"):
            before = comparison.get(f"before{label}{suffix}")
            after = comparison.get(f"after{label}{suffix}")
            if before is None or after is None:
                problems.append(("invalid",
                                 f"{label} {suffix} comparison is unmeasured"))
            else:
                before_value = float(before)
                after_value = float(after)
                # Scheduler periods are quantized around their configured
                # cadence; sub-5 ms HTTP differences are runner/socket noise.
                if label == "Publish" and suffix == "P95Ms":
                    # A 120-second receipt has only about two dozen scheduler
                    # periods. Five identical baseline runs spanned 8.30-9.66s
                    # at P95 while their medians stayed within 0.12s. Preserve
                    # the strict 5% median cadence gate, but give this sparse
                    # tail its measured same-machine repeatability.
                    tolerance = max(
                        PUBLISH_P95_TOLERANCE_FLOOR_MS,
                        before_value * PUBLISH_P95_TOLERANCE_PCT,
                    )
                elif label == "Conversation" and suffix == "P95Ms":
                    tolerance = max(
                        CONVERSATION_P95_TOLERANCE_FLOOR_MS,
                        before_value * CONVERSATION_P95_TOLERANCE_PCT,
                    )
                elif label in ("Publish", "Conversation"):
                    tolerance = before_value * 0.05
                else:
                    tolerance = max(
                        HTTP_TOLERANCE_FLOOR_MS, before_value * 0.05)
                if after_value <= before_value + tolerance:
                    continue
                problems.append(("fail",
                    f"{label} {suffix} slowed from {before_value:.3f}ms "
                    f"to {after_value:.3f}ms beyond {tolerance:.3f}ms tolerance"))
    return problems if classified else [problem for _v, problem in problems]


def _strict_json(raw: bytes) -> dict:
    def object_without_duplicates(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key {key}")
            result[key] = value
        return result

    value = json.loads(
        raw, object_pairs_hook=object_without_duplicates,
        parse_constant=lambda value: (_ for _ in ()).throw(
            ValueError(f"nonfinite JSON constant {value}")),
    )
    if not isinstance(value, dict):
        raise ValueError("evidence JSON must be an object")
    return value


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _evidence_execution(command: list[str], *, cwd: pathlib.Path,
                        env: dict[str, str] | None = None) -> dict:
    started_at = _utc_now()
    started = time.perf_counter()
    completed = _launch_run(
        command, cwd=cwd, env=env, capture_output=True, text=True,
        errors="replace",
    )
    duration_ms = (time.perf_counter() - started) * 1000
    finished_at = _utc_now()
    stdout = completed.stdout[-200_000:]
    stderr = completed.stderr[-200_000:]
    return {
        "startedAt": started_at,
        "finishedAt": finished_at,
        "command": {"argv": command, "exitCode": completed.returncode},
        "execution": {
            "durationMs": duration_ms,
            "stdout": stdout,
            "stderr": stderr,
        },
    }


_ACTIVE_MEASUREMENT_FIELDS = (
    "sampleCount", "processCpuPercent", "processCpuPercentP99",
    "combinedCpuDuty", "rssBytes",
    "retainedOwnerBytes", "fullBuildP50Ms", "fullBuildP95Ms", "apiP95Ms",
    "publishP95Ms", "conversationPublishP95Ms", "publishMaxMs",
    "conversationPublishMaxMs", "mutationToRenderMs",
)


def _validate_regime_execution_matrix(probes: dict[str, dict]) -> None:
    """Reject unit-test claims and evidence reused under several regime names."""
    if not isinstance(probes, dict) or set(probes) != set(REQUIRED_REGIMES):
        raise ValueError("regime execution matrix is incomplete")
    run_ids = set()
    active_signatures = set()
    for name in REQUIRED_REGIMES:
        probe = probes[name]
        command = ((probe.get("provenance") or {}).get("command") or {})
        argv = command.get("argv") or []
        if any(pathlib.Path(str(arg)).name in {"pytest", "py.test"}
               for arg in argv):
            raise ValueError(
                f"{name} pytest result is not a production measurement")
        execution = probe.get("execution") or {}
        if "passedCases" in execution:
            raise ValueError(
                f"{name} pytest pass count is not a production measurement")
        metrics = probe.get("measurements") or {}
        run_id = metrics.get("measurementRunId")
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError(f"{name} measurementRunId is missing")
        if run_id in run_ids:
            raise ValueError(f"regime measurementRunId {run_id} was reused")
        run_ids.add(run_id)
        _evidence_number(
            metrics, "runtimeObservationCount", 1, integer=True)
        if name in ("claudeActive", "codexActive", "bothActive"):
            # The signature compares the active regimes' values (a field the
            # run left null is compared like any value); it applies no
            # ceiling. Since #862 §9.1 bothActive gates its nine moved fields
            # in `_validate_external_metrics`, and `sustained` is its own
            # full-size regime with its own validator, outside this check.
            signature = tuple(metrics.get(field)
                              for field in _ACTIVE_MEASUREMENT_FIELDS)
            if signature in active_signatures:
                raise ValueError("active regimes reuse common metrics")
            active_signatures.add(signature)


def _cache_count(data_dir: pathlib.Path, table: str) -> int:
    with contextlib.closing(sqlite3.connect(data_dir / "cache.db")) as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _append_provider_event(
    root: pathlib.Path, provider: str, marker: str,
) -> pathlib.Path:
    target, row = _provider_event_row(root, provider, marker)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, separators=(",", ":")) + "\n")
    return target


def _sync_provider(binary: pathlib.Path, env: dict[str, str], provider: str) -> float:
    started = time.perf_counter()
    completed = _launch_run(
        [str(binary), "cache-sync", "--source", provider], env=env,
        capture_output=True, text=True,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"{provider} cache sync failed: {completed.stderr[-2000:]}")
    return (time.perf_counter() - started) * 1000


def _load_candidate_namespace(checkout: pathlib.Path, env: dict[str, str]) -> dict:
    import runpy
    os.environ.clear()
    os.environ.update(env)
    sys.path.insert(0, str(checkout / "bin"))
    namespace = runpy.run_path(str(checkout / "bin" / "cctally"))
    # The calling thread is the candidate's process owner (#787 / #861), or
    # its owner entries raise QueryAuthorityViolation (#888 S1 pricingSkew);
    # a candidate older than the store-authority services has no such entry.
    own = getattr(sys.modules.get("_cctally_core"), "establish_script_owner",
                  None)
    if own is not None:
        own()
    return namespace


@contextlib.contextmanager
def _live_regime_dashboard(
    root: pathlib.Path, binary: pathlib.Path, env: dict[str, str],
    sync_interval: float, *, diagnostic_path: pathlib.Path | None = None,
    diagnostic_phase: str | None = None,
    admit_initial_sync: bool = True,
    reap_family: bool = False,
    final_write_bytes=None,
    log_path: pathlib.Path | None = None,
    on_spawn=None,
):
    """Keep one real isolated dashboard alive for a named regime measurement.

    ``reap_family`` (#901 Q18, the write-budget leg): the dashboard starts in
    its own session; teardown signals it, reads ``final_write_bytes(pid)``
    while it is an unreaped zombie (its terminal write volume), reaps it and
    kills whatever is left of its process group, and leaves the evidence on
    the yielded namespace's ``teardown``."""
    # Preparation v2 passes the arm's evidence root's log (never the data
    # root inside the image) and records the dashboard with the job.
    log_path = root / "regime-dashboard.log" if log_path is None else log_path
    log = log_path.open("w+", encoding="utf-8")
    proc = _launch(
        [sys.executable, str(binary), "dashboard", "--port", "0",
         "--host", "127.0.0.1", "--no-browser", "--sync-interval",
         str(sync_interval), "--tz", "Etc/UTC"],
        stdout=subprocess.PIPE, stderr=log, text=True, bufsize=1, env=env,
        start_new_session=reap_family,
    )
    if on_spawn is not None:
        on_spawn(proc.pid)
    live = types.SimpleNamespace(proc=proc, port=None, teardown=None)
    selector = selectors.DefaultSelector()
    assert proc.stdout is not None
    selector.register(proc.stdout, selectors.EVENT_READ)
    port = None
    startup = []
    deadline = time.monotonic() + 180
    diagnostics = ({"phase": diagnostic_phase, "pid": proc.pid}
                   if diagnostic_path is not None else None)
    try:
        while port is None and time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            for key, _mask in selector.select(timeout=0.2):
                line = key.fileobj.readline()
                if not line:
                    continue
                startup.append(line.rstrip())
                match = re.search(r"localhost:(\d+)", line)
                if match:
                    port = int(match.group(1))
                    break
        if port is None:
            log.seek(0)
            raise RuntimeError(
                "regime dashboard did not bind: "
                f"stdout={startup!r} stderr={log.read()!r}")
        if admit_initial_sync:
            if diagnostics is None:
                _wait_for_initial_sync(port)
            else:
                _wait_for_initial_sync(
                    port, diagnostics=diagnostics, proc=proc,
                    data_dir=root / "data")
        live.port = port
        yield live
    finally:
        try:
            selector.close()
            if reap_family:
                live.teardown = _terminate_family(
                    proc, grace=FAMILY_TERM_GRACE_SECONDS,
                    final_reader=final_write_bytes)
            else:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()
            log.close()
        finally:
            if diagnostic_path is not None and diagnostics is not None:
                _write_initial_sync_diagnostics(diagnostic_path, diagnostics)


def _record_regime_activity(
    namespace: dict, root: pathlib.Path, provider: str, source: pathlib.Path,
) -> bool:
    """Write the activity ticket the real hook writes (#862 I8d H3).

    `_record_dashboard_activity` (bin/_cctally_record.py) stamps a Codex
    ticket with the configuration generation of the configured Codex homes;
    an unstamped ticket makes the frontier escalate every Codex plan to a
    full ingest (`configuration_generation_changed`), which no real hook
    causes. The stamp is computed by the same functions, from the same
    environment the dashboard runs under. A configuration that cannot be
    read leaves the real hook's ticket unstamped; here it fails the append,
    because the harness installed those hooks and an unstamped ticket would
    measure a different workload."""
    frontier = namespace["_load_sibling"]("_lib_ingest_frontier")
    generation = None
    if provider == "codex":
        record = namespace["_load_sibling"]("_cctally_record")
        generation = record.codex_configuration_generation(
            record._codex_lifecycle_roots())
        if generation is None:
            return False
    return bool(frontier.record_activity(
        root / "data", provider, source, configuration_generation=generation))


_PROVIDER_ENTRY_TABLES = {
    "claude": "session_entries", "codex": "codex_session_entries",
}


def _live_debug(port: int) -> tuple[dict, float]:
    status, raw, latency = _request(port, "/api/debug/backend")
    if status != 200:
        raise RuntimeError("regime dashboard debug endpoint unavailable")
    return _strict_json(raw), float(latency)


def _debug_entry_counts(debug: dict, providers: tuple[str, ...]) -> dict:
    dataset = debug.get("dataset") or {}
    counts = {}
    for provider in providers:
        value = dataset.get(_PROVIDER_ENTRY_TABLES[provider])
        if type(value) is not int or value < 0:
            raise RuntimeError(f"{provider} dashboard population is unmeasured")
        counts[provider] = value
    return counts


def _final_full_seq(debug: dict) -> int | None:
    tick = debug.get("tick") or {}
    records = tick.get("records") or []
    if not records:
        return None
    latest = records[-1]
    if latest.get("dispatch") != "full" or latest.get("publication") != "final":
        return None
    seq = latest.get("seq")
    if type(seq) is not int or seq != tick.get("tick_seq"):
        return None
    return seq


def _published_provider_ids(debug: dict, providers: tuple[str, ...]) -> dict[str, int]:
    """Read the cache-entry IDs held by the published provider snapshots.

    Unlike ``dataset`` and ``cache_state.signature``, ``sources`` comes from
    the held source bundle. Its version starts with the provider's max cache
    entry ID; matching that ID to the on-demand signature proves the final
    publication incorporated the observed cache population.
    """
    sources = debug.get("sources") or {}
    signature = (debug.get("cache_state") or {}).get("signature") or {}
    result = {}
    for provider in providers:
        version = (sources.get(provider) or {}).get("data_version")
        field = "max_entry_id" if provider == "claude" else "max_codex_id"
        current_id = signature.get(field)
        if (not isinstance(version, str) or
                not version.startswith(f"{provider}:") or
                type(current_id) is not int or current_id < 0):
            raise RuntimeError(f"{provider} published cache identity is unmeasured")
        try:
            result[provider] = int(version.split(":", 2)[1])
        except (IndexError, ValueError) as exc:
            raise RuntimeError(
                f"{provider} published cache identity is malformed") from exc
    return result


def _publication_holds_mutations(
    debug: dict, providers: tuple[str, ...], counts: dict[str, int],
    before: dict[str, int], initial_tick: int, initial_ids: dict[str, int],
) -> bool:
    """Prove the held snapshot contains the mutations after a full publication.

    The held published snapshot must contain every mutated provider's rows,
    and a final full publication newer than admission must exist.

    The debug dataset is an on-demand cache read. Its count alone cannot prove
    the held dashboard snapshot contains the mutation. The published provider
    version and current cache signature must agree, even if the first poll
    occurs after the dashboard already published the new state. A count that
    rose from a later ingest still in progress leaves the published version
    behind the signature, so that publication is refused.
    """
    if not all(counts[provider] > before[provider] for provider in providers):
        return False
    final_seq = _final_full_seq(debug)
    published = _published_provider_ids(debug, providers)
    signature = (debug.get("cache_state") or {}).get("signature") or {}
    return (final_seq is not None and final_seq > initial_tick and
            all(published[provider] > initial_ids[provider] and
                published[provider] == signature[
                    "max_entry_id" if provider == "claude"
                    else "max_codex_id"] for provider in providers))


def _visibility_facts(debug: dict, providers: tuple[str, ...],
                      counts: dict[str, int], elapsed_ms: float) -> dict:
    """The facts `_publication_holds_mutations` reads, kept per poll so the
    validator can recompute the visibility verdict (#862 review F4)."""
    signature = (debug.get("cache_state") or {}).get("signature") or {}
    try:
        published = _published_provider_ids(debug, providers)
    except RuntimeError:
        published = None
    return {"elapsedMs": elapsed_ms, "counts": dict(counts),
            "finalFullSeq": _final_full_seq(debug),
            "publishedIds": published,
            "signatureIds": {provider: signature.get(
                "max_entry_id" if provider == "claude" else "max_codex_id")
                for provider in providers}}


def _poll_holds_mutations(poll: dict, visibility: dict, initial_tick: int) -> bool:
    """`_publication_holds_mutations` over one retained poll's facts."""
    providers = visibility["providers"]
    before = visibility["before"]
    initial_ids = visibility["initialIds"]
    counts = poll.get("counts") or {}
    published = poll.get("publishedIds") or {}
    signature = poll.get("signatureIds") or {}
    final_seq = poll.get("finalFullSeq")
    return (all(type(counts.get(p)) is int and counts[p] > before[p]
                for p in providers)
            and type(final_seq) is int and final_seq > initial_tick
            and all(type(published.get(p)) is int
                    and published[p] > initial_ids[p]
                    and published[p] == signature.get(p) for p in providers))


def _recompute_visibility(diagnostics: dict) -> dict:
    """mutationToRenderMs and the observed events from the retained polls:
    the first poll whose facts hold every mutation."""
    visibility = diagnostics["visibility"]
    for poll in diagnostics["polls"]:
        if _poll_holds_mutations(poll, visibility, diagnostics["initialTickSeq"]):
            return {"mutationToRenderMs": float(poll["elapsedMs"]),
                    **{f"observed{p.title()}Events":
                       poll["counts"][p] - visibility["before"][p]
                       for p in visibility["providers"]}}
    return {"mutationToRenderMs": None}


def _owner_estimates(debug: dict) -> dict:
    """One sampled diagnostic's retained-owner estimates, by owner."""
    owners = (debug.get("memory") or {}).get("owners") or {}
    return {name: int((owner or {}).get("estimatedBytes", 0) or 0)
            for name, owner in owners.items()}


def _maintenance_ring_rows(diagnostics) -> list:
    """Every maintenance-ring row the sampled diagnostics showed, once per
    (seq, phase), in sequence order: the arm's retained ring evidence."""
    rows = {}
    for diagnostic in diagnostics or ():
        for row in ((diagnostic or {}).get("tick") or {}).get("maintenance") or ():
            if isinstance(row, dict):
                rows.setdefault((row.get("seq"), row.get("phase")), row)
    return [rows[key] for key in sorted(rows, key=lambda k: (
        k[0] if type(k[0]) is int else -1, str(k[1])))]


def _await_published_mutations(
    port: int, providers: tuple[str, ...], before: dict[str, int],
    initial_tick: int, initial_ids: dict[str, int], started: float, name: str,
) -> tuple[dict[str, int], float, int]:
    """Require a final full publication containing the increased cache IDs."""
    deadline = time.monotonic() + FRESHNESS_CEILING_MS / 1000 + 2
    observations = 0
    while time.monotonic() < deadline:
        debug, _latency = _live_debug(port)
        observations += 1
        counts = _debug_entry_counts(debug, providers)
        if _publication_holds_mutations(
                debug, providers, counts, before, initial_tick, initial_ids):
            deltas = {provider: counts[provider] - before[provider]
                      for provider in providers}
            return deltas, (time.perf_counter() - started) * 1000, observations
        time.sleep(0.05)
    raise RuntimeError(
        f"{name} mutation was not visible in a published dashboard tick")


def _await_warm_publication(port: int, name: str, *,
                            deadline: "float | None" = None) -> None:
    """Admit an active probe only once a warm tick has published.

    The live dashboard's first tick is a cold build, and the product then
    cools down for as long as that build took (#313). On the full-size source
    the cold build took 21.6 s, so a mutation made just after the first
    publication waited 21.6 s for any tick at all (#857 Task B, 2026-09-26):
    that measures the startup build, not the cadence the probe is for. The
    measured interval still starts at the mutation; this wait is setup.
    `deadline` (a monotonic instant) replaces the active-regime timeout when
    the caller owns one admission deadline (the write-budget leg).
    """
    if deadline is None:
        deadline = time.monotonic() + ACTIVE_WARM_ADMISSION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        debug, _latency = _live_debug(port)
        records = (debug.get("tick") or {}).get("records") or []
        latest = records[-1] if records else {}
        if latest.get("publication") == "final" and latest.get("cold") is False:
            return
        time.sleep(0.25)
    raise RuntimeError(f"{name} live dashboard did not publish a warm tick")


def _measure_active_regime(name: str, _receipt: dict, root: pathlib.Path,
                           binary: pathlib.Path, env: dict[str, str],
                           namespace: dict, sync_interval: float) -> dict:
    providers = {
        "claudeActive": ("claude",), "codexActive": ("codex",),
        "bothActive": ("claude", "codex"),
    }[name]
    # Full-size bothActive keeps its #857 sampling: it neither abandons at
    # the freshness ceiling nor restimulates for cadence samples, so a batch
    # appended near the deadline is never misread as a missed event. Since
    # #862 Task C its nine moved fields are gated at their original ceilings
    # (BOTH_ACTIVE_GATED_FIELDS); a field this sampling leaves unmeasured is
    # recorded as null, and the validator fails a null.
    narrowed = name == "bothActive"
    with _live_regime_dashboard(root, binary, env, sync_interval) as live:
        _await_warm_publication(live.port, name)
        # #862 Task B (I8l option 1): the lag the arm starts with, recorded;
        # beyond one in-flight batch the arm is refused before it appends.
        attribution_lag = _admit_claude_attribution_lag(
            binary.parent.parent, env, name)
        if "codex" in providers:
            _admit_codex_prune_debt(root / "data", binary.parent.parent, name)
        initial, _latency = _live_debug(live.port)
        initial_tick = int((initial.get("tick") or {}).get("tick_seq", 0))
        initial_conversation = max((int(row.get("started_ns") or 0)
            for row in (initial.get("tick") or {}).get("conversation_sync") or []),
            default=0)
        before = _debug_entry_counts(initial, providers)
        initial_ids = _published_provider_ids(initial, providers)
        arm_started_ns = time.monotonic_ns()
        started = time.perf_counter()
        appended = dict.fromkeys(providers, 0)
        for provider in providers:
            source = _append_provider_event(
                root, provider, f"{name}-{secrets.token_hex(8)}")
            if not _record_regime_activity(namespace, root, provider, source):
                raise RuntimeError(
                    f"{name} could not publish {provider} activity evidence")
            appended[provider] += 1
        deadline = time.monotonic() + max(30.0, sync_interval * 8 + 5)
        observations = 0
        latency = None
        after = {}
        samples = []
        diagnostics = []
        api_latencies = []
        # #857 review-F4: every poll is retained with its sequence number,
        # so the validator recomputes API p95 from the whole population and
        # checks its completeness separately from its percentile.
        polls = []
        tracker = _ProcessTreeTracker(live.proc.pid)
        high_water = {"start": _allocation_high_water(live.proc.pid)}
        main_records: dict[int, dict] = {}
        conversation_records: dict[int, dict] = {}
        last_stimulated_seq = initial_tick
        next_process_sample = 0.0
        while time.monotonic() < deadline:
            debug, api_latency = _live_debug(live.port)
            elapsed_ms = (time.perf_counter() - started) * 1000
            candidate = _debug_entry_counts(debug, providers)
            # #862 §9.1 (review F4): each poll keeps the facts the visibility
            # verdict is computed from, so the validator recomputes
            # mutationToRenderMs and the observed events from the series.
            polls.append({"seq": observations, "latencyMs": api_latency,
                          **_visibility_facts(debug, providers, candidate,
                                              elapsed_ms)})
            observations += 1
            api_latencies.append(api_latency)
            now = time.monotonic()
            if now >= next_process_sample:
                diagnostics.append(debug)
                samples.append({**_process_sample(live.proc.pid, tracker),
                                "apiLatencyMs": api_latency,
                                "pollSeq": observations - 1,
                                "ownerEstimatedBytes": _owner_estimates(debug)})
                next_process_sample = now + min(1.0, max(0.25, sync_interval / 5))
            tick = debug.get("tick") or {}
            for row in tick.get("records") or []:
                seq = row.get("seq")
                if type(seq) is int and seq > initial_tick:
                    main_records[seq] = row
            for row in tick.get("conversation_sync") or []:
                started_ns = row.get("started_ns")
                if type(started_ns) is int and started_ns > initial_conversation:
                    conversation_records[started_ns] = row
            # Credit the first final full publication that holds the
            # mutation. The count rises during a tick's ingest, before that
            # tick publishes, so one poll can first see both.
            # Waiting for a later publication then over-reported visibility
            # by one cadence period (#857 Task B).
            if latency is None and _publication_holds_mutations(
                    debug, providers, candidate, before, initial_tick,
                    initial_ids):
                latency = elapsed_ms
                after = candidate
            if (not narrowed and latency is None
                    and (time.perf_counter() - started) * 1000 > (
                        FRESHNESS_CEILING_MS + 2000)):
                break
            final_seq = _final_full_seq(debug)
            if (not narrowed and final_seq is not None
                    and final_seq > last_stimulated_seq):
                last_stimulated_seq = final_seq
                if sum(row.get("dispatch") == "full"
                       and row.get("publication") == "final"
                       for row in main_records.values()) < 4:
                    for provider in providers:
                        source = _append_provider_event(
                            root, provider, f"{name}-{secrets.token_hex(8)}")
                        if not _record_regime_activity(
                            namespace, root, provider, source
                        ):
                            raise RuntimeError(
                                f"{name} could not publish {provider} activity evidence")
            usable_main = [row for row in main_records.values()
                           if _finite_positive_series([row.get("period_ns")])]
            usable_conversation = [row for row in conversation_records.values()
                                   if _finite_positive_series([row.get("period_ns")])]
            full_count = sum(row.get("dispatch") == "full"
                             and row.get("publication") == "final"
                             and _finite_positive_series([row.get("duration_ns")])
                             for row in main_records.values())
            if (latency is not None and len(samples) >= 4
                    and full_count >= 2 and len(usable_main) >= 4
                    and len(usable_conversation) >= 4):
                break
            time.sleep(0.05)
        if latency is None:
            raise RuntimeError(
                f"{name} mutation was not visible in a published dashboard tick")
        full = [row for row in main_records.values()
                if row.get("dispatch") == "full"
                and row.get("publication") == "final"
                and _finite_positive_series([row.get("duration_ns")])]
        publish = [float(row["period_ns"]) / 1_000_000
                   for row in main_records.values()
                   if _finite_positive_series([row.get("period_ns")])]
        conversation = [float(row["period_ns"]) / 1_000_000
                        for row in conversation_records.values()
                        if _finite_positive_series([row.get("period_ns")])]
        if narrowed:
            # sampleCount is required here; a build or cadence series the
            # sampling leaves short is a null the validator then fails.
            if len(samples) < 4:
                raise RuntimeError(f"{name} live dashboard process samples are incomplete")
        elif (len(samples) < 4 or len(full) < 2 or len(publish) < 4
                or len(conversation) < 4):
            raise RuntimeError(f"{name} live dashboard resource/build/cadence samples are incomplete")
        owners = _peak_memory_owners(diagnostics)
        if not owners:
            raise RuntimeError(f"{name} live dashboard retained owners are unmeasured")
        main_duty = _cpu_duty(main_records.values())
        conversation_duty = _cpu_duty(conversation_records.values())
        combined_duty = (None if main_duty is None or conversation_duty is None
                         else main_duty + conversation_duty)
        if combined_duty is None and not narrowed:
            raise RuntimeError(f"{name} live dashboard CPU duty is unmeasured")
        builds = [float(row["duration_ns"]) / 1_000_000 for row in full]
        # The single-provider regimes raised above unless every series is
        # measured; a bothActive field its sampling left unmeasured is null
        # here, and its validator fails that null (BOTH_ACTIVE_GATED_FIELDS).
        metrics = {
            "sampleCount": len(samples),
            "processCpuPercent": max(row["cpuPercent"] for row in samples),
            "processCpuPercentP99": nearest_rank_p99(
                row["cpuPercent"] for row in samples),
            "combinedCpuDuty": combined_duty,
            "rssBytes": max(row["rssBytes"] for row in samples),
            "treeRssBytes": max(row["treeRssBytes"] for row in samples),
            "retainedOwnerBytes": sum(int(owner.get("estimatedBytes", 0))
                                      for owner in owners.values()),
            # One build is measurable: without restimulation a full-size run
            # usually has exactly one activity build, and later ticks reuse.
            "fullBuildP50Ms": percentile(builds, 0.50),
            "fullBuildP95Ms": percentile(builds, 0.95),
            "apiP95Ms": percentile(api_latencies, 0.95),
            "publishP95Ms": percentile(publish, 0.95),
            "conversationPublishP95Ms": percentile(conversation, 0.95),
            "publishMaxMs": max(publish, default=None),
            "conversationPublishMaxMs": max(conversation, default=None),
            "mutationToRenderMs": latency,
            "liveDiagnostics": {"samples": samples,
                                "processCpu": _process_cpu_summary(samples),
                                "polls": polls,
                                "pollCount": observations,
                                "initialTickSeq": initial_tick,
                                "visibility": {
                                    "providers": list(providers),
                                    "before": before,
                                    "initialIds": initial_ids},
                                "mainRecords": list(main_records.values()),
                                "conversationRecords": list(conversation_records.values()),
                                "maintenanceRing": _maintenance_ring_rows(diagnostics),
                                # Codex Q1: recorded, never avoided.
                                "certificateExpiry": _certificate_expiry_record(
                                    (initial.get("tick") or {}).get(
                                        "conversation_sync"),
                                    list(conversation_records.values()),
                                    arm_started_ns,
                                    _frontier_expiry_from_checkout(
                                        binary.parent.parent)),
                                "claudeAttributionLagAtStart": attribution_lag,
                                "owners": owners,
                                "rssLabel": TREE_RSS_LABEL,
                                "childLifecycle": tracker.log(),
                                "allocationHighWater": {
                                    **high_water,
                                    "end": _allocation_high_water(live.proc.pid)}},
        }
        metrics["retentionRingProblems"] = _arm_retention_ring_problems(
            metrics["liveDiagnostics"]["maintenanceRing"])
    for provider in providers:
        metrics[f"observed{provider.title()}Events"] = after[provider] - before[provider]
    if narrowed:
        for provider in providers:
            metrics[f"appended{provider.title()}Events"] = appended[provider]
        metrics["gatedFields"] = list(BOTH_ACTIVE_GATED_FIELDS)
    metrics["runtimeObservationCount"] = (
        len(samples) + observations +
        sum(after[provider] - before[provider] for provider in providers)
    )
    return metrics


# ── #862 §9.1 R22: the sustained regime ───────────────────────────────────
#
# Beside the unchanged `bothActive`: one Claude and one Codex append every
# 5 s for at least ten minutes, each paired with uniquely renderable
# conversation content in the same append. A real browser reports what it
# displays; a read-only connection to the run's conversation store brackets
# every durable conversation commit by polling every 250 ms. Every stimulus
# is accounted for: applied, coalesced into a named later publication, or
# missing (a failure).

SUSTAINED_MIN_SECONDS = 600.0
SUSTAINED_MAX_SECONDS = 30 * 60.0
SUSTAINED_INTERVAL_SECONDS = 5.0
SUSTAINED_MIN_EVENTS = 100
SUSTAINED_MIN_CHANGED_INTERVALS = 100
SUSTAINED_EVENT_LATENCY_CEILING_MS = 10_000.0
SUSTAINED_COMMIT_GAP_CEILING_MS = 15_000.0
SUSTAINED_COMMIT_P95_CEILING_MS = 10_000.0
SUSTAINED_POLL_SECONDS = 0.25
#: A delayed append (a slow write or a stalled loop) is evidence, not a
#: cadence: each spacing must stay within this of the 5 s interval.
SUSTAINED_APPEND_SLACK_SECONDS = 1.0
#: Time after the window for the last stimuli to apply and commit.
SUSTAINED_DRAIN_SECONDS = 30.0
SUSTAINED_TOKEN_PATTERN = r"r22x[0-9a-f]{20}"
#: Each event's cost must move the displayed two-decimal value by itself.
SUSTAINED_MIN_UNIT_USD = 0.02
_SUSTAINED_CLAUDE_MODEL = "claude-sonnet-4-5-20250929"
_SUSTAINED_CLAUDE_USAGE = {"input_tokens": 10_000, "output_tokens": 2_000}
_SUSTAINED_CODEX_MODEL = "gpt-5"
_SUSTAINED_CODEX_USAGE = {"input_tokens": 16_000, "output_tokens": 2_000}
_COST_RE = re.compile(r"^\$([0-9][0-9,]*\.[0-9]{2})$")


def _sustained_unit_costs(pricing: dict, codex_pricing: dict) -> dict:
    """Per-event USD from the candidate's own pricing tables (the data, not
    a builder): no cache tokens, so the arithmetic is one line each."""
    claude = pricing[_SUSTAINED_CLAUDE_MODEL]
    codex = codex_pricing[_SUSTAINED_CODEX_MODEL]
    units = {
        "claude": (_SUSTAINED_CLAUDE_USAGE["input_tokens"] * claude["input_cost_per_token"]
                   + _SUSTAINED_CLAUDE_USAGE["output_tokens"] * claude["output_cost_per_token"]),
        "codex": (_SUSTAINED_CODEX_USAGE["input_tokens"] * codex["input_cost_per_token"]
                  + _SUSTAINED_CODEX_USAGE["output_tokens"] * codex["output_cost_per_token"]),
    }
    for provider, unit in units.items():
        if not unit >= SUSTAINED_MIN_UNIT_USD:
            raise ValueError(f"{provider} event cost {unit} cannot move a displayed cent")
    return units


def _parse_cost_text(value) -> "float | None":
    match = _COST_RE.match(str(value or "").strip())
    return None if match is None else float(match.group(1).replace(",", ""))


#: #862 I8g H6: the sources the harness itself wrote into a prepared root
#: (the sustained regime's targets), recorded before they are created, so a
#: later `--reuse-prepared-root` regime can set aside exactly those files.
HARNESS_SOURCES_LEDGER = ".cctally-soak-harness-sources.json"
_HARNESS_SOURCE_NAMES = (
    ("claude", re.compile(r"r22-[0-9a-f]{12}\.jsonl")),
    # #862 Task B (I8l option 1): cold preparation's one Claude append that
    # lets the owner settle the attribution replay cursor.
    ("claude", re.compile(r"prep-attribution-[0-9a-f]{12}\.jsonl")),
    ("codex", re.compile(
        r"rollout-r22-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
        r"[0-9a-f]{12}\.jsonl")),
)


def _read_harness_sources(root: pathlib.Path) -> list[str]:
    path = root / HARNESS_SOURCES_LEDGER
    if not path.exists():
        return []
    if path.is_symlink() or not path.is_file():
        raise ValueError("the harness source ledger is not a regular file")
    ledger = _strict_json(path.read_bytes())
    paths = ledger.get("paths") if isinstance(ledger, dict) else None
    if (ledger.get("schemaVersion") != 1 or not isinstance(paths, list)
            or not all(isinstance(item, str) for item in paths)):
        raise ValueError("the harness source ledger is malformed")
    return paths


def _record_harness_sources(root: pathlib.Path, paths) -> None:
    recorded = _read_harness_sources(root)
    recorded.extend(str(path) for path in paths if str(path) not in recorded)
    ledger = root / HARNESS_SOURCES_LEDGER
    temporary = ledger.with_name(ledger.name + ".tmp")
    with temporary.open("wb") as handle:
        handle.write((json.dumps({"schemaVersion": 1, "paths": recorded},
                                 indent=2, sort_keys=True) + "\n").encode())
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, ledger)


def _harness_written_sources(root: pathlib.Path) -> set[str]:
    """The recorded harness sources admission sets aside: each must still be
    a regular file under its provider's source tree in ``root`` with the
    harness's own name. Anything else stays in the prepared population and
    meets every check there."""
    resolved = root.resolve()
    trees = {"claude": [resolved / "claude" / "projects"],
             "codex": [tree.resolve() for tree in root.glob("codex-*/sessions")]}
    exempt = set()
    for item in _read_harness_sources(root):
        path = pathlib.Path(item)
        if path.is_symlink() or not path.is_file():
            continue
        for provider, grammar in _HARNESS_SOURCE_NAMES:
            if grammar.fullmatch(path.name) and any(
                    path.parent.resolve().is_relative_to(tree)
                    for tree in trees[provider]):
                exempt.add(item)
    return exempt


class _SustainedTargets:
    """A new Claude session file and a new Codex rollout, written only by
    the harness, so the browser's rows and the poller's rows are its own."""

    def __init__(self, root: pathlib.Path, run_id: str):
        self.run_id = run_id
        projects = sorted(path for path in (root / "claude" / "projects").iterdir()
                          if path.is_dir())
        if not projects:
            raise RuntimeError("the fixture has no Claude project directory")
        self.claude_session = f"r22-{run_id}"
        self.claude_path = projects[0] / f"{self.claude_session}.jsonl"
        rollouts = sorted(root.glob("codex-*/sessions/**/*.jsonl"))
        if not rollouts:
            raise RuntimeError("the fixture has no Codex rollout")
        # #862 I8d H1: a production corpus starts with legacy rollouts
        # (a bare `{id, timestamp, instructions, git}` header, 2025-08), so
        # the template is the first rollout in path order whose first record
        # is a current `session_meta`: deterministic, and the format the
        # live Codex writes today.
        template = first = None
        for candidate in rollouts:
            with candidate.open("rb") as handle:
                line = handle.readline()
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("type") == "session_meta":
                template, first = candidate, record
                break
        if template is None:
            raise RuntimeError("the fixture has no Codex rollout that starts "
                               "with session_meta")
        payload = dict(first.get("payload") or {})
        self.codex_session = "-".join(secrets.token_hex(n) for n in (4, 2, 2, 2, 6))
        for key in ("id", "session_id"):
            if key in payload:
                payload[key] = self.codex_session
        payload.setdefault("id", self.codex_session)
        now = _utc_now()
        self.codex_path = template.with_name(f"rollout-r22-{self.codex_session}.jsonl")
        meta = {**first, "timestamp": now, "payload": payload}
        context = {"timestamp": now, "type": "turn_context",
                   "payload": {"model": _SUSTAINED_CODEX_MODEL}}
        for path in (self.claude_path, self.codex_path):
            if path.exists():
                raise RuntimeError(f"sustained target already exists: {path}")
        _record_harness_sources(root, (self.claude_path, self.codex_path))
        self.claude_path.write_text("")
        self.codex_path.write_text(
            json.dumps(meta, separators=(",", ":")) + "\n"
            + json.dumps(context, separators=(",", ":")) + "\n")
        self.codex_total = 0

    def append(self, provider: str, token: str) -> pathlib.Path:
        """One append: the conversation content and the accounting record in
        a single write."""
        now = _utc_now()
        if provider == "claude":
            rows = [
                {"type": "user", "uuid": f"{token}-u", "parentUuid": None,
                 "sessionId": self.claude_session, "timestamp": now,
                 "cwd": "/bench/dashboard-soak/r22", "gitBranch": "main",
                 "message": {"role": "user", "content": token}},
                {"type": "assistant", "uuid": f"{token}-a",
                 "parentUuid": f"{token}-u", "sessionId": self.claude_session,
                 "timestamp": now, "cwd": "/bench/dashboard-soak/r22",
                 "gitBranch": "main", "requestId": f"request-{token}",
                 "message": {"id": f"message-{token}", "role": "assistant",
                             "model": _SUSTAINED_CLAUDE_MODEL,
                             "content": [{"type": "text", "text": f"ack {token}"}],
                             "usage": {**_SUSTAINED_CLAUDE_USAGE,
                                       "cache_read_input_tokens": 0,
                                       "cache_creation_input_tokens": 0}}},
            ]
            path = self.claude_path
        elif provider == "codex":
            usage = _SUSTAINED_CODEX_USAGE
            total = usage["input_tokens"] + usage["output_tokens"]
            self.codex_total += total
            rows = [
                {"timestamp": now, "type": "event_msg",
                 "payload": {"type": "agent_message", "message": token}},
                {"timestamp": now, "type": "event_msg",
                 "payload": {"type": "token_count", "info": {
                     "last_token_usage": {
                         "input_tokens": usage["input_tokens"],
                         "cached_input_tokens": 0,
                         "output_tokens": usage["output_tokens"],
                         "reasoning_output_tokens": 0, "total_tokens": total},
                     "total_token_usage": {"total_tokens": self.codex_total}}}},
            ]
            path = self.codex_path
        else:
            raise ValueError(f"unknown provider {provider}")
        with path.open("a", encoding="utf-8") as handle:
            handle.write("".join(json.dumps(row, separators=(",", ":")) + "\n"
                                 for row in rows))
        return path


class _ConversationCommitPoller(threading.Thread):
    """A read-only connection to the run's own conversation store that
    polls every 250 ms for the stimulus tokens in the harness's two files.
    A token's commit lies after the last poll without it and at or before
    the first poll with it. No product change: it reads committed rows."""

    def __init__(self, db: pathlib.Path, claude_path: pathlib.Path,
                 codex_path: pathlib.Path, *, interval=SUSTAINED_POLL_SECONDS,
                 claude_messages: bool = False):
        super().__init__(daemon=True)
        self.db, self.interval = db, interval
        self.claude_path, self.codex_path = str(claude_path), str(codex_path)
        self.polls: list = []          # [{"t": ms, "tokens": [new tokens]}]
        #: #1154 (the early-viewer diagnostic only): each committed Claude
        #: message UUID of the harness's file, with the first poll (ms) that
        #: held it, so the diagnostic expects messages, not only tokens.
        self.read_claude_messages = claude_messages
        self.claude_messages: dict = {}
        self.codex_conversation: "str | None" = None
        #: Set once the run's Claude conversation has a durable row, so the
        #: observer opens its viewer on an existing conversation, as the
        #: Codex viewer opens on a known key.
        self.claude_committed = False
        self.errors: list = []
        self._stop = threading.Event()
        self._seen: set = set()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        uri = f"file:{urllib.parse.quote(str(self.db))}?mode=ro"
        pattern = re.compile(SUSTAINED_TOKEN_PATTERN)
        conn = None
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                if conn is None:
                    conn = sqlite3.connect(uri, uri=True, timeout=0.2)
                texts = [row[0] or "" for row in conn.execute(
                    "SELECT text FROM conversation_messages WHERE source_path = ?",
                    (self.claude_path,))]
                codex = conn.execute(
                    "SELECT conversation_key, text FROM codex_conversation_messages "
                    "WHERE source_path = ?", (self.codex_path,)).fetchall()
                texts += [row[1] or "" for row in codex]
                if codex and self.codex_conversation is None:
                    self.codex_conversation = codex[0][0]
                if pattern.search("".join(texts[:len(texts) - len(codex)])):
                    self.claude_committed = True
                if self.read_claude_messages:
                    seen_at = time.time() * 1000
                    for (uuid,) in conn.execute(
                            "SELECT uuid FROM conversation_messages "
                            "WHERE source_path = ? AND uuid IS NOT NULL",
                            (self.claude_path,)):
                        self.claude_messages.setdefault(uuid, seen_at)
                found = set()
                for text in texts:
                    found.update(pattern.findall(text))
                new = sorted(found - self._seen)
                self._seen |= found
                self.polls.append({"t": time.time() * 1000, "tokens": new})
            except sqlite3.Error as exc:
                self.errors.append({"t": time.time() * 1000, "error": str(exc)[:200]})
                if conn is not None:
                    conn.close()
                    conn = None
            self._stop.wait(max(0.0, self.interval - (time.monotonic() - started)))
        if conn is not None:
            conn.close()


#: The two accounting pages observe one publication a few hundred
#: milliseconds apart; changes closer than this are one publication.
SUSTAINED_SAME_PUBLICATION_MS = 1000.0


def _value_change_times(series) -> list:
    """The instants a provider's displayed stimulus count changed."""
    times, previous = [], 0
    for at, index in series:
        if index != previous and index > 0:
            times.append(at)
        previous = index
    return times


def _changed_publication_intervals(change_times) -> list:
    """Intervals between consecutive changed-data publications, merging the
    providers' observations of one publication."""
    merged = []
    for at in sorted(change_times):
        if not merged or at - merged[-1] > SUSTAINED_SAME_PUBLICATION_MS:
            merged.append(at)
    return [b - a for a, b in zip(merged, merged[1:])]


def _live_changed_interval_count(events: list, units: dict) -> int:
    changes = []
    for kind, provider in (("claudeCost", "claude"), ("codexCost", "codex")):
        series = []
        for event in list(events):
            if event.get("kind") == kind:
                value = _parse_cost_text(event.get("value"))
                if value is not None:
                    series.append((float(event["t"]), round(value / units[provider])))
        changes += _value_change_times(sorted(series))
    return len(_changed_publication_intervals(changes))


def _sustained_analysis(raw: dict) -> dict:
    """Account for every stimulus from the raw series alone: the stimuli,
    the browser's observations and the store's poll log. Pure."""
    stimuli = raw["stimuli"]
    events = raw["browserEvents"]
    polls = raw["commitPolls"]
    units = raw["unitCostUsd"]
    window_start, window_end = raw["windowStartMs"], raw["windowEndMs"]
    problems: list = []
    by_provider = {"claude": [], "codex": []}
    for stimulus in stimuli:
        by_provider[stimulus["provider"]].append(stimulus)
    # Accounting: each displayed value is the cumulative count of applied
    # events times the unit cost, so it names the newest event it holds.
    applied = {"claude": [], "codex": []}
    codex_keys = set()
    for event in events:
        kind = event.get("kind")
        if kind not in ("claudeCost", "codexCost"):
            continue
        provider = "claude" if kind == "claudeCost" else "codex"
        value = _parse_cost_text(event.get("value"))
        if value is None:
            continue
        if provider == "codex":
            codex_keys.add(event.get("key"))
        index = round(value / units[provider])
        if abs(value - index * units[provider]) > 0.0051 + 1e-9:
            problems.append(f"{provider} displayed {event.get('value')} is not a "
                            "whole number of stimuli")
            continue
        applied[provider].append((float(event["t"]), index))
    if len({key for key in codex_keys if key is not None}) > 1:
        problems.append("the harness's Codex session row changed identity")
    if any(event.get("kind") == "codexAmbiguous" for event in events):
        problems.append("more than one new Codex session row appeared")
    events_out = []
    latencies = []
    changes = []
    for provider in ("claude", "codex"):
        series = sorted(applied[provider])
        if any(b[1] < a[1] for a, b in zip(series, series[1:])):
            problems.append(f"{provider} displayed value went backwards")
        changes += _value_change_times(series)
        for stimulus in sorted(by_provider[provider], key=lambda s: s["index"]):
            hit = next(((t, index) for t, index in series
                        if index >= stimulus["index"]), None)
            if hit is None:
                outcome, latency, at = "missing", None, None
                problems.append(f"{provider} stimulus {stimulus['index']} was never applied")
            else:
                at, index = hit
                outcome = "applied" if index == stimulus["index"] else "coalesced"
                latency = at - stimulus["appendedAtMs"]
                if latency < 0:
                    problems.append(f"{provider} stimulus {stimulus['index']} "
                                    "displayed before it was appended")
                latencies.append(latency)
            events_out.append({
                "provider": provider, "index": stimulus["index"],
                "surface": "accounting", "outcome": outcome,
                "publication": None if at is None else {"atMs": at, "holdsIndex": hit[1]},
                "latencyMs": latency})
    # The conversation viewers: each token's first display.
    first_seen = {}
    for event in sorted(events, key=lambda e: e.get("t", 0)):
        if event.get("kind") in ("claudeTokens", "codexTokens"):
            for token in event.get("tokens") or ():
                first_seen.setdefault(token, float(event["t"]))
    for stimulus in stimuli:
        seen = first_seen.get(stimulus["token"])
        latency = None if seen is None else seen - stimulus["appendedAtMs"]
        if latency is None:
            problems.append(f"{stimulus['provider']} conversation stimulus "
                            f"{stimulus['index']} was never displayed")
        else:
            latencies.append(latency)
        events_out.append({
            "provider": stimulus["provider"], "index": stimulus["index"],
            "surface": "conversation", "outcome": "missing" if seen is None else "applied",
            "latencyMs": latency})
    # Durable commits: the bracket of each token.
    brackets = {}
    previous = None
    for poll in polls:
        for token in poll.get("tokens") or ():
            brackets.setdefault(token, (previous, float(poll["t"])))
        previous = float(poll["t"])
    # Each provider's commits are gated on their own (review F3): merging
    # both providers' brackets halves every interval and hides a stall in
    # one provider while the other keeps committing.
    commits: dict = {"claude": {}, "codex": {}}
    for stimulus in stimuli:
        bracket = brackets.get(stimulus["token"])
        if bracket is None or bracket[0] is None:
            problems.append(f"{stimulus['provider']} conversation stimulus "
                            f"{stimulus['index']} has no committed publication")
            continue
        commits[stimulus["provider"]].setdefault(bracket, []).append(
            stimulus["token"])
    per_provider = {}
    for provider in ("claude", "codex"):
        ordered = sorted(commits[provider])
        gaps = []
        if ordered:
            gaps.append(ordered[0][1] - window_start)
            intervals = [b[1] - a[0] for a, b in zip(ordered, ordered[1:])]
            gaps += intervals
            gaps.append(window_end - ordered[-1][0])
        else:
            intervals = []
            problems.append(f"no {provider} conversation commit was observed")
        if any(gap > SUSTAINED_COMMIT_GAP_CEILING_MS for gap in gaps):
            problems.append(f"a {provider} conversation commit gap "
                            f"{max(gaps):.0f} ms exceeds "
                            f"{SUSTAINED_COMMIT_GAP_CEILING_MS:.0f} ms")
        commit_p95 = percentile(intervals, 0.95) if intervals else None
        if commit_p95 is None or commit_p95 > SUSTAINED_COMMIT_P95_CEILING_MS:
            problems.append(f"{provider} conversation commit interval p95 is "
                            "unmeasured or over "
                            f"{SUSTAINED_COMMIT_P95_CEILING_MS:.0f} ms")
        per_provider[provider] = {
            "commitCount": len(ordered), "commitGapsMs": gaps,
            "maxCommitGapMs": max(gaps) if gaps else None,
            "commitIntervalP95Ms": commit_p95}
    changed_intervals = _changed_publication_intervals(changes)
    if latencies and max(latencies) > SUSTAINED_EVENT_LATENCY_CEILING_MS:
        problems.append(f"maximum per-event applied latency {max(latencies):.0f} ms "
                        f"exceeds {SUSTAINED_EVENT_LATENCY_CEILING_MS:.0f} ms")
    if len(changed_intervals) < SUSTAINED_MIN_CHANGED_INTERVALS:
        problems.append(f"{len(changed_intervals)} changed-data final intervals, "
                        f"fewer than {SUSTAINED_MIN_CHANGED_INTERVALS}")
    return {
        "events": events_out,
        "maxEventLatencyMs": max(latencies) if latencies else None,
        "p95EventLatencyMs": percentile(latencies, 0.95) if latencies else None,
        "changedIntervalCount": len(changed_intervals),
        "commits": per_provider,
        "maxCommitGapMs": max((entry["maxCommitGapMs"] for entry in
                               per_provider.values()
                               if entry["maxCommitGapMs"] is not None),
                              default=None),
        "coalescedCount": sum(e["outcome"] == "coalesced" for e in events_out),
        "missingCount": sum(e["outcome"] == "missing" for e in events_out),
        "problems": problems,
    }


def _sustained_problems(metrics: dict, *, gate: bool = True) -> "list[str]":
    """Validate the sustained receipt from its raw series: the window and
    the stimulus cadence, every stimulus accounted for, the commit gaps, and
    the nine fields recomputed over the sustained series and, unless
    ``gate`` is false, compared with their full-size ceilings. A protocol
    proof on the small fixture passes ``gate=False``: the ceilings are
    full-size product limits, which it reports apart (`_sustained_gate_problems`)
    rather than letting them decide whether the protocol works."""
    raw = metrics.get("raw")
    if not isinstance(raw, dict):
        return ["the sustained raw series is missing"]
    problems = []
    stimuli = raw.get("stimuli") or []
    window = (float(raw.get("windowEndMs") or 0) - float(raw.get("windowStartMs") or 0)) / 1000
    if window < SUSTAINED_MIN_SECONDS:
        problems.append(f"the stimulus window {window:.0f} s is shorter than "
                        f"{SUSTAINED_MIN_SECONDS:.0f} s")
    for provider in ("claude", "codex"):
        own = sorted((s for s in stimuli if s.get("provider") == provider),
                     key=lambda s: s["index"])
        if [s["index"] for s in own] != list(range(1, len(own) + 1)):
            problems.append(f"{provider} stimulus sequence is incomplete")
        if len(own) < SUSTAINED_MIN_EVENTS:
            problems.append(f"{len(own)} {provider} stimuli, fewer than "
                            f"{SUSTAINED_MIN_EVENTS}")
        spacing = [(b["appendedAtMs"] - a["appendedAtMs"]) / 1000
                   for a, b in zip(own, own[1:])]
        if any(abs(gap - SUSTAINED_INTERVAL_SECONDS) > SUSTAINED_APPEND_SLACK_SECONDS
               for gap in spacing):
            problems.append(f"{provider} appends drifted from the 5 s cadence")
    tokens = [s.get("token") for s in stimuli]
    if len(set(tokens)) != len(tokens):
        problems.append("stimulus tokens are not unique")
    try:
        analysis = _sustained_analysis(raw)
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        return problems + [f"the sustained series cannot be analysed: {exc}"]
    problems += analysis["problems"]
    for field in BOTH_ACTIVE_GATED_FIELDS:
        if not _finite_nonnegative(metrics.get(field)):
            problems.append(f"sustained {field} is unmeasured")
    if gate:
        problems += _sustained_gate_problems(metrics)
    if not (_finite_nonnegative(metrics.get("mutationToRenderMs"))
            and analysis["maxEventLatencyMs"] is not None
            and math.isclose(float(metrics["mutationToRenderMs"]),
                             analysis["maxEventLatencyMs"], abs_tol=1e-6)):
        problems.append("sustained mutationToRenderMs is not the maximum "
                        "per-event applied latency")
    problems += _live_series_problems(metrics)
    problems += _ring_evidence_problems(
        (metrics.get("liveDiagnostics") or {}).get("maintenanceRing"),
        metrics.get("retentionRingProblems"))
    return problems


def _sustained_gate_problems(metrics: dict) -> "list[str]":
    """The nine fields against their full-size ceilings."""
    return [f"sustained {field} {float(metrics[field]):.3f} exceeds {limit}"
            for field, limit in BOTH_ACTIVE_GATED_FIELDS.items()
            if _finite_nonnegative(metrics.get(field))
            and float(metrics[field]) > limit]


def _sustained_observer_env(env: dict) -> dict:
    """The browser observer's environment (#862 I8d H2).

    The observer runs under the regime's environment, whose HOME is the
    probe's home, so Playwright's default lookup (``$HOME``'s browser cache)
    finds no Chromium there. The browser is resolved independently of that
    HOME: an explicit ``PLAYWRIGHT_BROWSERS_PATH`` in the regime env or in the
    environment the harness was invoked with wins, otherwise Playwright's
    per-platform default under the invoking user's real home (the password
    database, never ``$HOME``)."""
    observer = dict(env)
    chosen = env.get("PLAYWRIGHT_BROWSERS_PATH") or _INVOKING_ENV.get(
        "PLAYWRIGHT_BROWSERS_PATH")
    if not chosen:
        home = pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir)
        chosen = str(home / ("Library/Caches" if sys.platform == "darwin"
                             else ".cache") / "ms-playwright")
    observer["PLAYWRIGHT_BROWSERS_PATH"] = chosen
    return observer


def _measure_sustained_regime(root: pathlib.Path, binary: pathlib.Path,
                              env: dict, namespace: dict, sync_interval: float,
                              *, seconds: float = SUSTAINED_MIN_SECONDS,
                              browser: bool = True,
                              stop_early_seconds: "float | None" = None,
                              early_claude_viewer: bool = False,
                              diagnostic: bool = False,
                              shots_dir: "pathlib.Path | None" = None) -> dict:
    """Run the sustained regime on ``root``. The window runs at least
    ``seconds`` and extends (to SUSTAINED_MAX_SECONDS) until each provider
    has its 100 events. ``stop_early_seconds`` is the deliberately
    unfinished control: the observers stop that long into the window, while
    the stimuli continue, so the final stimuli go unaccounted.
    ``early_claude_viewer`` and ``diagnostic`` serve the early-open
    reproduction only (`run_early_viewer_diagnostic`): the Claude viewer
    opens before its transcript exists, and the window ends at ``seconds``
    whatever the event counts. The gated regime never sets either. With
    ``diagnostic`` (#1154 §6.5) the observer runs its gated per-viewport
    mode: the appender and the measurement clock start only once both early
    Claude viewers show their absent shell, the first append comes one
    interval after that release, and after the drain the observer walks
    every viewer and captures references into ``shots_dir``."""
    run_id = secrets.token_hex(6)
    targets = _SustainedTargets(root, run_id)
    pricing = namespace["_load_sibling"]("_lib_pricing")
    units = _sustained_unit_costs(pricing.CLAUDE_MODEL_PRICING,
                                  pricing.CODEX_MODEL_PRICING)
    stimuli, browser_events, observer_errors = [], [], []
    with _live_regime_dashboard(root, binary, env, sync_interval) as live:
        _await_warm_publication(live.port, "sustained")
        attribution_lag = _admit_claude_attribution_lag(
            binary.parent.parent, env, "sustained")
        initial, _latency = _live_debug(live.port)
        initial_tick = int((initial.get("tick") or {}).get("tick_seq", 0))
        initial_conversation = max((int(row.get("started_ns") or 0)
            for row in (initial.get("tick") or {}).get("conversation_sync") or []),
            default=0)
        poller = _ConversationCommitPoller(
            root / "data" / "conversations.db", targets.claude_path,
            targets.codex_path,
            **({"claude_messages": True} if diagnostic else {}))
        observer = None
        reader = None
        observer_log_path = root / f"sustained-browser-{run_id}.log"
        observer_log = observer_log_path.open("w", encoding="utf-8")
        if browser:
            observer_env = _sustained_observer_env(dict(os.environ))
            if diagnostic and shots_dir is not None:
                observer_env[EARLY_VIEWER_SHOTS_ENV] = str(shots_dir)
            observer = _launch(
                ["node", str(REPO / "bench" / "dashboard-soak-browser.mjs"),
                 f"http://127.0.0.1:{live.port}", targets.claude_session,
                 SUSTAINED_TOKEN_PATTERN, "100",
                 *(("diagnostic",) if diagnostic else ())],
                cwd=REPO, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=observer_log, text=True, bufsize=1,
                env=observer_env)

            def read_observer():
                for line in observer.stdout:
                    try:
                        browser_events.append(json.loads(line))
                    except ValueError:
                        observer_errors.append(line[:200])
            reader = threading.Thread(target=read_observer, daemon=True)
            reader.start()
            ready_deadline = time.monotonic() + 300
            while not any(e.get("kind") == "ready" for e in browser_events):
                if observer.poll() is not None or time.monotonic() > ready_deadline:
                    if observer.poll() is None:
                        observer.kill()
                    observer.wait()
                    observer_log.close()
                    stages = [e.get("stage") for e in browser_events
                              if e.get("kind") == "stage"]
                    raise RuntimeError(
                        f"the sustained browser observer did not start (stages "
                        f"{stages}): " + observer_log_path.read_text()[-1500:])
                time.sleep(0.1)
        gate = None
        early_viewer: dict = {}
        try:
            poller.start()
            if diagnostic and observer is not None:
                # #1154 §6.5: nothing is appended until both early Claude
                # viewers show their absent shell; an unmet gate ends the
                # run (invalid) without a single append.
                gate = _await_early_viewer_gate(browser_events, observer)
            gate_failed = gate is not None and not gate["met"]
            tracker = _ProcessTreeTracker(live.proc.pid)
            high_water = {"start": _allocation_high_water(live.proc.pid)}
            samples, diagnostics, polls = [], [], []
            main_records: dict[int, dict] = {}
            conversation_records: dict[int, dict] = {}
            window_start_ms = time.time() * 1000
            window_start = time.monotonic()
            next_sample = 0.0
            counts = {"claude": 0, "codex": 0}
            appending = threading.Event()
            appending.set()
            append_errors: list = []

            def append_rounds():
                # Its own thread, so a slow debug read never delays the cadence.
                due = window_start
                try:
                    if diagnostic:
                        # #1154 §6.5: the cadence starts at the gate's
                        # release; the first append is one interval later,
                        # so no deadline is already in the past.
                        due += SUSTAINED_INTERVAL_SECONDS
                        while appending.is_set() and time.monotonic() < due:
                            time.sleep(min(0.05, max(0.0, due - time.monotonic())))
                    while appending.is_set():
                        for provider in ("claude", "codex"):
                            token = f"r22x{secrets.token_hex(10)}"
                            appended_ms = time.time() * 1000
                            source = targets.append(provider, token)
                            if not _record_regime_activity(
                                    namespace, root, provider, source):
                                raise RuntimeError(
                                    f"sustained could not publish {provider} "
                                    "activity evidence")
                            stimuli.append({"provider": provider,
                                            "index": counts[provider] + 1,
                                            "token": token, "appendedAtMs": appended_ms})
                            counts[provider] += 1
                        due += SUSTAINED_INTERVAL_SECONDS
                        while appending.is_set() and time.monotonic() < due:
                            time.sleep(min(0.05, max(0.0, due - time.monotonic())))
                except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                    append_errors.append(str(exc)[:500])

            appender = threading.Thread(target=append_rounds, daemon=True)
            if not gate_failed:
                appender.start()

            def tell_observer(command):
                if observer is None or observer.poll() is not None:
                    return
                try:
                    observer.stdin.write(json.dumps(command) + "\n")
                    observer.stdin.flush()
                except (BrokenPipeError, OSError):
                    pass

            told_codex = told_claude = False
            if early_claude_viewer:
                tell_observer({"claudeConversation": True})
                told_claude = True
            stopped_early = False
            window_end_ms = None
            drain_deadline = None
            while True:
                now = time.monotonic()
                elapsed = now - window_start
                if append_errors:
                    appending.clear()
                    raise RuntimeError("a sustained append failed: " + append_errors[0])
                enough = elapsed >= seconds and (diagnostic or (
                    min(counts.values()) >= SUSTAINED_MIN_EVENTS
                    and (not browser or stop_early_seconds is not None
                         or _live_changed_interval_count(
                             browser_events, units) >= SUSTAINED_MIN_CHANGED_INTERVALS)))
                if window_end_ms is None and (
                        gate_failed or enough or elapsed >= SUSTAINED_MAX_SECONDS):
                    appending.clear()
                    if appender.ident is not None:
                        appender.join(timeout=30)
                    window_end_ms = time.time() * 1000
                    drain_deadline = time.monotonic() + (
                        0.0 if gate_failed else SUSTAINED_DRAIN_SECONDS)
                if (stop_early_seconds is not None and not stopped_early
                        and elapsed >= stop_early_seconds):
                    stopped_early = True
                    poller.stop()
                    tell_observer({"stop": True})
                if drain_deadline is not None and now >= drain_deadline:
                    break
                if observer is not None and not told_codex and poller.codex_conversation:
                    tell_observer({"codexConversation": poller.codex_conversation})
                    told_codex = True
                if observer is not None and not told_claude and poller.claude_committed:
                    tell_observer({"claudeConversation": True})
                    told_claude = True
                debug, api_latency = _live_debug(live.port)
                polls.append({"seq": len(polls), "latencyMs": api_latency})
                if now >= next_sample:
                    diagnostics.append(debug)
                    samples.append({**_process_sample(live.proc.pid, tracker),
                                    "apiLatencyMs": api_latency,
                                    "pollSeq": len(polls) - 1,
                                    "ownerEstimatedBytes": _owner_estimates(debug)})
                    next_sample = now + min(1.0, max(0.25, sync_interval / 5))
                tick = debug.get("tick") or {}
                for row in tick.get("records") or []:
                    seq = row.get("seq")
                    if type(seq) is int and seq > initial_tick:
                        main_records[seq] = row
                for row in tick.get("conversation_sync") or []:
                    started_ns = row.get("started_ns")
                    if type(started_ns) is int and started_ns > initial_conversation:
                        conversation_records[started_ns] = row
                time.sleep(0.05)
            appending.clear()
            poller.stop()
            poller.join(timeout=5)
            if observer is not None and gate is not None and gate["met"]:
                early_viewer = _finalize_early_viewers(
                    stimuli, poller.claude_messages, browser_events, observer,
                    tell_observer)
            if observer is not None:
                tell_observer({"stop": True})
                try:
                    observer.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    observer.kill()
                    observer.wait()
                reader.join(timeout=5)
                early_viewer["observerExitCode"] = observer.returncode
        finally:
            # Never leave the appender, the poller or the browser running.
            if 'appending' in locals():
                appending.clear()
            poller.stop()
            if observer is not None and observer.poll() is None:
                observer.kill()
                observer.wait()
            observer_log.close()
        owners = _peak_memory_owners(diagnostics)
        end_high_water = _allocation_high_water(live.proc.pid)
    diagnostics_out = {
        "samples": samples, "processCpu": _process_cpu_summary(samples),
        "polls": polls, "pollCount": len(polls),
        "initialTickSeq": initial_tick,
        "mainRecords": [main_records[seq] for seq in sorted(main_records)],
        "conversationRecords": [conversation_records[key]
                                for key in sorted(conversation_records)],
        "maintenanceRing": _maintenance_ring_rows(diagnostics),
        "claudeAttributionLagAtStart": attribution_lag,
        "owners": owners, "rssLabel": TREE_RSS_LABEL,
        "childLifecycle": tracker.log(),
        "allocationHighWater": {**high_water, "end": end_high_water},
    }
    raw = {"stimuli": stimuli, "browserEvents": browser_events,
           "commitPolls": poller.polls, "commitPollErrors": poller.errors,
           "observerErrors": observer_errors,
           "unitCostUsd": units, "windowStartMs": window_start_ms,
           "windowEndMs": window_end_ms, "stoppedEarly": stopped_early,
           "claudeSession": targets.claude_session,
           "codexSession": targets.codex_session,
           "codexConversation": poller.codex_conversation}
    if diagnostic:
        raw["earlyViewer"] = {**early_viewer, "gate": gate,
                              "commitMessages": dict(poller.claude_messages)}
    analysis = _sustained_analysis(raw)
    metrics = {**_recompute_live_series(diagnostics_out),
               "mutationToRenderMs": analysis["maxEventLatencyMs"],
               "liveDiagnostics": diagnostics_out,
               "raw": raw,
               "summary": {k: v for k, v in analysis.items()
                           if k != "events"},
               "gatedFields": list(BOTH_ACTIVE_GATED_FIELDS),
               "retentionRingProblems": _arm_retention_ring_problems(
                   diagnostics_out["maintenanceRing"]),
               "runtimeObservationCount": len(samples) + len(polls) + len(stimuli)}
    return metrics


# ── #862 §9.1 R22: the real TUI under a pseudo-terminal ───────────────────
#
# `cctally tui` runs unmodified on a pseudo-terminal; a minimal terminal
# emulator turns its output into the cells a person would see, and those
# cells are compared with values computed independently by the CLI kernels
# (the TUI and the dashboard share builders, so agreeing with the dashboard
# alone proves nothing).

TUI_COLUMNS = 140
TUI_ROWS = 48
TUI_SETTLE_SECONDS = 120.0
TUI_REFUSAL_SECONDS = 120.0
_TUI_SPENT_RE = re.compile(r"Spent\s+\$([0-9][0-9,]*\.[0-9]{2})")


class _VtScreen:
    """The subset of a VT100/xterm screen that a full-screen `rich` Live
    redraw uses: cursor motion and positioning, erase in display and line,
    insert/delete characters and lines, the alternate screen, scrolling at
    the bottom margin, wide characters. Attributes are ignored."""

    def __init__(self, columns: int, rows: int):
        self.columns, self.rows = columns, rows
        self.clear()
        self._pending = ""

    def clear(self) -> None:
        self.cells = [[" "] * self.columns for _ in range(self.rows)]
        self.row = self.col = 0
        self.saved = (0, 0)

    def _scroll(self) -> None:
        self.cells.pop(0)
        self.cells.append([" "] * self.columns)

    def _linefeed(self) -> None:
        if self.row == self.rows - 1:
            self._scroll()
        else:
            self.row += 1

    def _put(self, char: str) -> None:
        import unicodedata
        width = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if unicodedata.combining(char):
            return
        if self.col + width > self.columns:
            self.col = 0
            self._linefeed()
        self.cells[self.row][self.col] = char
        if width == 2 and self.col + 1 < self.columns:
            self.cells[self.row][self.col + 1] = ""
        self.col += width

    def _csi(self, params: str, final: str) -> None:
        private = params.startswith("?")
        values = [int(p) if p.isdigit() else 0
                  for p in params.lstrip("?").split(";")] if params.lstrip("?") else []
        first = values[0] if values else 0
        count = max(1, first)
        if private:
            if final in "hl" and ({47, 1047, 1049} & set(values)):
                self.clear()
            return
        if final == "A":
            self.row = max(0, self.row - count)
        elif final == "B":
            self.row = min(self.rows - 1, self.row + count)
        elif final == "C":
            self.col = min(self.columns - 1, self.col + count)
        elif final == "D":
            self.col = max(0, self.col - count)
        elif final == "E":
            self.row, self.col = min(self.rows - 1, self.row + count), 0
        elif final == "F":
            self.row, self.col = max(0, self.row - count), 0
        elif final == "G":
            self.col = min(self.columns - 1, count - 1)
        elif final == "d":
            self.row = min(self.rows - 1, count - 1)
        elif final in "Hf":
            row = values[0] if values else 1
            col = values[1] if len(values) > 1 else 1
            self.row = min(self.rows - 1, max(1, row) - 1)
            self.col = min(self.columns - 1, max(1, col) - 1)
        elif final == "J":
            if first == 0:
                self.cells[self.row][self.col:] = [" "] * (self.columns - self.col)
                for row in range(self.row + 1, self.rows):
                    self.cells[row] = [" "] * self.columns
            elif first == 1:
                for row in range(self.row):
                    self.cells[row] = [" "] * self.columns
                self.cells[self.row][:self.col + 1] = [" "] * (self.col + 1)
            else:
                self.cells = [[" "] * self.columns for _ in range(self.rows)]
        elif final == "K":
            line = self.cells[self.row]
            if first == 0:
                line[self.col:] = [" "] * (self.columns - self.col)
            elif first == 1:
                line[:self.col + 1] = [" "] * (self.col + 1)
            else:
                self.cells[self.row] = [" "] * self.columns
        elif final == "X":
            end = min(self.columns, self.col + count)
            self.cells[self.row][self.col:end] = [" "] * (end - self.col)
        elif final == "P":
            line = self.cells[self.row]
            del line[self.col:self.col + count]
            line.extend([" "] * (self.columns - len(line)))
        elif final == "@":
            line = self.cells[self.row]
            line[self.col:self.col] = [" "] * count
            del line[self.columns:]
        elif final == "L":
            for _ in range(count):
                self.cells.insert(self.row, [" "] * self.columns)
                self.cells.pop()
        elif final == "M":
            for _ in range(count):
                self.cells.pop(self.row)
                self.cells.append([" "] * self.columns)
        elif final == "S":
            for _ in range(count):
                self._scroll()
        # "m" (attributes) and anything else change no cell.

    def feed(self, data: str) -> None:
        data = self._pending + data
        self._pending = ""
        index = 0
        length = len(data)
        while index < length:
            char = data[index]
            if char == "\x1b":
                if index + 1 >= length:
                    self._pending = data[index:]
                    return
                kind = data[index + 1]
                if kind == "[":
                    end = index + 2
                    while end < length and not ("@" <= data[end] <= "~"):
                        end += 1
                    if end >= length:
                        self._pending = data[index:]
                        return
                    self._csi(data[index + 2:end], data[end])
                    index = end + 1
                    continue
                if kind == "]":
                    bel = data.find("\x07", index)
                    st = data.find("\x1b\\", index)
                    ends = [pos for pos in (bel, st) if pos >= 0]
                    if not ends:
                        self._pending = data[index:]
                        return
                    stop = min(ends)
                    index = stop + (1 if stop == bel else 2)
                    continue
                if kind in "()*+":
                    index += 3
                    continue
                if kind == "7":
                    self.saved = (self.row, self.col)
                elif kind == "8":
                    self.row, self.col = self.saved
                elif kind == "c":
                    self.clear()
                index += 2
                continue
            if char == "\r":
                self.col = 0
            elif char == "\n":
                self._linefeed()
            elif char == "\b":
                self.col = max(0, self.col - 1)
            elif char == "\t":
                self.col = min(self.columns - 1, (self.col // 8 + 1) * 8)
            elif char >= " " and char != "\x7f":
                self._put(char)
            index += 1

    def text(self) -> "list[str]":
        return ["".join(row).rstrip() for row in self.cells]


# The Current Week panel's bar row, not the header's "Used 37.0%" summary.
_TUI_USED_RE = re.compile(r"Used\s+[█░▏▎▍▌▋▊▉]+\s+([0-9]+\.[0-9])%")
TUI_QUIT_SECONDS = 60.0
_TUI_RESET_RE = re.compile(r"Reset\s+([A-Z][a-z]{2} [0-9]{2} [0-9]{2}:[0-9]{2})")


def _tui_cells(lines) -> dict:
    """The cells this protocol compares: the Current Week panel's Used and
    Spent, and its Reset instant (UTC, minute precision)."""
    joined = "\n".join(lines)
    spent = _TUI_SPENT_RE.search(joined)
    used = _TUI_USED_RE.search(joined)
    reset = _TUI_RESET_RE.search(joined)
    return {"spentUsd": None if spent is None
            else float(spent.group(1).replace(",", "")),
            "usedPercent": None if used is None else float(used.group(1)),
            "reset": None if reset is None else reset.group(1)}


class _TuiSession:
    """One `cctally tui` process on its own pseudo-terminal."""

    def __init__(self, binary: pathlib.Path, env: dict, *, extra=(),
                 columns=TUI_COLUMNS, rows=TUI_ROWS):
        import pty
        import struct
        import termios
        self.screen = _VtScreen(columns, rows)
        self.raw = bytearray()
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", rows, columns, 0, 0))
        child_env = {**env, "TERM": "xterm-256color", "COLUMNS": str(columns),
                     "LINES": str(rows),
                     # A TUI that does not quit is diagnosed, not just killed:
                     # SIGABRT then writes every thread's stack to the pty.
                     "PYTHONFAULTHANDLER": "1"}
        self.quitTimedOut = False
        child_env.pop("NO_COLOR", None)
        self.proc = subprocess.Popen(
            [sys.executable, str(binary), "tui", *extra],
            stdin=slave, stdout=slave, stderr=slave, env=child_env,
            start_new_session=True, close_fds=True)
        os.close(slave)
        self.master = master
        os.set_blocking(master, False)
        self._decoder = __import__("codecs").getincrementaldecoder("utf-8")(
            errors="replace")

    def pump(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            ready, _w, _x = select.select([self.master], [], [], min(remaining, 0.1))
            if not ready:
                if self.proc.poll() is not None:
                    return
                continue
            try:
                chunk = os.read(self.master, 65536)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                return
            if not chunk:
                return
            self.raw.extend(chunk)
            self.screen.feed(self._decoder.decode(chunk))

    def wait_for(self, predicate, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.pump(0.5)
            if predicate(self.screen.text()):
                return True
            if self.proc.poll() is not None:
                self.pump(0.2)
                return predicate(self.screen.text())
        return False

    def close(self) -> "int | None":
        if self.proc.poll() is None:
            try:
                os.write(self.master, b"q")
            except OSError:
                pass
            # Keep draining the terminal: a TUI blocked on a full pty buffer
            # cannot read the key that quits it.
            deadline = time.monotonic() + TUI_QUIT_SECONDS
            while self.proc.poll() is None and time.monotonic() < deadline:
                self.pump(0.2)
            try:
                self.proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                self.quitTimedOut = True
                os.kill(self.proc.pid, signal.SIGABRT)
                abort_deadline = time.monotonic() + 10
                while self.proc.poll() is None and time.monotonic() < abort_deadline:
                    self.pump(0.2)
            if self.proc.poll() is None:
                os.killpg(self.proc.pid, signal.SIGTERM)
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                    self.proc.wait()
        self.pump(0.2)
        os.close(self.master)
        return self.proc.returncode


#: Every TUI append (and the seed before the cold start) is one Claude
#: assistant record of this usage, without cache tokens, so its cost is one
#: line of the candidate's pricing table (review F7).
_TUI_APPEND_USAGE = {"input_tokens": 100_000, "output_tokens": 20_000}


def _tui_unit_cost(pricing: dict) -> float:
    """One TUI append's USD from the candidate's own pricing data (not a
    builder), required to be a whole number of cents so the expected cell
    is exact at the displayed precision."""
    model = pricing[_SUSTAINED_CLAUDE_MODEL]
    unit = (_TUI_APPEND_USAGE["input_tokens"] * model["input_cost_per_token"]
            + _TUI_APPEND_USAGE["output_tokens"] * model["output_cost_per_token"])
    if not (unit >= 0.01 and abs(unit * 100 - round(unit * 100)) < 1e-6):
        raise ValueError(f"the TUI append cost {unit} is not a whole number of cents")
    return round(unit, 2)


def _tui_append(root: pathlib.Path, marker: str) -> pathlib.Path:
    """One Claude append of `_TUI_APPEND_USAGE` to the corpus's first file."""
    target, row = _provider_event_row(root, "claude", marker)
    row["message"]["model"] = _SUSTAINED_CLAUDE_MODEL
    row["message"]["usage"] = {**_TUI_APPEND_USAGE,
                               "cache_read_input_tokens": 0,
                               "cache_creation_input_tokens": 0}
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, separators=(",", ":")) + "\n")
    return target


def _tui_snapshot_spent(binary: pathlib.Path, env: dict, data_dir: pathlib.Path,
                        start: dt.datetime, scratch_parent: pathlib.Path) -> float:
    """The `range-cost` kernel's total since ``start``, run against a
    SNAPSHOT copy of the cache store (review F7): range-cost ingests, and on
    the measured store that ingest would serve the TUI's later pickup, so
    the TUI's own ingest path would never run. Taken once, before any TUI
    process starts, while nothing writes the store."""
    snapshot = pathlib.Path(tempfile.mkdtemp(prefix="tui-expected-",
                                             dir=scratch_parent))
    try:
        snapshot_data = snapshot / "data"
        snapshot_data.mkdir()
        for name in ("cache.db", "cache.db-wal", "cache.db-shm", "config.json"):
            source = data_dir / name
            if source.exists():
                try:
                    _clonefile(source, snapshot_data / name)
                except (OSError, AttributeError):
                    shutil.copy2(source, snapshot_data / name)
        done = _launch_run(
            [str(binary), "range-cost", "-s", start.isoformat(), "--total-only"],
            env={**env, "CCTALLY_DATA_DIR": str(snapshot_data)},
            capture_output=True, text=True, timeout=3600)
        if done.returncode != 0:
            raise RuntimeError(f"range-cost failed: {done.stderr[-1500:]}")
        return float(done.stdout.strip())
    finally:
        shutil.rmtree(snapshot, ignore_errors=True)


def _tui_expected_cells(base_spent: float, unit: float, appended: int,
                        week_end: dt.datetime, used_percent: float) -> dict:
    """The cells' expected values, independent of the TUI and dashboard
    builders: Used is the reading the harness recorded, Reset its reset
    instant, Spent the snapshot's `range-cost` total plus the harness's own
    appends at their known cost."""
    return {"spentUsd": round(float(base_spent) + appended * unit, 2),
            "usedPercent": round(float(used_percent), 1),
            "reset": week_end.astimezone(dt.timezone.utc).strftime("%b %d %H:%M")}


def _tui_record_reading(binary: pathlib.Path, env: dict, week_end: dt.datetime,
                        used_percent: float) -> None:
    """One status-line reading through the product's own `record-usage`, so
    the Current Week card has a current week whatever the corpus's age."""
    done = _launch_run(
        [str(binary), "record-usage", "--percent", str(used_percent),
         "--resets-at", str(int(week_end.timestamp()))],
        env=env, capture_output=True, text=True, timeout=600)
    if done.returncode != 0:
        raise RuntimeError(f"record-usage failed: {done.stderr[-1500:]}")


def _tui_compare(observed: dict, expected: dict) -> "list[str]":
    problems = []
    for field, value in expected.items():
        if value is None:
            problems.append(f"expected {field} is unavailable")
        elif observed.get(field) is None:
            problems.append(f"the TUI shows no {field}")
        elif isinstance(value, str):
            if observed[field] != value:
                problems.append(f"the TUI shows {field} {observed[field]} where "
                                f"the reading names {value}")
        elif abs(float(observed[field]) - float(value)) > 0.005 + 1e-9:
            problems.append(f"the TUI shows {field} {observed[field]} where the "
                            f"harness expects {value}")
    return problems


def _run_tui_protocol(root: pathlib.Path, binary: pathlib.Path, env: dict, *,
                      appends: int = 3, unfinished: bool = False,
                      settle_seconds: float = None) -> dict:
    """The real TUI on ``root``: a seed append, the cold start, ``appends``
    Claude appends the TUI must pick up, a restart, and a refused store (the
    cache maintenance lock held), each step's cells against values computed
    before the step and outside the TUI. ``unfinished`` is the control: its
    last append step takes the screen from before that append, as a harness
    that stopped watching too early would, and compares it with the
    post-append expectation."""
    settle = TUI_SETTLE_SECONDS if settle_seconds is None else float(settle_seconds)
    steps = []
    data_dir = root / "data"
    now = dt.datetime.now(dt.timezone.utc)
    week_end = (now + dt.timedelta(days=3)).replace(minute=0, second=0, microsecond=0)
    used = 37.0
    checkout = binary.resolve().parent.parent
    unit = _tui_unit_cost(_candidate_module(checkout, "_lib_pricing").CLAUDE_MODEL_PRICING)
    _tui_record_reading(binary, env, week_end, used)
    base = _tui_snapshot_spent(binary, env, data_dir, week_end - dt.timedelta(days=7),
                               root.parent)
    # The seed: the cold start's expected Spent is never the vacuous $0.00 a
    # corpus older than the week would give (review F2).
    _tui_append(root, f"tui-seed-{secrets.token_hex(8)}")
    appended = 1

    def expected_now():
        return _tui_expected_cells(base, unit, appended, week_end, used)

    def capture(label: str, session: _TuiSession, expected: dict, *, screen=None,
                seconds=settle):
        def matches(lines):
            return not _tui_compare(_tui_cells(lines), expected)
        waited = time.monotonic()
        if screen is None:
            session.wait_for(matches, seconds)
            lines = session.screen.text()
        else:
            lines = screen
        observed = _tui_cells(lines)
        step = {"step": label, "observed": observed, "expected": expected,
                "problems": _tui_compare(observed, expected),
                "waitedSeconds": round(time.monotonic() - waited, 3),
                "screen": lines}
        steps.append(step)
        return step

    session = _TuiSession(binary, env)
    try:
        capture("coldStart", session, expected_now())
        for index in range(appends):
            session.pump(0.2)
            before = session.screen.text()
            _tui_append(root, f"tui-{secrets.token_hex(8)}")
            appended += 1
            # The control reads the screen as it was before this append.
            capture(f"append{index + 1}", session, expected_now(),
                    screen=before if unfinished and index == appends - 1 else None)
        tui_exit = session.close()
    finally:
        if session.proc.poll() is None:
            session.close()
    session = _TuiSession(binary, env)
    try:
        capture("restart", session, expected_now())
    finally:
        restart_exit = session.close()
    lock_path = data_dir / "cache.db.maintenance.lock"
    refusal = {"lockPath": str(lock_path), "lockExisted": lock_path.exists()}
    if lock_path.exists():
        # The refused store's expected cells are fixed before the lock is
        # taken (review F1): the store cannot change under it, and the TUI's
        # named fallback must still show the same Spent, Used and Reset.
        expected = expected_now()
        with open(lock_path, "r+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            session = _TuiSession(binary, env)
            try:
                step = capture("refusedStore", session, expected,
                               seconds=max(settle, TUI_REFUSAL_SECONDS))
            finally:
                refusal_exit = session.close()
        text = "\n".join(step["screen"]) + session.raw.decode("utf-8", "replace")
        refusal.update({"exitCode": refusal_exit,
                        "quitTimedOut": session.quitTimedOut,
                        # The thread stacks SIGABRT printed, when it had to.
                        "stuckTail": (session.raw.decode("utf-8", "replace")[-12000:]
                                      if session.quitTimedOut else None),
                        "namesMaintenance": "maintenance" in text,
                        "traceback": "Traceback (most recent call last)" in text})
    return {"steps": steps, "tuiExitCode": tui_exit,
            "restartExitCode": restart_exit, "refusal": refusal,
            "unitCostUsd": unit, "baseSpentUsd": base, "appendCount": appended,
            "columns": TUI_COLUMNS, "rows": TUI_ROWS, "startedAt": now.isoformat(),
            "weekEnd": week_end.isoformat(), "usedPercent": used}


def _tui_protocol_problems(receipt: dict) -> "list[str]":
    problems = []
    steps = receipt.get("steps") or []
    labels = [step.get("step") for step in steps]
    if not labels or labels[0] != "coldStart" or "restart" not in labels or not any(
            str(label).startswith("append") for label in labels):
        problems.append("the TUI protocol is missing a cold start, an append or a restart")
    if "refusedStore" not in labels:
        problems.append("the refused-store step compared no cells")
    for step in steps:
        for problem in step.get("problems") or ():
            problems.append(f"{step.get('step')}: {problem}")
        recomputed = _tui_compare(step.get("observed") or {}, step.get("expected") or {})
        if recomputed != (step.get("problems") or []):
            problems.append(f"{step.get('step')}: recorded problems disagree with the cells")
    # Each expectation is the harness's own arithmetic: the snapshot base
    # plus every append so far at its known cost.
    unit, base = receipt.get("unitCostUsd"), receipt.get("baseSpentUsd")
    if not (_finite_nonnegative(unit) and float(unit) > 0
            and _finite_nonnegative(base)):
        problems.append("the TUI expectation's unit cost or base is missing")
    else:
        count = 1
        for step in steps:
            if str(step.get("step")).startswith("append"):
                count += 1
            want = round(float(base) + count * float(unit), 2)
            got = (step.get("expected") or {}).get("spentUsd")
            if not (_finite_nonnegative(got) and abs(float(got) - want) < 1e-9):
                problems.append(f"{step.get('step')}: expected Spent is not the "
                                "base plus the appends so far")
        if receipt.get("appendCount") != count:
            problems.append("the TUI append count does not match its steps")
    appended = [step for step in steps if str(step.get("step")).startswith("append")]
    values = [(step.get("expected") or {}).get("spentUsd") for step in appended]
    first = (steps[0].get("expected") or {}).get("spentUsd") if steps else None
    if not (_finite_nonnegative(first) and float(first) > 0):
        problems.append("the cold start's expected Spent is not positive")
    if first is None or any(v is None for v in values) or not all(
            later > earlier for earlier, later in zip([first] + values, values)):
        problems.append("the appends did not move the expected Spent cell")
    for label in ("tuiExitCode", "restartExitCode"):
        if receipt.get(label) != 0:
            problems.append(f"{label} is {receipt.get(label)}")
    refusal = receipt.get("refusal") or {}
    if not refusal.get("lockExisted"):
        problems.append("the refused-store step did not run (no maintenance lock file)")
    else:
        if refusal.get("traceback") or not refusal.get("namesMaintenance"):
            problems.append("the refused store did not produce a named refusal")
        if refusal.get("exitCode") != 0:
            problems.append(f"the refused-store TUI exit code is {refusal.get('exitCode')}")
    return problems


PROTOCOL_PROOFS = ("retention", "sustained", "tui")


def run_protocol_proof(args) -> dict:
    """#862 §9.1: one protocol on a freshly built small fixture under
    --root, finished or (with --unfinished-control) deliberately unfinished.
    Never certifies full size. The verdict is the protocol's own validator:
    `verified` with no problems, or the problems that reject it."""
    root_dir = pathlib.Path(args.root).expanduser().resolve()
    root_dir.mkdir(parents=True, exist_ok=False)
    proof_args = argparse.Namespace(**vars(args))
    proof_args.output = root_dir / "proof.json"
    source, root, fingerprint = _prepare_small_fixture(proof_args)
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    binary = checkout / "bin" / "cctally"
    env = _fixture_env(root, production_shaped=True)
    kind = args.protocol_proof
    unfinished = bool(args.unfinished_control)
    started = time.time()
    gate_problems = None
    if kind == "retention":
        proof_args.root = str(root)
        proof_args.fixture_copy = source
        probe = _run_retention_when_due(proof_args, {
            "fixtureSourceFingerprint": fingerprint,
            "measurementHost": socket.gethostname()},
            stop_after_first_delete=unfinished)
        receipt = probe["measurements"]
        problems = _retention_when_due_problems(receipt)
    elif kind == "sustained":
        namespace = _load_candidate_namespace(checkout, env)
        receipt = _measure_sustained_regime(
            root, binary, env, namespace, args.sync_interval,
            stop_early_seconds=(SUSTAINED_MIN_SECONDS / 2 if unfinished else None))
        problems = _sustained_problems(receipt, gate=False)
        gate_problems = _sustained_gate_problems(receipt)
    else:
        receipt = _run_tui_protocol(root, binary, env, unfinished=unfinished)
        problems = _tui_protocol_problems(receipt)
    result = {"schemaVersion": 1, "kind": "protocolProof", "protocol": kind,
              "scale": "small", "unfinishedControl": unfinished,
              "fixtureSourceFingerprint": fingerprint,
              "durationSeconds": time.time() - started,
              "verified": not problems, "problems": problems,
              # The full-size ceilings, measured on the small fixture: product
              # evidence, not a verdict on the protocol.
              "fullSizeGateProblems": gate_problems,
              "receipt": receipt}
    proof_args.output.write_text(json.dumps(result, indent=1, sort_keys=True,
                                            default=str, allow_nan=False) + "\n")
    return result


#: #1154 §6.5: the two early Claude viewers (gated before the first append)
#: and the post-commit Codex control, by the name the observer reports.
EARLY_CLAUDE_VIEWERS = ("claude-1440", "claude-390")
EARLY_VIEWERS = EARLY_CLAUDE_VIEWERS + ("codex",)
EARLY_REFERENCE_VIEWPORTS = ("1440x900", "390x844")
#: The gate's budget: both early pages show their 404 and the absent shell.
EARLY_VIEWER_GATE_SECONDS = 60.0
EARLY_VIEWER_MIN_STIMULI = 3
_EARLY_TOKEN_RE = re.compile(SUSTAINED_TOKEN_PATTERN)


def _early_viewer_missing(viewer: str, expected: dict, final_messages) -> list:
    """The committed messages a viewer's final set lacks. A Claude message
    matches only on one element carrying its UUID AND its expected text (a
    rail title, an outline label or an empty card cannot match); a Codex
    stimulus matches when its token is in a reader element's text."""
    pairs = [(str(pair[0]), str(pair[1] or "")) for pair in final_messages or ()
             if isinstance(pair, (list, tuple)) and len(pair) == 2]
    if viewer == "codex":
        shown = set()
        for _uuid, text in pairs:
            shown.update(_EARLY_TOKEN_RE.findall(text))
        return [token for token in expected.get("codex") or () if token not in shown]
    texts: dict = {}
    for uuid, text in pairs:
        texts.setdefault(uuid, []).append(text)

    def shows(uuid: str, needle: str, text: str) -> bool:
        # A user message's needle is its bare token, which the assistant's
        # `ack <token>` also contains: a user element showing that text does
        # not show the prompt.
        if uuid.endswith("-u") and f"ack {needle}" in text:
            return False
        return needle in text

    return [uuid for uuid, needle in expected.get("claude") or ()
            if not any(shows(uuid, needle, text) for text in texts.get(uuid, ()))]


def _early_viewer_verdict(receipt: dict) -> dict:
    """#1154 §6.5: the early-viewer diagnostic's verdict, a pure function of
    the receipt. ``valid`` needs a complete observation; ``reproduced`` is
    None on an invalid run and otherwise true when either early Claude
    viewer's final set misses a committed message; ``passed`` is a valid run
    whose three final sets hold every committed message. Every count is the
    run's own."""
    problems: list = []
    observer = receipt.get("observer") or {}
    if observer.get("exitCode") != 0:
        problems.append(f"the observer exited {observer.get('exitCode')}")
    if observer.get("errors"):
        problems.append(f"the observer wrote {len(observer['errors'])} "
                        "unparseable line(s)")
    if not observer.get("done"):
        problems.append("the observer never reported observerDone")
    gate = receipt.get("gate") or {}
    if not gate.get("met"):
        problems.append("the early-viewer gate was not met within "
                        f"{EARLY_VIEWER_GATE_SECONDS:.0f} s")
    providers = receipt.get("providers") or {}
    for provider in ("claude", "codex"):
        counts = providers.get(provider) or {}
        appended, committed = counts.get("appended", 0), counts.get("committed", 0)
        if committed < EARLY_VIEWER_MIN_STIMULI:
            problems.append(f"{provider} committed {committed} stimuli "
                            f"(at least {EARLY_VIEWER_MIN_STIMULI} needed)")
        if committed != appended:
            problems.append(f"{provider} committed {committed} of {appended} "
                            "appended stimuli after the drain")
    expected = receipt.get("expected") or {}
    claude_committed = (providers.get("claude") or {}).get("committed", 0)
    if len(expected.get("claude") or ()) != 2 * claude_committed:
        problems.append(f"the store holds {len(expected.get('claude') or ())} "
                        f"committed Claude messages for {claude_committed} "
                        "committed stimuli (two each expected)")
    if receipt.get("codexDetailStatus") != 200:
        problems.append("the Codex reader's detail answered "
                        f"{receipt.get('codexDetailStatus')}, not 200")
    viewers_in = receipt.get("viewers") or {}
    viewers: dict = {}
    for name in EARLY_VIEWERS:
        viewer = viewers_in.get(name)
        if not isinstance(viewer, dict):
            problems.append(f"no viewerFinal for {name}")
            continue
        outcome = viewer.get("outcome")
        allowed = (("traversed",) if name == "codex"
                   else ("traversed", "absentVerified"))
        if outcome not in allowed:
            problems.append(f"{name} outcome is {outcome}")
        if viewer.get("documentStable") is not True:
            problems.append(f"{name} changed document (or was not checked)")
        if viewer.get("routeChanges"):
            problems.append(f"{name} recorded {len(viewer['routeChanges'])} "
                            "route or selection change(s)")
        repair = viewer.get("walkRepair") or {}
        if repair.get("repaired"):
            problems.append(f"{name}'s walk was repaired by a traversal-time "
                            "response or a before= request")
        missing = _early_viewer_missing(name, expected, viewer.get("finalMessages"))
        viewers[name] = {"outcome": outcome,
                         "finalCount": len(viewer.get("finalMessages") or ()),
                         "finalMissing": missing}
    references = {ref.get("viewport"): ref for ref in observer.get("references") or ()
                  if isinstance(ref, dict)}
    for viewport in EARLY_REFERENCE_VIEWPORTS:
        if not (references.get(viewport) or {}).get("verified"):
            problems.append(f"the {viewport} reference capture is not verified")
    valid = not problems
    reproduced = (any(viewers[name]["finalMissing"] for name in EARLY_CLAUDE_VIEWERS)
                  if valid else None)
    passed = valid and not any(viewers[name]["finalMissing"] for name in EARLY_VIEWERS)
    return {"valid": valid, "reproduced": reproduced, "passed": passed,
            "problems": problems, "viewers": viewers}


#: The observer's screenshot directory (diagnostic mode only); an
#: environment variable, so the observer's argv keeps its one new element.
EARLY_VIEWER_SHOTS_ENV = "CCTALLY_EARLY_VIEWER_SHOTS"
#: The parent's wait for the observer's own 60 s gate verdicts to arrive.
EARLY_VIEWER_GATE_GRACE_SECONDS = 15.0
#: The final traversals and the reference captures, after the drain.
EARLY_VIEWER_FINALIZE_SECONDS = 600.0


def _await_early_viewer_gate(browser_events: list, observer) -> dict:
    """Wait for one ``viewerGate`` per early Claude viewer. The observer
    bounds each page's gate at EARLY_VIEWER_GATE_SECONDS from navigation;
    the parent allows a short grace for the events to arrive. The gate's
    release is the measurement clock's start."""
    started = time.monotonic()
    gates: dict = {}
    while True:
        for event in list(browser_events):
            if (event.get("kind") == "viewerGate"
                    and event.get("viewer") in EARLY_CLAUDE_VIEWERS):
                gates.setdefault(event["viewer"], event)
        waited = time.monotonic() - started
        if (len(gates) == len(EARLY_CLAUDE_VIEWERS) or observer.poll() is not None
                or waited > EARLY_VIEWER_GATE_SECONDS + EARLY_VIEWER_GATE_GRACE_SECONDS):
            break
        time.sleep(0.05)
    met = (len(gates) == len(EARLY_CLAUDE_VIEWERS)
           and all(gate.get("ok") is True for gate in gates.values()))
    return {"met": met, "waitedSeconds": round(waited, 3),
            "releasedAtMs": time.time() * 1000,
            "viewers": {name: {key: gate.get(key) for key in (
                "ok", "documentId", "status", "seconds", "t")}
                for name, gate in gates.items()}}


def _finalize_early_viewers(stimuli: list, committed_messages: dict,
                            browser_events: list, observer, tell) -> dict:
    """After the drain: send ``finalize`` with the last committed Claude
    message UUID and wait for ``observerDone`` (or the observer's exit)."""
    last = ""
    for stimulus in reversed(stimuli):
        if stimulus["provider"] != "claude":
            continue
        for suffix in ("-a", "-u"):
            if f"{stimulus['token']}{suffix}" in committed_messages:
                last = f"{stimulus['token']}{suffix}"
                break
        if last:
            break
    sent = time.time() * 1000
    tell({"finalize": {"lastClaudeUuid": last}})
    deadline = time.monotonic() + EARLY_VIEWER_FINALIZE_SECONDS
    while not any(event.get("kind") == "observerDone"
                  for event in list(browser_events)):
        if observer.poll() is not None or time.monotonic() > deadline:
            break
        time.sleep(0.1)
    return {"lastClaudeUuid": last, "finalizeSentMs": sent,
            "finalizeSeconds": round((time.time() * 1000 - sent) / 1000, 3)}


def _early_viewer_receipt(raw: dict, providers: dict) -> dict:
    """The verdict's input, from one diagnostic run's raw receipt: the gate,
    the observer's completion, the store's committed message set and each
    viewer's final traversal, plus its arrival history (uuid, or Codex
    token, to first-seen seconds after the gate's release)."""
    early = raw.get("earlyViewer") or {}
    events = list(raw.get("browserEvents") or ())
    committed_tokens = set()
    for poll in raw.get("commitPolls") or ():
        committed_tokens.update(poll.get("tokens") or ())
    messages = early.get("commitMessages") or {}
    expected_claude = []
    for stimulus in raw.get("stimuli") or ():
        if stimulus["provider"] != "claude":
            continue
        token = stimulus["token"]
        for suffix, needle in (("-u", token), ("-a", f"ack {token}")):
            if f"{token}{suffix}" in messages:
                expected_claude.append([f"{token}{suffix}", needle])
    expected_codex = [stimulus["token"] for stimulus in raw.get("stimuli") or ()
                      if stimulus["provider"] == "codex"
                      and stimulus["token"] in committed_tokens]
    expected = {"claude": expected_claude, "codex": expected_codex}
    needles = dict((uuid, needle) for uuid, needle in expected_claude)
    start = raw.get("windowStartMs") or 0
    arrivals: dict = {name: {} for name in EARLY_VIEWERS}
    for event in events:
        if event.get("kind") != "readerEvidence" or event.get("viewer") not in arrivals:
            continue
        seen = arrivals[event["viewer"]]
        at = round((float(event.get("t") or 0) - start) / 1000, 3)
        for pair in event.get("pairs") or ():
            uuid, text = str(pair[0]), str(pair[1] or "")
            if event["viewer"] == "codex":
                for token in _EARLY_TOKEN_RE.findall(text):
                    seen.setdefault(token, at)
            elif uuid in needles and needles[uuid] in text:
                seen.setdefault(uuid, at)
    finals = {event.get("viewer"): event for event in events
              if event.get("kind") == "viewerFinal"}
    done = next((event for event in events if event.get("kind") == "observerDone"),
                None)
    viewers = {}
    for name in EARLY_VIEWERS:
        final = finals.get(name)
        if final is None:
            continue
        viewers[name] = {
            "outcome": final.get("outcome"),
            "finalMessages": final.get("finalMessages") or [],
            "walkRepair": final.get("walkRepair") or {},
            "documentStable": final.get("documentStable"),
            "routeChanges": final.get("routeChanges") or [],
            "readerArrivals": arrivals[name],
            "screenshot": final.get("screenshot"),
            "error": final.get("error")}
    codex_final = finals.get("codex") or {}
    return {
        "observer": {"exitCode": early.get("observerExitCode"),
                     "errors": raw.get("observerErrors") or [],
                     "done": done is not None,
                     "references": (done or {}).get("references") or []},
        "gate": early.get("gate") or {"met": False},
        "providers": providers,
        "codexDetailStatus": codex_final.get("detailStatus"),
        "expected": expected,
        "lastClaudeUuid": early.get("lastClaudeUuid"),
        "viewers": viewers}


def run_early_viewer_diagnostic(args) -> dict:
    """#862 review F9, diagnostic only (never a certification): on a new
    small fixture, the sustained appends run for ``--diagnostic-seconds``
    with the Claude conversation viewer opened BEFORE its transcript exists,
    against ``--checkout`` (any commit's tree). It reports, per provider,
    how many stimuli were appended, durably committed (the poller) and
    displayed by the viewer, so a viewer that stops following a new
    conversation shows as committed tokens it never displayed.

    #1154 §6.5: the per-message instrument. Two early Claude viewers
    (1440x900 and a 390x844 touch page) are gated on their absent shell
    before the first append; after the drain each viewer's reader is walked
    and its final (uuid, text) set compared with the store's committed
    messages, beside verified post-commit references. The verdict
    (`_early_viewer_verdict`) is ``valid``/``reproduced``/``passed``; the
    page-wide token counts under ``providers`` keep their old meaning."""
    root_dir = pathlib.Path(args.root).expanduser().resolve()
    root_dir.mkdir(parents=True, exist_ok=False)
    proof_args = argparse.Namespace(**vars(args))
    proof_args.output = root_dir / "early-viewer.json"
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    # The checkout's own builder: an older binary refuses stores written by a
    # newer pricing table (the conversation cost fingerprint).
    _source, root, fingerprint = _prepare_small_fixture(
        proof_args, builder=checkout / "bin" / "build-bench-fixtures.py")
    env = _fixture_env(root, production_shaped=True)
    binary = checkout / "bin" / "cctally"
    # The same offline config and isolated frontier hooks every other
    # sustained leg sets up; without them the leg cannot publish Codex
    # activity evidence and the diagnostic fails on its own (#862 I8ac).
    _set_offline_config(env, binary)
    _prepare_isolated_frontier_hooks(binary, root)
    namespace = _load_candidate_namespace(checkout, env)
    shots = root_dir / "shots"
    shots.mkdir()
    receipt = _measure_sustained_regime(
        root, binary, env, namespace, args.sync_interval,
        seconds=args.diagnostic_seconds, early_claude_viewer=True,
        diagnostic=True, shots_dir=shots)
    raw = receipt["raw"]
    displayed = {"claude": set(), "codex": set()}
    for event in raw["browserEvents"]:
        kind = event.get("kind")
        if kind in ("claudeTokens", "codexTokens"):
            displayed[kind[:-6]].update(event.get("tokens") or ())
    committed = set()
    for poll in raw["commitPolls"]:
        committed.update(poll.get("tokens") or ())
    providers = {}
    for provider in ("claude", "codex"):
        tokens = [s["token"] for s in raw["stimuli"] if s["provider"] == provider]
        providers[provider] = {
            "appended": len(tokens),
            "committed": sum(token in committed for token in tokens),
            "displayed": sum(token in displayed[provider] for token in tokens),
            "committedNotDisplayed": sum(
                token in committed and token not in displayed[provider]
                for token in tokens)}
    observation = _early_viewer_receipt(raw, providers)
    verdict = _early_viewer_verdict(observation)
    viewers = {name: {**viewer,
                      "finalMissing": verdict["viewers"][name]["finalMissing"]}
               for name, viewer in observation["viewers"].items()}
    result = {"schemaVersion": 1, "kind": "earlyViewerDiagnostic",
              "checkout": str(checkout), "fixtureSourceFingerprint": fingerprint,
              "diagnosticSeconds": args.diagnostic_seconds,
              "providers": providers,
              "viewerOpened": [e for e in raw["browserEvents"]
                               if e.get("kind") in ("claudeViewerOpened",
                                                    "codexViewerOpened")],
              "observerErrors": raw.get("observerErrors"),
              # The F9 symptom (#1154 §6.5): on a valid run, an early-opened
              # Claude viewer's final set misses a committed message; None
              # when the observation is invalid.
              "reproduced": verdict["reproduced"],
              "valid": verdict["valid"], "passed": verdict["passed"],
              "problems": verdict["problems"],
              "gate": observation["gate"],
              "observer": observation["observer"],
              "references": observation["observer"]["references"],
              "expected": observation["expected"],
              "lastClaudeUuid": observation["lastClaudeUuid"],
              "codexDetailStatus": observation["codexDetailStatus"],
              "viewers": viewers,
              "receipt": receipt}
    proof_args.output.write_text(json.dumps(
        result, indent=1, sort_keys=True, default=str, allow_nan=False) + "\n")
    return result


def run_tui_leg(args) -> dict:
    """#862 §9.1 / §9.2: the real TUI against an existing corpus root (the
    #786 current-size corpus, or the full-size pipeline's probe root), on
    an APFS clone of it under --root so the corpus itself never changes
    (#857 rule: nothing retained is moved or overwritten). The receipt is
    `<--root>/tui-leg.json`; the verdict is `_tui_protocol_problems`."""
    corpus = pathlib.Path(args.tui_leg).expanduser().resolve()
    for part in ("data", "claude"):
        if not (corpus / part).is_dir():
            raise ValueError(f"the TUI corpus root has no {part}/: {corpus}")
    out_dir = pathlib.Path(args.root).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=False)
    root = out_dir / "corpus-clone"
    _clone_tree(corpus, root)
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    binary = checkout / "bin" / "cctally"
    env = _fixture_env(root, production_shaped=True)
    started = time.time()
    receipt = _run_tui_protocol(root, binary, env,
                                settle_seconds=args.tui_settle_seconds)
    problems = _tui_protocol_problems(receipt)
    result = {"schemaVersion": 1, "kind": "tuiLeg", "corpusRoot": str(corpus),
              "cloneRoot": str(root), "checkout": str(checkout),
              "durationSeconds": time.time() - started,
              "verified": not problems, "problems": problems,
              "receipt": receipt}
    (out_dir / "tui-leg.json").write_text(json.dumps(
        result, indent=1, sort_keys=True, default=str, allow_nan=False) + "\n")
    return result


def _measure_frontier_regime(name: str, receipt: dict, root: pathlib.Path,
                             binary: pathlib.Path, env: dict[str, str],
                             namespace: dict, sync_interval: float = 5.0) -> dict:
    frontier = namespace["_load_sibling"]("_lib_ingest_frontier")
    source = sorted((root / "claude" / "projects").rglob("*.jsonl"))[0]
    frontier.record_activity(root / "data", "claude", source)
    _sync_provider(binary, env, "claude")
    state = frontier.DashboardIngestFrontier(root / "data")
    with contextlib.closing(sqlite3.connect(root / "data" / "cache.db")) as conn:
        roots = (source.parent,)
        cutoff = state.capture_cutoff()
        seeded = state.seed_provider(
            "claude", conn, roots=roots, trusted=True, cutoff=cutoff)
        fresh = state.plan_provider("claude", conn, roots=roots)
        if name == "missingHook":
            rejected = not state.seed_provider(
                "claude", conn, roots=roots, trusted=False, cutoff=cutoff)
            stale = state.plan_provider("claude", conn, roots=roots)
        else:
            marker = frontier.activity_marker_path(root / "data")
            with marker.open("ab") as handle:
                handle.write(b"not-json\n")
            stale = state.plan_provider("claude", conn, roots=roots)
            rejected = stale.mode == "full"
    with _live_regime_dashboard(root, binary, env, sync_interval) as live:
        initial, _latency = _live_debug(live.port)
        before = _debug_entry_counts(initial, ("claude",))
        initial_tick = int((initial.get("tick") or {}).get("tick_seq", 0))
        initial_ids = _published_provider_ids(initial, ("claude",))
        started = time.perf_counter()
        # Deliberately do not emit a hook ticket. The dashboard must discover
        # this source change through its live fallback and publish a new tree.
        _append_provider_event(root, "claude", f"{name}-{secrets.token_hex(8)}")
        deltas, latency, observations = _await_published_mutations(
            live.port, ("claude",), before, initial_tick, initial_ids,
            started, name)
    return {
        "frontierExpirySeconds": (receipt.get("frontierPolicy") or {}).get(
            "expirySeconds"),
        "invalidHookRejected": bool(rejected),
        "fallbackRefreshCount": int(stale.mode == "full"),
        "trustedFreshFrontierCount": int(seeded and fresh.mode == "caught_up"),
        "untrustedStaleFrontierCount": int(stale.mode == "full"),
        "observedMutationCount": deltas["claude"],
        "mutationToRenderMs": latency,
        "runtimeObservationCount": 3 + observations + deltas["claude"],
    }


def _restore_frontier_complete_store(binary: pathlib.Path, env: dict[str, str]) -> None:
    """Remove the broad soak's temporary Claude file before frontier seeding.

    The broad preamble copies one JSONL to ``soak-added`` and then removes it.
    A normal sync keeps that shared-session cursor as an orphan and withdraws
    the walk-complete sentinel, so a trusted frontier cannot be seeded. This
    rebuild is setup outside the frontier measurement interval.
    """
    command = [str(binary), "cache-sync", "--source", "claude", "--rebuild"]
    result = _launch_run(
        command, env=env, capture_output=True, text=True, errors="replace",
    )
    if result.returncode != 0:
        raise RuntimeError(
            "frontier preparation Claude rebuild failed: " + result.stderr[-2000:])


#: The regimes that run the 20 s preliminary soak before they measure, and so
#: settle the Codex prune debt its stress deletion leaves (`codexPruneSettle`).
#: `idle` and `sustained` measure directly and never settle.
PRUNE_SETTLE_REGIMES = frozenset({
    "claudeActive", "codexActive", "bothActive", "missingHook",
    "ineffectiveHook", "mutationRace", "pricingSkew", "degradedConversation",
    "requestOverload",
})
#: How long settlement polls for residual debt after its commands (setup,
#: never measured). The commands themselves are bounded by the job deadline.
PRUNE_SETTLE_POLL_SECONDS = 60.0
#: Each settle launch's own bound outside a job, where no watchdog stops a
#: stuck sync (a rehearsal without --job-deadline, a --small-pipeline
#: trial). Inside a job its deadline bounds the launches instead.
PRUNE_SETTLE_COMMAND_TIMEOUT_SECONDS = 1800.0
#: The cache migration that creates `codex_prune_debt` (#968).
PRUNE_DEBT_MIGRATION = "049_codex_rollout_containers"
_PRUNE_SETTLE_KEYS = frozenset({
    "initialDebt", "sync", "debtAfterSync", "drain", "finalDebt",
    "commandSeconds", "pollSeconds", "seconds"})
_PRUNE_SETTLE_SKIP = {"skipped": "noDebtTable"}
_PRUNE_DRAIN_SKIP = {"skipped": "noDebtAfterSync"}


def _candidate_predates_prune_debt(checkout: pathlib.Path) -> bool:
    """True only when the candidate checkout's own cache-migration registry
    (its ``bin/_cctally_db.py``, read as text, never this tree's module)
    declares migrations but not `PRUNE_DEBT_MIGRATION`. An unreadable file
    or one that declares no cache migration demonstrates nothing and raises."""
    source = pathlib.Path(checkout) / "bin" / "_cctally_db.py"
    try:
        text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(
            f"the candidate's cache-migration registry {source} is "
            f"unreadable: {exc}") from exc
    declared = re.findall(
        r'^@cache_migration\(\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not declared:
        raise RuntimeError(
            f"the candidate's {source} declares no cache migration")
    return PRUNE_DEBT_MIGRATION not in declared


def _codex_prune_debt_count(data_dir: pathlib.Path, name: str) -> "int | None":
    """Rows in ``cache.db``'s ``codex_prune_debt``, read-only. ``None`` only
    when the store opens and holds no such table. A missing store or an
    unreadable count (including a table that disappears between the
    catalogue read and the count) raises, naming the regime."""
    store = pathlib.Path(data_dir) / "cache.db"
    if not store.is_file():
        raise RuntimeError(
            f"{name}: Codex prune debt is unreadable: {store} is missing")
    try:
        with contextlib.closing(sqlite3.connect(
                f"file:{urllib.parse.quote(str(store))}?mode=ro",
                uri=True)) as conn:
            present = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='codex_prune_debt'").fetchone()
            if present is None:
                return None
            row = conn.execute(
                "SELECT COUNT(*) FROM codex_prune_debt").fetchone()
    except sqlite3.Error as exc:
        raise RuntimeError(
            f"{name}: Codex prune debt is unreadable in {store}: "
            f"codex_prune_debt: {exc}") from exc
    count = row[0] if row else None
    if type(count) is not int or count < 0:
        raise RuntimeError(
            f"{name}: Codex prune debt is unreadable in {store}: "
            f"codex_prune_debt count {count!r}")
    return count


def _require_prune_debt_count(data_dir: pathlib.Path, name: str,
                              when: str) -> int:
    """The debt count once the table is known to exist: a table that
    disappeared refuses the regime."""
    count = _codex_prune_debt_count(data_dir, name)
    if count is None:
        raise RuntimeError(
            f"{name}: the codex_prune_debt table disappeared {when}")
    return count


def _refuse_absent_prune_debt_table(checkout: pathlib.Path, name: str) -> None:
    """A store without `codex_prune_debt` is admissible only when the
    candidate's own registry demonstrably predates migration 049."""
    if not _candidate_predates_prune_debt(checkout):
        raise RuntimeError(
            f"{name}: cache.db has no codex_prune_debt table, but the "
            f"candidate registers cache migration {PRUNE_DEBT_MIGRATION}")


def _settle_codex_prune_debt(binary: pathlib.Path, env: dict[str, str],
                             data_dir: pathlib.Path, name: str, *,
                             wait_seconds: float = PRUNE_SETTLE_POLL_SECONDS
                             ) -> dict:
    """Settle the Codex prune debt a regime's preliminary soak leaves behind.

    The preliminary soak copies a Codex stress source and deletes it again.
    The candidate's walk never deletes that orphan: it records it in
    ``codex_prune_debt`` and requests the detached ``_codex-prune-drain``,
    whose spawn is throttled to once per 600 s, so an earlier attempt in the
    clone's life can block it. While the debt is pending the dashboard's
    frontier answers ``debt_hold`` and new Codex activity is not ingested,
    so the active regimes' Codex mutation never reaches a published tick
    (#888 S1 rehearsal; bothActive bypasses the 12 s early exit, so its
    observation deadline is ``max(30, sync_interval * 8 + 5)`` s, 45 s by
    default, against the 10 s freshness ceiling).

    Setup outside the measurement interval: one foreground ``cache-sync
    --source codex`` (an explicit sync records any orphan no dashboard has
    walked yet and drains the debt inline, ``maintenance="caller"``), then
    ``_codex-prune-drain`` only if debt remains (the worker exits 0 even
    when busy, so its exit decides nothing), then a read-only poll of up to
    `wait_seconds` until the debt is positively read as zero. Both launches
    go through `_launch_run`, so inside a job they are registered children
    its deadline stops; outside one each is bounded by
    `PRUNE_SETTLE_COMMAND_TIMEOUT_SECONDS`, and a hung one refuses the
    regime. A failed sync, remaining or unreadable debt, a
    missing store or a table that disappears refuses the regime; a table
    absent from the start is skipped only for a candidate whose registry
    predates migration 049.
    """
    started = time.monotonic()
    initial = _codex_prune_debt_count(data_dir, name)
    if initial is None:
        _refuse_absent_prune_debt_table(pathlib.Path(binary).parent.parent,
                                        name)
        return dict(_PRUNE_SETTLE_SKIP)

    def command(*argv):
        began = time.monotonic()
        timeout = (None if _active_job() is not None
                   else PRUNE_SETTLE_COMMAND_TIMEOUT_SECONDS)
        try:
            done = _launch_run([str(binary), *argv], env=env,
                               capture_output=True, text=True,
                               errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"{name}: the pre-measurement {argv[0]} did not finish "
                f"within {timeout:g} s") from exc
        return done, {"exitCode": done.returncode,
                      "seconds": round(time.monotonic() - began, 3)}

    commands_started = time.monotonic()
    sync, sync_record = command("cache-sync", "--source", "codex")
    if sync.returncode != 0:
        raise RuntimeError(
            f"{name}: pre-measurement Codex sync failed (exit "
            f"{sync.returncode}): " + (sync.stderr or "")[-2000:])
    after_sync = _require_prune_debt_count(
        data_dir, name, "after the pre-measurement Codex sync")
    if after_sync:
        _drain, drain_record = command("_codex-prune-drain")
    else:
        # The sync's inline drain left nothing: a worker run is redundant.
        drain_record = dict(_PRUNE_DRAIN_SKIP)
    command_seconds = time.monotonic() - commands_started
    poll_started = time.monotonic()
    deadline = poll_started + wait_seconds
    while True:
        remaining = _require_prune_debt_count(
            data_dir, name, "while its debt settled")
        if remaining == 0:
            break
        left = deadline - time.monotonic()
        if left <= 0:
            raise RuntimeError(
                f"{name}: inherited Codex prune debt was not settled before "
                f"measurement: {remaining} codex_prune_debt row(s) remain "
                f"{wait_seconds:g} s after the settle commands (sync exit 0, "
                f"{after_sync} row(s) after the sync, drain {drain_record})")
        _job_sleep(min(0.5, left))
    finished = time.monotonic()
    return {"initialDebt": initial, "sync": sync_record,
            "debtAfterSync": after_sync, "drain": drain_record,
            "finalDebt": remaining,
            "commandSeconds": round(command_seconds, 3),
            "pollSeconds": round(finished - poll_started, 3),
            "seconds": round(finished - started, 3)}


def _admit_codex_prune_debt(data_dir: pathlib.Path, checkout: pathlib.Path,
                            name: str) -> None:
    """Immediately before a Codex regime's first stimulus, once its live
    dashboard runs: refuse remaining or unreadable prune debt. Its startup
    walk can discover an orphan settlement never saw, and pending debt makes
    the frontier hold the Codex mutation (``debt_hold``)."""
    count = _codex_prune_debt_count(data_dir, name)
    if count is None:
        _refuse_absent_prune_debt_table(checkout, name)
        return
    if count:
        raise RuntimeError(
            f"{name} admission refused: {count} codex_prune_debt row(s) "
            "pending after the live dashboard started; the frontier would "
            "hold the Codex mutation (debt_hold)")


def _prune_settle_problems(settle) -> list[str]:
    """What is wrong with a recorded `codexPruneSettle`: its counts, its
    finite nonnegative durations, its command outcomes and a final debt
    positively read as zero. The table skip is accepted here; whether the
    candidate may skip is the measurement document's check."""
    if settle == _PRUNE_SETTLE_SKIP:
        return []
    if not isinstance(settle, dict) or set(settle) != _PRUNE_SETTLE_KEYS:
        return ["the record is not a settlement record"]
    problems = []

    def count(field):
        value = settle[field]
        if type(value) is not int or value < 0:
            problems.append(f"{field} {value!r} is not a debt count")
            return None
        return value

    def duration(record, field, label):
        try:
            return float(_evidence_number(record, field, 0))
        except (TypeError, ValueError):
            problems.append(f"{label} {record.get(field)!r} is not a finite "
                            "nonnegative duration")
            return None

    def outcome(record, label):
        if (not isinstance(record, dict)
                or set(record) != {"exitCode", "seconds"}
                or type(record["exitCode"]) is not int):
            problems.append(f"{label} record {record!r} is malformed")
            return None
        duration(record, "seconds", f"{label} seconds")
        return record["exitCode"]

    count("initialDebt")
    after = count("debtAfterSync")
    if type(settle["finalDebt"]) is not int or settle["finalDebt"] != 0:
        problems.append(f"finalDebt {settle['finalDebt']!r} is not a "
                        "positively observed zero")
    sync_exit = outcome(settle["sync"], "sync")
    if sync_exit not in (None, 0):
        problems.append(f"sync exited {sync_exit}, so no settlement ran")
    drain = settle["drain"]
    if drain == _PRUNE_DRAIN_SKIP:
        if after:
            problems.append(f"drain was skipped while {after} row(s) "
                            "remained after the sync")
    elif outcome(drain, "drain") is not None and after == 0:
        problems.append("drain ran although no debt remained after the sync; "
                        "a redundant drain is recorded as skipped")
    spans = [duration(settle, field, field)
             for field in ("commandSeconds", "pollSeconds", "seconds")]
    if None not in spans and spans[0] + spans[1] > spans[2] + 0.002:
        problems.append("commandSeconds and pollSeconds exceed the total "
                        "seconds")
    return problems


def _measure_mutation_race(root: pathlib.Path, binary: pathlib.Path,
                           env: dict[str, str], sync_interval: float = 5.0) -> dict:
    providers = ("claude", "codex")
    with _live_regime_dashboard(root, binary, env, sync_interval) as live:
        initial, _latency = _live_debug(live.port)
        before = _debug_entry_counts(initial, providers)
        initial_tick = int((initial.get("tick") or {}).get("tick_seq", 0))
        initial_ids = _published_provider_ids(initial, providers)
        _admit_codex_prune_debt(root / "data", binary.parent.parent,
                                "mutationRace")
        marker = secrets.token_hex(8)
        started = time.perf_counter()
        _append_provider_event(root, "claude", f"race-claude-{marker}")
        first = _launch(
            [str(binary), "cache-sync", "--source", "all"], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        _append_provider_event(root, "codex", f"race-codex-{marker}")
        _stdout, stderr = first.communicate()
        if first.returncode != 0:
            raise RuntimeError(f"racing cache sync failed: {stderr[-2000:]}")
        _sync_provider(binary, env, "all")
        deltas, latency, observations = _await_published_mutations(
            live.port, providers, before, initial_tick, initial_ids, started,
            "mutationRace")
    observed = 2
    rendered = sum(deltas.values())
    return {
        "observedMutationCount": observed,
        "renderedMutationCount": rendered,
        "lostUpdateCount": max(0, observed - rendered),
        "mutationToRenderMs": latency,
        "runtimeObservationCount": observed + rendered + observations,
    }


def _measure_pricing_skew(root: pathlib.Path, namespace: dict) -> dict:
    cache = namespace["_load_sibling"]("_cctally_cache")
    with contextlib.closing(cache.open_conversations_db()) as conn:
        rows = conn.execute(
            "SELECT session_id,cost_usd FROM conversation_sessions "
            "WHERE cost_usd IS NOT NULL ORDER BY session_id LIMIT 2"
        ).fetchall()
        if not rows:
            raise RuntimeError("production clone has no priced conversations")
        expected = {str(row[0]): float(row[1]) for row in rows}
        for session_id, cost in expected.items():
            conn.execute(
                "UPDATE conversation_sessions SET cost_usd=? WHERE session_id=?",
                (cost + 1.0, session_id))
        conn.execute(
            "INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
            (cache.CONVERSATION_ROLLUP_PRICING_FP_KEY, "1900-01-01"))
        conn.execute(
            "INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
            ("conversation_sessions_backfill_pending", "1"))
        conn.commit()
        started = time.perf_counter()
        cache.sync_claude_conversations(conn)
        duration = (time.perf_counter() - started) * 1000
        actual = dict(conn.execute(
            "SELECT session_id,cost_usd FROM conversation_sessions WHERE "
            f"session_id IN ({','.join('?' for _ in expected)})",
            tuple(expected),
        ))
    errors = [abs(float(actual[key]) - value) for key, value in expected.items()]
    recalculated = sum(error <= 1e-9 for error in errors)
    return {
        "priceMismatchCount": len(expected),
        "recalculatedCount": recalculated,
        "maxCostErrorUsd": max(errors, default=float("inf")),
        "runtimeObservationCount": len(expected) * 2,
        "recalculationDurationMs": duration,
    }


def _measure_degraded_conversation(
    root: pathlib.Path, binary: pathlib.Path, env: dict[str, str],
    sync_interval: float,
) -> dict:
    lock_path = root / "data" / "conversations.db.maintenance.lock"
    lock_path.touch(exist_ok=True)
    degraded = 0
    leaks = 0
    latencies = []
    recovered = 0
    observations = 0
    route = "/api/conversations?limit=25"
    with _live_regime_dashboard(root, binary, env, sync_interval) as live:
        with lock_path.open("r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                status, raw, latency = _request(live.port, route)
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
        observations += 1
        latencies.append(latency)
        try:
            body = _strict_json(raw)
        except (ValueError, json.JSONDecodeError):
            body = {}
        degraded = int(
            status == 200 and body.get("status") == "degraded"
            and body.get("degraded_reason") == "maintenance")
        rendered = raw.decode("utf-8", errors="replace").lower()
        leaks += int(any(token in rendered for token in (
            "select", "sqlite", str(root).lower())))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status, raw, latency = _request(live.port, route)
            observations += 1
            latencies.append(latency)
            if status == 200:
                try:
                    body = _strict_json(raw)
                except (ValueError, json.JSONDecodeError):
                    body = {}
                if body.get("status") != "degraded":
                    recovered = 1
                    break
            time.sleep(0.05)
    return {
        "degradedCount": degraded, "recoveredCount": recovered,
        "unavailableContentLeaks": leaks,
        "conversationPublishP95Ms": percentile(latencies, 0.95),
        "runtimeObservationCount": observations,
    }


def _measure_request_overload(
    root: pathlib.Path, binary: pathlib.Path, env: dict[str, str],
    sync_interval: float,
) -> dict:
    launched = threading.Barrier(81)
    observations: list[tuple[int, bytes, float]] = []
    latencies = []
    concurrency = {"active": 0, "peak": 0}
    concurrency_lock = threading.Lock()
    observation_lock = threading.Lock()

    with _live_regime_dashboard(root, binary, env, sync_interval) as live:
        def request():
            with concurrency_lock:
                concurrency["active"] += 1
                concurrency["peak"] = max(
                    concurrency["peak"], concurrency["active"])
            try:
                launched.wait(20)
                result = _request(live.port, DIAGNOSIS_PATH)
                with observation_lock:
                    observations.append(result)
                    latencies.append(float(result[2]))
            finally:
                with concurrency_lock:
                    concurrency["active"] -= 1

        process_samples = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=80) as executor:
            futures = [executor.submit(request) for _ in range(80)]
            launched.wait(20)
            process_samples.append(_process_sample(live.proc.pid))
            deadline = time.monotonic() + 30
            while any(not future.done() for future in futures):
                if time.monotonic() >= deadline:
                    raise RuntimeError("HTTP overload burst did not finish")
                process_samples.append(_process_sample(live.proc.pid))
                time.sleep(0.02)
            for future in futures:
                future.result(timeout=1)
        transient, recovery_latencies = _wait_for_diagnosis(
            live.port, timeout=60)
        latencies.extend(recovery_latencies)
        recovered = 1
        process_samples.append(_process_sample(live.proc.pid))
    overload = 0
    unexpected = 0
    for status, raw, _latency in observations:
        try:
            body = _strict_json(raw)
        except (ValueError, json.JSONDecodeError):
            body = {}
        if status == 503 and body.get("code") == "diagnosis_overloaded":
            overload += 1
        elif status != 200:
            unexpected += 1
    return {
        "requestCount": len(observations),
        "maxConcurrentRequests": concurrency["peak"],
        "overloadCount": overload,
        "recoveredCount": recovered,
        "unexpectedErrorCount": unexpected,
        "peakRequestThreads": max(
            (int(row.get("threadCount", 0)) for row in process_samples),
            default=0),
        "peakRssBytes": max(
            (int(row.get("rssBytes", 0)) for row in process_samples), default=0),
        "apiP95Ms": percentile(latencies, 0.95),
        "runtimeObservationCount": (
            len(observations) + len(process_samples) + recovered + transient),
    }


def _idle_reclaim_is_dormant(data_dir: pathlib.Path) -> bool:
    """Whether durable reclaim is intentionally not running.

    A #901 record is dormant exactly when its episode is not eligible: the
    product reclaims at most once a minute and only above 2 GiB and 20% free,
    so retained slack below that is the steady state, not a pending tail. A
    legacy record keeps the pre-#901 rule: positive, progress-making,
    deadline-limited, and below the old escalation threshold. Malformed,
    locked and pending states fail closed.
    """
    path = data_dir / "conversations.db"
    try:
        uri = f"file:{urllib.parse.quote(str(path))}?mode=ro"
        with contextlib.closing(
            sqlite3.connect(uri, uri=True, timeout=0.1)
        ) as conn:
            state = _read_reclaim_record(conn)
    except (sqlite3.Error, ValueError):
        return False
    if state is None:
        return True
    try:
        pending, backlog = _reclaim_record_pending(state)
    except ValueError:
        return False
    if state.get("policy_version") is not None:
        return not pending
    return (
        0 < backlog < LEGACY_RECLAIM_ESCALATION_BYTES
        and state.get("made_progress") is True
        and state.get("deadline_hit") is True
    )


class _IdleReadiness:
    """The idle readiness state machine of ONE dashboard process (#862 T15).

    The scheduled exhaustive revalidation is per rail: each uncovered
    provider's 120-second certificate expires on its own clock, so the two
    rails can re-certify on one pass or on consecutive passes (M5 W5 #2:
    Claude on passes 25 and 49, Codex on 26 and 50, so no pass was ``full``
    on both and the wait never completed). A rail that transcript-frontier
    discovery covers (#789/#863 T3, `_covered_rails`) runs no scheduled
    revalidation at all, so it owes none (#888 S1). Ready means, in order:
    maintenance settled and an ``ok`` pass with both rails ``caught_up``;
    then a later successful ``full`` for EACH uncovered rail, on one pass
    or two; then two distinct consecutive ``ok`` both-``caught_up`` passes
    at the same stable maintenance sequence as those fulls.

    Every ring record is judged once, by its pass ``seq``, in order, so a
    record polled again counts once and a pass between two polls is never
    skipped. Evidence is discarded across active maintenance (everything),
    a maintenance-sequence step (the revalidation and the caught-up
    candidate, tracked whether or not any full has accumulated), a process
    restart (the ring's seq going back), a sequence discontinuity (records
    that left the ring unseen could have been anything) and a gain or loss
    of discovery coverage (everything, even when no new pass arrived), and
    the next observation starts from the ring's latest record only."""

    RAILS = frozenset({"claude", "codex"})

    def __init__(self) -> None:
        self.last_seq: "int | None" = None
        self.covered: "frozenset | None" = None
        self._reset()

    def _reset(self) -> None:
        self.settled = False
        self.fulls: set = set()
        self.maintenance: "int | None" = None
        self.candidate: "int | None" = None

    def observe(self, records, *, maintenance_settled: bool,
                maintenance_seq: int, covered=frozenset()) -> bool:
        covered = frozenset(covered) & self.RAILS
        changed = self.covered is not None and covered != self.covered
        self.covered = covered
        records = sorted(
            (row for row in records if isinstance(row, dict)),
            key=lambda row: int(row.get("seq") or 0))
        latest = int(records[-1].get("seq") or 0) if records else None
        if not maintenance_settled:
            self._reset()
            if latest is not None:
                self.last_seq = latest
            return False
        if changed:
            self._reset()  # coverage gained or lost: nothing carries over
        if latest is None:
            return False
        if self.last_seq is not None and latest < self.last_seq:
            self._reset()  # a fresh process: its ring starts again
            self.last_seq = None
        if self.last_seq is None:
            fresh = records[-1:]
        else:
            fresh = [row for row in records
                     if int(row.get("seq") or 0) > self.last_seq]
            if changed:
                fresh = fresh[-1:]
            elif fresh and int(fresh[0].get("seq") or 0) != self.last_seq + 1:
                self._reset()  # passes left the ring unseen
                fresh = fresh[-1:]
        for row in fresh:
            self.last_seq = int(row.get("seq") or 0)
            if self._pass(row, maintenance_seq):
                return True
        return False

    def _pass(self, row: dict, maintenance_seq: int) -> bool:
        ok = row.get("status") == "ok"
        modes = {rail: row.get(f"{rail}_mode") for rail in self.RAILS}
        if self.maintenance is not None and self.maintenance != maintenance_seq:
            self.fulls, self.candidate = set(), None
        self.maintenance = maintenance_seq
        if ok and all(mode == "caught_up" for mode in modes.values()):
            if not self.settled:
                self.settled, self.candidate = True, None
            elif self.fulls >= self.RAILS - self.covered:
                if self.candidate is not None:
                    return True
                self.candidate = self.last_seq
            else:
                self.candidate = None
            return False
        self.candidate = None
        full = {rail for rail, mode in modes.items() if mode == "full"}
        if ok and full and self.settled:
            self.fulls |= full
        return False


def _covered_rails(body) -> frozenset:
    """#888 S1 (Codex Q1): the rails whose transcript frontier discovery
    covers in one ``/api/debug/backend`` body. A rail is covered when the
    discovery coverage is ``live`` and its ONE ``conversations`` consumer
    reports ``reason`` ``covered``, ``lastPlan`` ``caught_up`` and an
    integer ``lagRecords`` of 0. Missing, malformed or ambiguous evidence
    (no block, a non-dict entry, two conversations consumers for one
    provider, a non-integer lag) covers nothing."""
    discovery = body.get("discovery") if isinstance(body, dict) else None
    if not isinstance(discovery, dict):
        return frozenset()
    coverage = discovery.get("coverage")
    consumers = discovery.get("consumers")
    if (not isinstance(coverage, dict) or coverage.get("state") != "live"
            or not isinstance(consumers, list)
            or not all(isinstance(row, dict) for row in consumers)):
        return frozenset()
    covered = set()
    for rail in _IdleReadiness.RAILS:
        rows = [row for row in consumers
                if row.get("store") == "conversations"
                and row.get("provider") == rail]
        if len(rows) != 1:
            continue
        lag = rows[0].get("lagRecords")
        if (rows[0].get("reason") == "covered"
                and rows[0].get("lastPlan") == "caught_up"
                and type(lag) is int and lag == 0):
            covered.add(rail)
    return frozenset(covered)


def _wait_for_idle_conversation_ready(
    port: int, *, data_dir: pathlib.Path,
    timeout: float = IDLE_READINESS_TIMEOUT_SECONDS,
) -> dict:
    """Wait for a fresh process-local transcript frontier certificate.

    The idle interval must include the scheduled 120-second exhaustive
    revalidation of every rail that discovery does not cover, but it must
    not inherit a certificate aged by the broad soak's diagnosis and
    manual-refresh preamble.  A caught-up pass proves the new dashboard
    completed its initial full pass and is now inside a fresh certificate
    window.  A pending maintenance tail is settled only when its durable
    reclaim record is the production policy's dormant state: positive,
    progress-making, deadline-limited, and below the threshold that would
    keep it running every cycle.  Observe one later exhaustive revalidation
    of each uncovered rail (a rail that #789/#863 T3 discovery covers, per
    the same body's ``discovery`` block, runs none and owes none, #888 S1),
    then require two maintenance-stable caught-up passes (`_IdleReadiness`).
    This keeps startup convergence and active production reclaim outside
    the interval called idle, while the 180-second interval still crosses
    the next unchanged 120-second frontier expiry of an uncovered rail.  The
    three-hour setup bound covers the measured production-clone deletion,
    reclaim-to-dormancy, and subsequent revalidation sequence; it changes no
    measured duration or ceiling.
    """
    deadline = time.monotonic() + timeout
    last: dict = {}
    readiness = _IdleReadiness()
    while time.monotonic() < deadline:
        status, raw, _latency = _request(port, "/api/debug/backend")
        if status == 200:
            last = _strict_json(raw)
            tick = last.get("tick") or {}
            maintenance = tick.get("maintenance") or ()
            latest_maintenance_by_phase = {
                str(row.get("phase") or ""): row for row in maintenance
            }
            maintenance_seq = int(
                (maintenance[-1] if maintenance else {}).get("seq") or 0)
            maintenance_settled = not any(
                bool(row.get("pending"))
                for row in latest_maintenance_by_phase.values()
            ) or _idle_reclaim_is_dormant(data_dir)
            if readiness.observe(
                tick.get("conversation_sync") or (),
                maintenance_settled=maintenance_settled,
                maintenance_seq=maintenance_seq,
                covered=_covered_rails(last),
            ):
                return last
        time.sleep(0.5)
    records = (last.get("tick") or {}).get("conversation_sync") or ()
    raise RuntimeError(
        "idle conversation frontier did not become caught up: "
        f"latest={records[-1] if records else None!r} "
        f"covered={sorted(_covered_rails(last))!r}")


def _measure_idle_regime(args) -> dict:
    """Settle maintenance, then measure idle from a fresh dashboard process."""
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    root = pathlib.Path(args.root).expanduser().resolve()
    binary = checkout / "bin" / "cctally"
    env = _fixture_env(root, production_shaped=True)
    diagnostic_path = getattr(args, "diagnostic_output", None)
    with _live_regime_dashboard(
        root, binary, env, args.sync_interval,
        diagnostic_path=diagnostic_path, diagnostic_phase="settle",
    ) as live:
        _wait_for_idle_conversation_ready(
            live.port, data_dir=root / "data")
    # Due retention over a multi-GB clone can keep this process alive for
    # hours and leave deferred interpreter/allocator work behind after the
    # durable store has already converged.  That tail is part of maintenance,
    # not true idle.  Restart, then independently prove a fresh process-local
    # frontier certificate before opening the request-free measurement span.
    with _live_regime_dashboard(
        root, binary, env, args.sync_interval,
        diagnostic_path=diagnostic_path, diagnostic_phase="measure",
    ) as live:
        ready = _wait_for_idle_conversation_ready(
            live.port, data_dir=root / "data")
        metrics = _measure_quiet_window(
            live.port, live.proc, args.quiet_seconds, record_coverage=True)
    # #888 S1 (Codex Q3): the covered rails at this process's readiness and
    # after the window. A difference is recorded, not refused: the window's
    # CPU already charges any fallback work, and matching endpoints do not
    # prove the coverage held throughout (nothing polls inside the window).
    metrics["coveredRailsAtReadiness"] = sorted(_covered_rails(ready))
    metrics["coveredRailsDiffer"] = (
        metrics["coveredRailsAtReadiness"]
        != metrics.get("coveredRailsAfterWindow"))
    return metrics


class RegimeRejected(ValueError):
    """A regime whose measurements the validator rejected; ``metrics`` keeps
    them (non-finite numbers as their ``repr``) for the failure record."""

    def __init__(self, message: str, metrics: dict):
        super().__init__(message)
        self.metrics = metrics


def _diagnostic_value(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, (type(None), bool, int, str)):
        return value
    if isinstance(value, dict):
        return {str(key): _diagnostic_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_diagnostic_value(item) for item in value]
    return repr(value)


def _regime_child_tier(args, root: pathlib.Path) -> str:
    """#888 S1 §4.9: the fixture tier of the prepared clone an
    `--execute-regime` child measures: `--regime-tier`, which must agree
    with the template provenance staged beside the clone when there is one."""
    flag = getattr(args, "regime_tier", None)
    if flag not in ("full", "small"):
        raise ValueError("a prepared regime clone needs --regime-tier "
                         "full|small")
    stamp_path = root.parent / "replay-provenance.json"
    if stamp_path.exists() and _template_tier(stamp_path) != flag:
        raise ValueError(f"--regime-tier {flag} contradicts the template "
                         f"provenance {stamp_path}")
    return {"full": "fullSize", "small": "smallFixture"}[flag]


def _frontier_setup(root: pathlib.Path, binary: pathlib.Path, env: dict,
                    args, *, tier: str, checkout: pathlib.Path) -> dict:
    """#888 S1 §4.9: a prepared clone's frontier setup. The Claude rebuild
    runs with retention deferred (a from-zero rebuild would otherwise force
    a prune of the measured population), the configuration comes back byte
    for byte, the freed pages are settled and the clone is admitted again
    by its tier; a refusal raises before the frontier is measured."""
    data_dir = root / "data"
    with _retention_deferred_config(data_dir) as deferral:
        _restore_frontier_complete_store(binary, env)
    record = {**deferral, "fixtureTier": tier}
    record["reclaimSettle"] = _settle_reclaim_backlog(
        root, binary, env, args.sync_interval,
        deadline=time.monotonic() + RECLAIM_COMPACTION_TIMEOUT_SECONDS
        + RECLAIM_SETTLE_TIMEOUT_SECONDS)
    problems = _cold_admission_problems(data_dir, 0, tier=tier,
                                        checkout=checkout)
    record["admissionProblems"] = problems
    if problems:
        raise RuntimeError("frontier setup re-admission refused: "
                           + "; ".join(problems))
    return record


def _execute_regime(args, name: str) -> dict:
    """Measure one evidence regime on ``args.root``. `idle` and `sustained`
    measure directly; every other regime first runs a 20 s preliminary soak
    (dashboard stopped when it returns), then settles the Codex prune debt
    that soak's stress deletion leaves (`codexPruneSettle`), then runs its
    regime-specific setup and measurement."""
    namespace = None
    root = pathlib.Path(args.root).expanduser().resolve()
    # #888 S1 §4.9: a prepared clone (the producer's probes) is admitted by
    # its tier before anything is measured and runs as `preparedRegime`,
    # never re-initialized; a self-prepared run stays `synthetic`.
    tier = None
    frontier_setup = None
    prune_settle = None
    if getattr(args, "reuse_prepared_root", False):
        tier = _regime_child_tier(args, root)
        problems = _cold_admission_problems(
            root / "data", 0, tier=tier, checkout=pathlib.Path(
                args.checkout or REPO).expanduser().resolve())
        if problems:
            raise ValueError(f"{name} {tier} clone admission refused: "
                             + "; ".join(problems))
    if name == "idle":
        metrics = _measure_idle_regime(args)
        metrics["runtimeObservationCount"] = int(metrics.get("sampleCount", 0))
    elif name == "sustained":
        checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
        env = _fixture_env(root, production_shaped=True)
        namespace = _load_candidate_namespace(checkout, env)
        metrics = _measure_sustained_regime(
            root, checkout / "bin" / "cctally", env, namespace,
            args.sync_interval,
            seconds=getattr(args, "sustained_seconds", None) or SUSTAINED_MIN_SECONDS,
            stop_early_seconds=getattr(args, "sustained_stop_early", None))
    else:
        checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
        binary = checkout / "bin" / "cctally"
        run_args = argparse.Namespace(**vars(args))
        run_args.quiet_seconds = 0.01
        run_args.duration_seconds = min(args.duration_seconds, 20.0)
        run_args.skip_rebuild_stress = True
        receipt = run_soak(run_args, role=(
            "preparedRegime" if tier is not None else "synthetic"))
        env = _fixture_env(root, production_shaped=True)
        # The preliminary soak (its dashboard stopped by now) deleted its
        # Codex stress source; settle the prune debt that leaves before
        # anything is measured (#888 S1 rehearsal).
        prune_settle = _settle_codex_prune_debt(
            binary, env, root / "data", name)
        if name in ("claudeActive", "codexActive", "bothActive"):
            namespace = _load_candidate_namespace(checkout, env)
            metrics = _measure_active_regime(
                name, receipt, root, binary, env, namespace,
                args.sync_interval)
        elif name == "degradedConversation":
            metrics = _measure_degraded_conversation(
                root, binary, env, args.sync_interval)
        elif name == "requestOverload":
            metrics = _measure_request_overload(
                root, binary, env, args.sync_interval)
        else:
            namespace = _load_candidate_namespace(checkout, env)
            if name in ("missingHook", "ineffectiveHook"):
                if tier is None:
                    _restore_frontier_complete_store(binary, env)
                else:
                    frontier_setup = _frontier_setup(
                        root, binary, env, args, tier=tier, checkout=checkout)
                metrics = _measure_frontier_regime(
                    name, receipt, root, binary, env, namespace,
                    args.sync_interval)
            elif name == "mutationRace":
                metrics = _measure_mutation_race(
                    root, binary, env, args.sync_interval)
            elif name == "pricingSkew":
                metrics = _measure_pricing_skew(root, namespace)
            else:
                raise ValueError(f"unknown evidence regime {name}")
    metrics["measurementRunId"] = hashlib.sha256(
        f"{name}\0{root}\0{time.time_ns()}\0{secrets.token_hex(16)}".encode()
    ).hexdigest()
    if tier is not None:
        metrics["regimeTier"] = tier
    if frontier_setup is not None:
        metrics["frontierSetup"] = frontier_setup
    if prune_settle is not None:
        metrics["codexPruneSettle"] = prune_settle
    try:
        _validate_external_metrics("regime", name, metrics)
    except ValueError as exc:
        if name != "idle":
            # #862 I8g H7: the rejection stands, with what was measured.
            raise RegimeRejected(str(exc), {
                str(key): _diagnostic_value(item)
                for key, item in metrics.items()}) from exc

        diagnostic = {}
        for field in (
            "cpuPercent", "cpuSeconds", "durationSeconds", "quiet",
            "tickCount", "conversationPassCount", "sampleCount", "profile",
            "readings", "coveredRailsAtReadiness", "coveredRailsAfterWindow",
            "coveredRailsDiffer",
        ):
            diagnostic[field] = _diagnostic_value(metrics.get(field))
        raise ValueError(
            f"{exc}; rejected idle measurements="
            f"{json.dumps(diagnostic, sort_keys=True, allow_nan=False)}"
        ) from exc
    return metrics


def _ensure_prepared_regime_template(args, receipt: dict) -> None:
    if (getattr(args, "_prepared_regime_root", None) is not None and
            getattr(args, "_prepared_regime_template", None) is not None):
        return
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    temporary = pathlib.Path(tempfile.mkdtemp(
        prefix="cctally-regime-template-",
        dir=pathlib.Path(args.output).parent,
    ))
    regime_root = temporary / "root"
    template = temporary / "template"
    try:
        _prepare_fixture(regime_root, args.fixture_copy, "large", 42)
        env = _fixture_env(regime_root, production_shaped=True)
        binary = checkout / "bin" / "cctally"
        _set_offline_config(env, binary)
        _initialize_production_clone(
            binary, env, regime_root / "data",
            receipt["fixtureSourceFingerprint"],
        )
        _require_no_reclaim_backlog(regime_root / "data")
        shutil.copytree(regime_root, template, copy_function=_clone_or_copy2)
    except Exception as exc:
        raise RuntimeError(
            f"regime template setup failed; partial output retained at {temporary}: {exc}"
        ) from exc
    args._prepared_regime_temporary = temporary
    args._prepared_regime_root = regime_root
    args._prepared_regime_template = template


def _replay_template_digest(template: pathlib.Path) -> str:
    """Bind names, bytes, modes, and mtimes of the replay input."""
    digest = hashlib.sha256()
    for parent, directories, files in os.walk(template, followlinks=False):
        base = pathlib.Path(parent)
        for name in sorted([*directories, *files]):
            path = base / name
            relative = path.relative_to(template).as_posix().encode()
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"replay template contains a symlink: {path}")
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError(f"replay template contains a special file: {path}")
            digest.update(b"D" if stat.S_ISDIR(info.st_mode) else b"F")
            digest.update(len(relative).to_bytes(8, "big"))
            digest.update(relative)
            digest.update(stat.S_IMODE(info.st_mode).to_bytes(4, "big"))
            digest.update(info.st_mtime_ns.to_bytes(8, "big", signed=True))
            if stat.S_ISREG(info.st_mode):
                digest.update(info.st_size.to_bytes(8, "big"))
                with path.open("rb") as handle:
                    while chunk := handle.read(1024 * 1024):
                        digest.update(chunk)
    return digest.hexdigest()


#: #888 S1 §4.9: a template's tier as its provenance stamp names it, and the
#: `--regime-tier` value the parent passes the `--execute-regime` child.
REGIME_TIER_FLAGS = {"fullSize": "full", "smallFixture": "small"}


def _template_tier(stamp_path) -> str:
    """The `--regime-tier` of a staged template: its stamp's `fixtureTier`;
    a template with no stamp (the legacy self-prepared one) is full size,
    and a stamp without a known tier is refused."""
    if stamp_path is None:
        return "full"
    stamp = _strict_json(pathlib.Path(stamp_path).read_bytes())
    tier = stamp.get("fixtureTier") if isinstance(stamp, dict) else None
    if tier not in REGIME_TIER_FLAGS:
        raise ValueError(f"replay template provenance {stamp_path} names no "
                         "fixture tier")
    return REGIME_TIER_FLAGS[tier]


def _stage_regime_template_from_direct(
    args, receipt: dict, candidate_sha: str,
) -> None:
    """`_stage_regime_template` from `args.root` (the caller's receipt names
    the fingerprint)."""
    _stage_regime_template(
        pathlib.Path(args.root).expanduser().resolve(), args,
        fingerprint=receipt["fixtureSourceFingerprint"],
        candidate_sha=candidate_sha)


def _stage_regime_template(regime_root: pathlib.Path, args, *,
                           fingerprint: str, candidate_sha: str) -> pathlib.Path:
    """Stage the exact replay template every isolated regime clones, from
    the stopped, normalized ``regime_root`` (#888 S1 §4.12 step 4: the
    producer stages it from the R20 root before its direct soak): drain the
    reclaim backlog, clone-copy the root and stamp its provenance, tier
    included (`args.regime_tier` "small" is the small fixture). Returns the
    template path; the probes read it from `args`."""
    regime_root = pathlib.Path(regime_root).expanduser().resolve()
    tier = ("smallFixture" if getattr(args, "regime_tier", None) == "small"
            else "fullSize")
    if not _prepared_clone_matches(regime_root, fingerprint):
        raise RuntimeError("direct soak root is not a reusable normalized clone")
    temporary = pathlib.Path(tempfile.mkdtemp(
        prefix="cctally-regime-template-",
        dir=pathlib.Path(args.output).parent,
    ))
    template = temporary / "template"
    try:
        # R20's deletion (and, on a root a soak already ran on, its
        # post-measurement `cache-sync --rebuild`) leaves a reclaim backlog;
        # drain it before the template is copied, so no regime inherits it.
        checkout = pathlib.Path(getattr(args, "checkout", None) or REPO)
        binary = checkout.expanduser().resolve() / "bin" / "cctally"
        settle = _settle_reclaim_backlog(
            regime_root, binary, _fixture_env(regime_root, production_shaped=True),
            getattr(args, "sync_interval", 5.0),
            deadline=time.monotonic() + RECLAIM_COMPACTION_TIMEOUT_SECONDS
            + RECLAIM_SETTLE_TIMEOUT_SECONDS)
        with (temporary / "direct-reclaim-settle.json").open(
                "x", encoding="utf-8") as handle:
            json.dump(settle, handle, indent=2, sort_keys=True)
            handle.write("\n")
        _require_no_reclaim_backlog(regime_root / "data")
        shutil.copytree(regime_root, template, copy_function=_clone_or_copy2)
        stamp = temporary / "replay-provenance.json"
        provenance = {
            "schemaVersion": 1,
            "candidateSha": candidate_sha,
            "fixtureSourceFingerprint": fingerprint,
            "sourceRoot": str(regime_root),
            "templatePath": str(template.resolve()),
            "contentSha256": _replay_template_digest(template),
            "fixtureTier": tier,
        }
        with stamp.open("x", encoding="utf-8") as handle:
            json.dump(provenance, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        directory_fd = os.open(temporary, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception as exc:
        raise RuntimeError(
            f"regime template staging failed; partial output retained at {temporary}: {exc}"
        ) from exc
    args._prepared_regime_temporary = temporary
    args._prepared_regime_root = regime_root
    args._prepared_regime_template = template
    args._prepared_regime_stamp = stamp
    args._prepared_regime_candidate_sha = candidate_sha
    return template


def _prepare_small_fixture(args, label: str = "small", *,
                           builder: "pathlib.Path | None" = None,
                           ) -> tuple[pathlib.Path, pathlib.Path, str]:
    """Build and normalize a retained small source, separate from the operator
    copy. ``builder`` (the early-viewer diagnostic only) builds it with
    another checkout's own fixture builder, whose stores that checkout's
    binary accepts."""
    base = pathlib.Path(args.output).expanduser().resolve().parent
    source = base / f"{label}-fixture-source"
    root = base / f"{label}-fixture-root"
    if source.exists() or root.exists():
        raise ValueError("small fixture output already exists")
    # The benchmark builder writes fixed example hooks, including paths that
    # refer to its original root. Treat that build as disposable staging; only
    # copy the verified corpus into durable evidence output, excluding those
    # generated hook documents. The soak installs current-root hooks later.
    with tempfile.TemporaryDirectory(prefix="cctally-small-corpus-build-") as scratch:
        staging = pathlib.Path(scratch) / "corpus"
        _build_fixture(staging, "small", args.seed, builder=builder)
        marker = _strict_json((staging / "data" / ".bench-fixture.json").read_bytes())
        if marker.get("scale") != "small" or marker.get("seed") != args.seed:
            raise ValueError("small fixture builder marker mismatch")
        config_path = staging / "data" / "config.json"
        config = _strict_json(config_path.read_bytes())
        if config.get("conversation") != {"retention_days": 0}:
            raise ValueError("small fixture builder retention config mismatch")
        config["conversation"]["retention_days"] = 90
        config_path.write_text(json.dumps(config, sort_keys=True) + "\n")

        def ignore_generated_hooks(parent, names):
            relative = pathlib.Path(parent).relative_to(staging)
            if relative == pathlib.Path("home/.claude"):
                return {"settings.json"} & set(names)
            if relative.parent == pathlib.Path(".") and relative.name.startswith("codex-"):
                return {"hooks.json", "config.toml"} & set(names)
            return set()

        shutil.copytree(staging, source, ignore=ignore_generated_hooks,
                        copy_function=_clone_or_copy2)
    fingerprint = _fixture_source_fingerprint(source)
    _prepare_fixture(root, source, "small", args.seed)
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    binary = checkout / "bin" / "cctally"
    env = _fixture_env(root, production_shaped=True)
    _set_offline_config(env, binary)
    _initialize_deferred_retention_clone(
        binary, env, root / "data", fingerprint)
    _vacuum_small_fixture_rebuild_freelist(binary, env, root / "data")
    if not _prepared_clone_matches(root, fingerprint):
        raise RuntimeError("small fixture normalization is incomplete")
    _require_no_reclaim_backlog(root / "data")
    if _fixture_source_fingerprint(source) != fingerprint:
        raise RuntimeError("small fixture source changed during normalization")
    return source, root, fingerprint


def _source_tree_digest(root: pathlib.Path, *, exclude=frozenset()) -> str:
    """Prove source bytes, names and metadata across a copied generation.

    ``exclude`` names harness-written sources (`_harness_written_sources`)
    a caller proves separately; every other source is hashed."""
    digest = hashlib.sha256()
    paths = sorted([
        path for path in (
            *(root / "claude" / "projects").rglob("*.jsonl"),
            *root.glob("codex-*/sessions/**/*.jsonl"))
        if str(path) not in exclude
    ], key=lambda path: path.relative_to(root).as_posix())
    if not paths:
        raise ValueError("source tree is empty")
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise ValueError("source tree contains a missing or linked file")
        st = path.stat()
        relative = path.relative_to(root).as_posix().encode()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(st.st_size.to_bytes(8, "big"))
        digest.update(st.st_mtime_ns.to_bytes(8, "big", signed=True))
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
        after = path.stat()
        if (after.st_ino, after.st_size, after.st_mtime_ns) != (
            st.st_ino, st.st_size, st.st_mtime_ns
        ):
            raise RuntimeError(f"source changed while hashing: {relative!r}")
    return digest.hexdigest()


#: #862 Task B (Codex Q1): the setup bound of cold preparation's read-model
#: settle, in which the product's own bounded feed-prune and collection
#: transactions run back to back until neither moves a row (I8i's hand
#: drain moved 576,415 feed and 1,020,962 retired-generation rows). A setup
#: bound, never a measured setting.
READ_MODEL_SETTLE_TIMEOUT_SECONDS = 60 * 60

#: The providers whose read models a #862 clone must have applied.
READ_MODEL_PROVIDERS = ("claude", "codex")


def _read_model_readiness(data_dir: pathlib.Path) -> dict:
    """Read-only: each provider's accounting feed (epoch, head, floor and
    retained rows), its live consumers' acknowledgements and the read-model
    generations; ``ready`` when, for both providers, an ``active``
    generation of the feed's own epoch has applied through the feed head and
    none is still building. A store without the read-model tables (a tree
    before #862, such as the baseline arm's) is not applicable."""
    path = data_dir / "cache.db"
    uri = f"file:{urllib.parse.quote(str(path))}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not {"accounting_feed_state", "read_model_generations"} <= tables:
            return {"applicable": False, "ready": True, "problems": []}
        feeds = {
            provider: {"epoch": epoch, "head": int(head), "floor": int(floor)}
            for provider, epoch, head, floor in conn.execute(
                "SELECT provider, feed_epoch, head_seq, floor_seq"
                " FROM accounting_feed_state ORDER BY provider")}
        generations = [
            {"generation": int(gen), "provider": provider, "state": state,
             "feedEpoch": epoch, "targetSeq": int(target),
             "appliedSeq": int(applied)}
            for gen, provider, state, epoch, target, applied in conn.execute(
                "SELECT generation, provider, state, feed_epoch, target_seq,"
                " applied_seq FROM read_model_generations ORDER BY generation")]
        feed_rows = {}
        if "accounting_change_feed" in tables:
            feed_rows = {provider: int(count) for provider, count in conn.execute(
                "SELECT provider, COUNT(*) FROM accounting_change_feed"
                " GROUP BY provider ORDER BY provider")}
        consumers = []
        if "accounting_feed_consumers" in tables:
            consumers = [
                {"name": name, "provider": provider, "state": state,
                 "acknowledgedSeq": int(ack), "leaseUntil": lease}
                for name, provider, state, ack, lease in conn.execute(
                    "SELECT name, provider, state, acknowledged_seq,"
                    " lease_until FROM accounting_feed_consumers ORDER BY name")]
    problems = []
    for provider in READ_MODEL_PROVIDERS:
        feed = feeds.get(provider)
        if feed is None:
            problems.append(f"the {provider} accounting feed is not armed")
            continue
        own = [g for g in generations if g["provider"] == provider]
        if any(g["state"] in ("building", "bootstrap_pending") for g in own):
            problems.append(
                f"a {provider} read-model generation is still building")
        if not any(g["state"] == "active" and g["feedEpoch"] == feed["epoch"]
                   and g["appliedSeq"] >= feed["head"] for g in own):
            problems.append(f"no active {provider} generation applied through "
                            f"feed head {feed['head']}")
    return {"applicable": True, "ready": not problems, "problems": problems,
            "feeds": feeds, "feedRows": feed_rows, "consumers": consumers,
            "generations": generations}


_READ_MODEL_SETTLE_BODY = r'''
import time
bound = float(sys.argv[2])
c = _tree()
try:
    owner = importlib.import_module("_cctally_read_model_owner")
    apply = importlib.import_module("_cctally_read_model_apply")
except ImportError:
    _emit({"applicable": False})
    raise SystemExit(0)
if owner.DEFAULT_APPLIER is None:
    apply.register()
cpu0, wall0 = time.process_time(), time.monotonic()
deadline = wall0 + bound
pruned = dict.fromkeys(owner.PROVIDERS, 0)
collected = rounds = 0
complete = False
conn = c.open_cache_db()
try:
    while time.monotonic() < deadline:
        moved = 0
        for provider in owner.PROVIDERS:
            count = owner.prune_feed(conn, provider, budget=owner.TxBudget())
            pruned[provider] += count
            moved += count
        count = owner.collect_step(conn, budget=owner.TxBudget(),
                                   deadline=deadline)
        collected += count
        moved += count
        rounds += 1
        if not moved:
            complete = True
            break
    moment = time.time()
    due = {provider: bool(owner._prune_due(conn, provider, moment))
           for provider in owner.PROVIDERS}
    retiring = [int(row[0]) for row in conn.execute(
        "SELECT generation FROM read_model_generations WHERE state = 'retiring'"
        " ORDER BY generation")]
    collectible = [gen for gen in retiring
                   if not owner._live_leases(conn, gen, owner._iso(moment))]
finally:
    conn.close()
_emit({"applicable": True, "complete": complete, "rounds": rounds,
       "prunedRows": pruned, "collectedRows": collected, "pruneDue": due,
       "retiringGenerations": retiring,
       "collectibleGenerations": collectible,
       "cpuSeconds": time.process_time() - cpu0,
       "wallSeconds": time.monotonic() - wall0})
'''


def _settle_read_model_backlog(checkout: pathlib.Path, env: dict,
                               bound_seconds: float, *, run=None) -> dict:
    """Let the normal owner finish what re-rooting made eligible on the
    stopped clone: the candidate tree's own `prune_feed` per provider and
    `collect_step`, each one bounded transaction (`TxBudget`) exactly as an
    owner tick runs them, back to back until neither moves a row, in a
    separate interpreter bound to the checkout's bin/. Rows a live consumer's
    acknowledgement or a live lease bounds stay, as the product keeps them
    (`pruneDue` and `collectibleGenerations` are the product's own
    answers). A tree without read models reports ``applicable`` false."""
    out = _tree_child(checkout, _READ_MODEL_SETTLE_BODY, [bound_seconds], env,
                      run=run, timeout=bound_seconds + 300)
    out.pop("sysPath", None)
    out.pop("modules", None)
    return out


def _read_model_settlement_problems(settle: dict, before: dict,
                                    after: dict) -> "list[str]":
    """Why a clone's read models are not settled for a measured arm: the
    owner work left unfinished, a provider not applied through its head, or
    a head that moved although nothing was appended."""
    if not before.get("applicable") and not after.get("applicable") \
            and not settle.get("applicable"):
        return []
    if not (before.get("applicable") and after.get("applicable")
            and settle.get("applicable")):
        return ["the read-model readiness and settle disagree on applicability"]
    problems = list(after.get("problems") or ())
    if settle.get("complete") is not True:
        problems.append(
            "the read-model settle did not finish within its setup bound")
    for provider, due in sorted((settle.get("pruneDue") or {}).items()):
        if due:
            problems.append(f"the {provider} change feed still has prunable rows")
    if settle.get("collectibleGenerations"):
        problems.append("retired read-model generations remain collectible: "
                        f"{settle['collectibleGenerations']}")
    heads = {provider: feed.get("head")
             for provider, feed in (before.get("feeds") or {}).items()}
    if heads != {provider: feed.get("head")
                 for provider, feed in (after.get("feeds") or {}).items()}:
        problems.append("the feed head moved during settlement")
    return problems


def _certificate_expiry_record(before_rows, arm_rows, start_ns: int,
                               max_age_seconds) -> dict:
    """Codex Q1: an expiring frontier certificate is ordinary measured work.
    Per provider, from the conversation-sync ring: the age at the arm's
    start of the certificate the newest retained ``full`` pass minted, and
    whether (and when) a ``full`` pass ran inside the arm. Without a full
    pass in the retained ring the age is unknown and bounded below by the
    oldest retained pass. The ingest frontier's own certificate is not on
    the wire, so only the conversation rails are recorded."""
    def started(row):
        value = row.get("started_ns") if isinstance(row, dict) else None
        return value if type(value) is int else None

    record = {"maxAgeSeconds": max_age_seconds, "scope": "conversation rails"}
    prior = [row for row in before_rows or () if started(row) is not None
             and started(row) <= start_ns]
    oldest = min((started(row) for row in prior), default=None)
    for provider in READ_MODEL_PROVIDERS:
        key = f"{provider}_mode"
        full = [started(row) for row in prior if row.get(key) == "full"]
        fired = sorted(started(row) for row in arm_rows or ()
                       if started(row) is not None and row.get(key) == "full")
        entry = {
            "ageAtStartSeconds": (start_ns - max(full)) / 1e9 if full else None,
            "firedInArm": bool(fired), "firedCount": len(fired),
            "firstFiredAfterSeconds": ((fired[0] - start_ns) / 1e9
                                       if fired else None),
        }
        if not full:
            entry["ageAtLeastSeconds"] = (None if oldest is None
                                          else (start_ns - oldest) / 1e9)
        record[provider] = entry
    return record


#: #862 Task B (I8l option 1, Codex Q1): the Claude attribution replay
#: cursor's lag behind the journal's safe high-water that a clone or an arm
#: may start with: one in-flight record group the owner appended after its
#: last replay, bounded by the journal's 64 KiB tail window (the largest
#: line `append_records` writes). Anything more is preparation work the
#: arm's first Claude-changing tick would replay (I8l: 375,565 lines,
#: 356 MB, 0.355 s CPU after re-rooting's Codex catch-up).
CLAUDE_ATTRIBUTION_LAG_SLACK_BYTES = 64 * 1024

_CLAUDE_ATTRIBUTION_LAG_BODY = r"""
import contextlib, sqlite3, urllib.parse
c = _tree()
core = importlib.import_module("_cctally_core")
try:
    G = importlib.import_module("_cctally_claude_attribution")
except ImportError:
    _emit({"applicable": False})
    raise SystemExit(0)
jr = importlib.import_module("_cctally_journal")
uri = "file:" + urllib.parse.quote(str(core.CACHE_DB_PATH)) + "?mode=ro"
with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
    if not G.schema_present(conn):
        _emit({"applicable": False})
        raise SystemExit(0)
    # The order the replay itself takes (`rehydrate_claude_attribution`):
    # the safe high-water, its admission boundary, then the cursor stored
    # under that boundary's fingerprint (an absent or stale one is None).
    hw = jr.journal_safe_high_water()
    boundary = None if hw is None else jr.find_account_bound_cutover()
    cursor = G._stored_cursor(conn, G._admission_fingerprint(boundary))
lag = {"lines": 0, "bytes": 0}
if hw is not None:
    def extent(_segment, size):
        lag["bytes"] += size
    for _row in jr._iter_range_with_segments(
            cursor, hw, jr.list_segments(), on_segment=extent):
        lag["lines"] += 1
_emit({"applicable": True, "cursor": cursor, "cursorValid": cursor is not None,
       "highWater": hw, "lagLines": lag["lines"], "lagBytes": lag["bytes"]})
"""


def _claude_attribution_lag(checkout: pathlib.Path, env: dict, *,
                            run=None) -> dict:
    """Read-only, in a separate interpreter bound to the checkout's bin/:
    how far the Claude attribution replay cursor trails the journal's safe
    high-water, in lines and bytes (the suffix the next Claude-changing sync
    replays). A tree without write-time attribution is not applicable."""
    out = _tree_child(checkout, _CLAUDE_ATTRIBUTION_LAG_BODY, [], env,
                      run=run, timeout=READ_MODEL_SETTLE_TIMEOUT_SECONDS)
    out.pop("sysPath", None)
    out.pop("modules", None)
    return out


def _claude_attribution_lag_problems(lag: dict) -> "list[str]":
    """Why a Claude attribution cursor is not settled for a measured arm."""
    if not lag.get("applicable"):
        return []
    problems = []
    if lag.get("cursorValid") is not True and lag.get("highWater") is not None:
        problems.append("the Claude attribution cursor is absent or stale, so "
                        "the next Claude change replays the whole journal")
    if not (type(lag.get("lagBytes")) is int
            and lag["lagBytes"] <= CLAUDE_ATTRIBUTION_LAG_SLACK_BYTES):
        problems.append(
            f"the Claude attribution cursor trails the journal high-water by "
            f"{lag.get('lagLines')} lines ({lag.get('lagBytes')} bytes), "
            f"beyond one in-flight batch "
            f"({CLAUDE_ATTRIBUTION_LAG_SLACK_BYTES} bytes)")
    return problems


def _admit_claude_attribution_lag(checkout: pathlib.Path, env: dict,
                                  name: str) -> dict:
    """An arm's start: record the Claude attribution lag, refusing one beyond
    a single in-flight batch before anything is appended."""
    lag = _claude_attribution_lag(checkout, env)
    problems = _claude_attribution_lag_problems(lag)
    if problems:
        raise RuntimeError(f"{name} arm admission refused: " + "; ".join(problems))
    return lag


_PREPARATION_ACTIVITY_BODY = r"""
import pathlib
c = _tree()
frontier = importlib.import_module("_lib_ingest_frontier")
_emit({"recorded": bool(frontier.record_activity(
    pathlib.Path(sys.argv[2]), "claude", sys.argv[3]))})
"""


def _record_preparation_activity(checkout: pathlib.Path, env: dict,
                                 data_dir: pathlib.Path,
                                 source: pathlib.Path) -> bool:
    """The activity ticket the real Claude hook writes for ``source``,
    written by the candidate tree's own frontier (as the arms'
    `_record_regime_activity` does)."""
    return bool(_tree_child(checkout, _PREPARATION_ACTIVITY_BODY,
                            [data_dir, source], env, timeout=300)
                .get("recorded"))


def _preparation_source_ingested(root: pathlib.Path,
                                 source: pathlib.Path) -> bool:
    """Both Claude rails hold ``source`` at its full size."""
    size = source.stat().st_size
    for db_name, table in (("cache.db", "session_files"),
                           ("conversations.db", "conversation_source_files")):
        uri = (root / "data" / db_name).resolve().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
            row = conn.execute(
                f"SELECT size_bytes, last_byte_offset FROM {table}"
                " WHERE path = ?", (str(source),)).fetchone()
        if row is None or tuple(row) != (size, size):
            return False
    return True


def _write_preparation_source(root: pathlib.Path) -> dict:
    """Cold preparation's one Claude append (#862 Task B, I8l option 1): the
    product replays the attribution suffix only when a Claude source
    changes, so a clone whose re-rooting catch-up journaled past the Claude
    cursor gets one small, new, harness-recorded session file (recorded in
    the ledger before it exists, so admission sets it aside). Its exact
    bytes are retained so the source digest can still prove every original
    source unchanged."""
    first = sorted((root / "claude" / "projects").rglob("*.jsonl"))
    if not first:
        raise RuntimeError("production clone has no Claude source")
    marker = secrets.token_hex(6)
    path = first[0].parent / f"prep-attribution-{marker}.jsonl"
    _record_harness_sources(root, (path,))
    _target, row = _provider_event_row(root, "claude",
                                       f"prep-attribution-{marker}",
                                       target=path)
    data = (json.dumps(row, separators=(",", ":")) + "\n").encode()
    with path.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return {"path": str(path), "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "marker": marker}


def _cold_admission_problems(data_dir: pathlib.Path, arm_seconds: float, *,
                             tier: str, checkout: pathlib.Path) -> "list[str]":
    """#888 S1 §4.9: a prepared regime clone's admission by its fixture tier.
    A small clone (cold preparation deferred its retention; no due pass ran
    on it) takes §4.3's deferred admission; a full clone keeps #862's
    completed pass and refuses an armed forced-retention debt, as the
    producer's direct soak does."""
    debt_defined = _checkout_quiet_sources(checkout)["debtKeyDefined"]
    if tier == "smallFixture":
        return _deferred_quiet_admission_problems(
            data_dir, arm_seconds, debt_key_defined=debt_defined)
    if tier != "fullSize":
        return [f"unknown fixture tier {tier!r}"]
    problems = _quiet_arm_admission_problems(data_dir, arm_seconds)
    if debt_defined and _quiet_state(data_dir).get("debt") not in (None, ""):
        problems.append("the forced-retention debt is armed")
    return problems


def _prepare_regime_clone(
    args, name: str, root: pathlib.Path, template: pathlib.Path,
    checkout: pathlib.Path, fingerprint: str,
) -> dict:
    """Pay replacement ingest outside the independently measured regime."""
    started = time.monotonic()
    raw_dir = pathlib.Path(args.output).parent / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "schemaVersion": 1, "regime": name,
        "fixtureSourceFingerprint": fingerprint,
        "restoreRoot": str(root.resolve()),
        "templateSha256": _replay_template_digest(template),
        "outcome": "failed",
    }
    path = raw_dir / f"{name}-cold-preparation.json"
    try:
        if _fixture_source_fingerprint(args.fixture_copy) != fingerprint:
            raise RuntimeError("operator fixture provenance changed before preparation")
        source_digest = _source_tree_digest(template)
        if (_source_tree_digest(root) != source_digest or
                _source_tree_digest(pathlib.Path(args.fixture_copy)) != source_digest):
            raise RuntimeError("restored source bytes or provenance mismatch")
        record["sourceSha256"] = source_digest
        binary = checkout / "bin" / "cctally"
        env = _fixture_env(root, production_shaped=True)
        _set_offline_config(env, binary)
        _prepare_isolated_frontier_hooks(binary, root)
        # The copied marker must describe its original root while the hook
        # validator checks inherited Codex hook keys. Bind this clone after
        # that check, recording the still-live prior root so its retained
        # conversation cursors can be verified rather than hidden.
        marker_path = root / ".cctally-soak-normalized.json"
        marker = _strict_json(marker_path.read_bytes())
        prior_root = marker.get("root")
        expected_prior_root = str(pathlib.Path(args.root).expanduser().resolve())
        stamp_path = getattr(args, "_prepared_regime_stamp", None)
        if stamp_path is not None:
            stamp = _strict_json(pathlib.Path(stamp_path).read_bytes())
            if (stamp.get("sourceRoot") != expected_prior_root or
                    stamp.get("templatePath") != str(template.resolve()) or
                    stamp.get("contentSha256") != record["templateSha256"]):
                raise RuntimeError("regime clone replay provenance changed")
        if (marker != {
                "schemaVersion": 1, "root": prior_root,
                "fixtureSourceFingerprint": fingerprint,
            } or prior_root != expected_prior_root or
                _source_tree_digest(pathlib.Path(prior_root)) != source_digest):
            raise RuntimeError("regime clone provenance changed during hook refresh")
        marker["root"] = str(root.resolve())
        marker["retainedPriorSourceRoot"] = prior_root
        marker["retainedPriorSourceSha256"] = source_digest
        marker_path.write_text(json.dumps(marker, sort_keys=True) + "\n")
        # #862 §9.1 R20 protocol 3: cold preparation keeps deferring
        # retention, so the from-zero replay's forced prune cannot change the
        # verified population. The original configuration comes back byte
        # for byte; the visit stamp stays at the deferral instant, so the
        # 24 h throttle covers the arm that follows (its admission checks).
        deferred = _defer_clone_retention(root / "data")
        record["retentionDeferred"] = {
            key: deferred[key] for key in ("retentionDays", "configSha256")}
        try:
            _prepare_regime_clone_rails(record, root, binary, env, checkout, args)
        finally:
            record["configurationRestored"] = _restore_clone_configuration(
                root / "data", deferred)
        # The settle step drains what the replay freed on the stopped clone,
        # then the durable-state validator the arms use admits the clone.
        record["reclaimSettle"] = _settle_reclaim_backlog(
            root, binary, env, args.sync_interval,
            deadline=time.monotonic() + RECLAIM_COMPACTION_TIMEOUT_SECONDS
            + RECLAIM_SETTLE_TIMEOUT_SECONDS)
        tier = {"full": "fullSize", "small": "smallFixture"}[
            _template_tier(stamp_path)]
        record["fixtureTier"] = tier
        settled = _cold_admission_problems(root / "data", 0, tier=tier,
                                           checkout=checkout)
        record["settlementProblems"] = settled
        if settled:
            raise RuntimeError(
                "cold preparation did not settle: " + "; ".join(settled))
        # The preparation append (if any) is proven byte for byte; every
        # original source is still hashed against the template.
        prepared = (record.get("claudeAttributionSettle") or {}).get("append")
        exclude = frozenset()
        if prepared is not None:
            if hashlib.sha256(pathlib.Path(prepared["path"]).read_bytes()
                              ).hexdigest() != prepared["sha256"]:
                raise RuntimeError("the preparation append changed during preparation")
            exclude = frozenset({prepared["path"]})
        if (_source_tree_digest(root, exclude=exclude) != source_digest or
                _fixture_source_fingerprint(args.fixture_copy) != fingerprint):
            raise RuntimeError("source bytes or operator provenance changed during preparation")
        _prepared_source_cursor_evidence(root)
        _require_no_reclaim_backlog(root / "data")
        record["outcome"] = "ready"
    except Exception as exc:
        record["failure"] = str(exc)[-2000:]
        raise
    finally:
        record["durationSeconds"] = round(time.monotonic() - started, 3)
        _write_raw_artifact(path, record)
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "durationSeconds": record["durationSeconds"]}


def _prepare_regime_clone_rails(record: dict, root: pathlib.Path,
                                binary: pathlib.Path, env: dict,
                                checkout: pathlib.Path, args) -> None:
    """Rebuild the copied Claude conversation rail, wait for both source
    rails to catch up on the clone's own files and both providers' read
    models to apply through the pre-stimulus feed head, then let the owner
    finish the feed prune and retired-generation collection re-rooting made
    eligible (the part of cold preparation run with retention deferred).
    The heads, acknowledgements, remaining rows and the settle's cost are
    recorded; unfinished owner work refuses the clone (#862 Task B, Codex
    Q1).

    The same principle settles the Claude attribution replay cursor (I8l
    option 1): the Claude rebuild sets it at the journal's high-water, then
    the Codex catch-up journals past it, and only a Claude change replays
    that suffix. A clone whose cursor lags beyond one in-flight batch gets
    one preparation-only Claude append (`_write_preparation_source`) that
    the live owner ingests, replaying the suffix outside every arm; the lag
    before and after is recorded, and a cursor still lagging refuses the
    clone."""
    attribution = record["claudeAttributionSettle"] = {
        "slackBytes": CLAUDE_ATTRIBUTION_LAG_SLACK_BYTES,
        "before": None, "append": None, "afterAppend": None, "after": None}
    attribution_state = ["probe"]

    def attribution_settled() -> bool:
        """One step per caught-up reading: probe; append once and wait for
        both Claude rails to hold it; then, on a reading taken after that,
        verify the cursor caught up."""
        if attribution_state[0] == "probe":
            attribution["before"] = _claude_attribution_lag(checkout, env)
            if not _claude_attribution_lag_problems(attribution["before"]):
                return True
            append = attribution["append"] = _write_preparation_source(root)
            append["ticketRecorded"] = _record_preparation_activity(
                checkout, env, root / "data", pathlib.Path(append["path"]))
            attribution_state[0] = "ingest"
            return False
        if attribution_state[0] == "ingest":
            if _preparation_source_ingested(
                    root, pathlib.Path(attribution["append"]["path"])):
                attribution_state[0] = "verify"
            return False
        attribution["afterAppend"] = _claude_attribution_lag(checkout, env)
        problems = _claude_attribution_lag_problems(attribution["afterAppend"])
        if problems:
            raise RuntimeError(
                "cold preparation did not settle the Claude attribution "
                "cursor after its preparation append: " + "; ".join(problems))
        return True

    # The dashboard's size-only Claude transcript fast path skips a copied
    # JSONL whose bytes and size are unchanged, leaving its stored inode
    # stale. Rebuild that rail before waiting for the Codex replacement
    # ingest and a caught-up dashboard tick.
    rebuild_started = time.monotonic()
    rebuild_command = [str(binary), "cache-sync", "--source", "claude",
                       "--rebuild"]
    rebuild = _launch_run(
        rebuild_command, cwd=checkout, env=env, capture_output=True,
        text=True, errors="replace",
    )
    record["claudeConversationRebuildSeconds"] = round(
        time.monotonic() - rebuild_started, 3)
    record["claudeConversationRebuildExitCode"] = rebuild.returncode
    if rebuild.returncode != 0:
        raise RuntimeError(
            "cold preparation Claude conversation rebuild failed: "
            + rebuild.stderr[-2000:])
    last = None
    deadline = time.monotonic() + IDLE_READINESS_TIMEOUT_SECONDS
    with _live_regime_dashboard(
        root, binary, env, args.sync_interval, admit_initial_sync=False,
    ) as live:
        while time.monotonic() < deadline:
            if live.proc.poll() is not None:
                raise RuntimeError("cold preparation dashboard exited")
            status, raw, _latency = _request(
                live.port, "/api/debug/backend")
            if status == 200:
                last = _strict_json(raw)
                tick = last.get("tick") or {}
                records = tick.get("conversation_sync") or ()
                latest = records[-1] if records else {}
                if (int(tick.get("tick_seq") or 0) > 0
                        and latest.get("status") == "ok"
                        and latest.get("claude_mode") == "caught_up"
                        and latest.get("codex_mode") == "caught_up"):
                    try:
                        cursors = _prepared_source_cursor_evidence(root)
                        models = _read_model_readiness(root / "data")
                    except (OSError, sqlite3.Error, ValueError, TypeError):
                        pass
                    else:
                        record["readModelCaughtUp"] = models
                        if models["ready"] and attribution_settled():
                            record["sourceCursorCounts"] = cursors
                            record["caughtUpConversationSeq"] = latest.get("seq")
                            record["caughtUpTickSeq"] = tick["tick_seq"]
                            break
            time.sleep(0.5)
        else:
            raise RuntimeError(
                "cold preparation did not restore both source rails and "
                "read models: latest="
                f"{(last or {}).get('tick', {}).get('conversation_sync', [])[-1:]!r}"
                f"; read models={(record.get('readModelCaughtUp') or {}).get('problems')!r}")
    # The dashboard has stopped: the owner's remaining prune and collection
    # run on the quiet clone, never inside the measured arm.
    settle_started = time.monotonic()
    before = record["readModelCaughtUp"]
    settle = _settle_read_model_backlog(
        checkout, env, READ_MODEL_SETTLE_TIMEOUT_SECONDS)
    after = _read_model_readiness(root / "data")
    record["readModelSettle"] = {
        "seconds": round(time.monotonic() - settle_started, 3),
        "settle": settle, "after": after}
    problems = _read_model_settlement_problems(settle, before, after)
    record["readModelSettlementProblems"] = problems
    if problems:
        raise RuntimeError("cold preparation did not settle the read models: "
                           + "; ".join(problems))
    # The settle writes no journal line; the clone the arm takes must still
    # hold a settled cursor.
    attribution["after"] = _claude_attribution_lag(checkout, env)
    problems = _claude_attribution_lag_problems(attribution["after"])
    if problems:
        raise RuntimeError("cold preparation did not settle the Claude "
                           "attribution cursor: " + "; ".join(problems))


#: R20 protocol 3: each full-size quiet arm's longest span, against which the
#: 24 h visit throttle must hold (setup bounds, not measured settings).
QUIET_ARM_SECONDS = {
    "idle": 2 * IDLE_READINESS_TIMEOUT_SECONDS,
    "bothActive": 60 * 60,
    "sustained": 2 * 60 * 60,
}


def _read_probe_measurements(path: pathlib.Path) -> "tuple[dict, str]":
    """#888 S1 §4.9: a probe child's measurement document and its sha256,
    read from the file the child created. A missing, truncated or invalid
    document is refused, naming the file."""
    path = pathlib.Path(path)
    try:
        raw = path.read_bytes()
        document = _strict_json(raw)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"probe measurement document {path} is unreadable: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"probe measurement document {path} is not an object")
    return document, hashlib.sha256(raw).hexdigest()


def _run_evidence_probe(args, name: str, receipt: dict) -> dict:
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    _ensure_prepared_regime_template(args, receipt)
    regime_root = pathlib.Path(args._prepared_regime_root)
    template = pathlib.Path(args._prepared_regime_template)
    stamp_path = getattr(args, "_prepared_regime_stamp", None)
    if stamp_path is not None:
        stamp = _strict_json(pathlib.Path(stamp_path).read_bytes())
        if (stamp.get("templatePath") != str(template.resolve()) or
                stamp.get("sourceRoot") != str(regime_root.resolve()) or
                stamp.get("candidateSha") !=
                getattr(args, "_prepared_regime_candidate_sha", None) or
                stamp.get("fixtureSourceFingerprint") !=
                receipt["fixtureSourceFingerprint"] or
                stamp.get("contentSha256") != _replay_template_digest(template)):
            raise RuntimeError("replay template identity drifted before restore")
    # Preserve the source root and every prior probe. Each regime receives a
    # uniquely named clone of the stamped template and keeps it for read-back.
    marker = _strict_json((regime_root / ".cctally-soak-normalized.json").read_bytes())
    if marker != {
        "schemaVersion": 1, "root": str(regime_root.resolve()),
        "fixtureSourceFingerprint": receipt["fixtureSourceFingerprint"],
    } or regime_root.is_symlink():
        raise ValueError("regime source clone marker mismatch before staging")
    probe_root = template.parent / f"probe-{name}-root"
    if probe_root.exists() or probe_root.is_symlink():
        raise ValueError(f"regime probe root already exists: {probe_root}")
    shutil.copytree(template, probe_root, copy_function=_clone_or_copy2)
    preparation = _prepare_regime_clone(
        args, name, probe_root, template, checkout,
        receipt["fixtureSourceFingerprint"],
    )
    arm_seconds = QUIET_ARM_SECONDS.get(name)
    arm_before = None
    if arm_seconds is not None:
        problems = _quiet_arm_admission_problems(probe_root / "data", arm_seconds)
        if problems:
            raise RuntimeError(f"{name} arm admission refused: " + "; ".join(problems))
        arm_before = _retention_durable_state(probe_root / "data")
    command = [
        sys.executable, str(checkout / "bench" / "dashboard-soak.py"),
        "--root", str(probe_root),
        "--fixture-copy", str(args.fixture_copy),
        "--checkout", str(checkout), "--execute-regime", name,
        "--duration-seconds", str(args.duration_seconds),
        "--quiet-seconds", str(args.quiet_seconds),
        "--sample-seconds", str(args.sample_seconds),
        "--sync-interval", str(args.sync_interval),
        "--reuse-prepared-root",
    ]
    tier = _template_tier(stamp_path)
    if tier is not None:
        command.extend(["--regime-tier", tier])
    raw_dir = pathlib.Path(args.output).parent / "raw"
    measurement_path = raw_dir / f"{name}-measurements.json"
    command.extend(["--measurement-output", str(measurement_path)])
    diagnostic_path = None
    if name == "idle":
        diagnostic_path = raw_dir / "idle-initial-sync-diagnostics.json"
        command.extend(["--diagnostic-output", str(diagnostic_path)])
    result = _evidence_execution(command, cwd=checkout)
    if result["command"]["exitCode"] != 0:
        failure_path = pathlib.Path(args.output).parent / "raw" / (
            f"{name}-failed-probe.json")
        _write_raw_artifact(failure_path, {
            "schemaVersion": 1,
            "name": name,
            "replayProvenance": str(stamp_path) if stamp_path else None,
            "diagnostics": str(diagnostic_path) if diagnostic_path else None,
            "probe": result,
        })
        raise RuntimeError(
            f"{name} evidence probe failed: {result['execution']['stderr'][-2000:]}"
            f"; failed-probe record: {failure_path}"
            + (f"; initial-sync diagnostics: {diagnostic_path}"
               if diagnostic_path and diagnostic_path.exists() else ""))
    metrics, measurement_sha = _read_probe_measurements(measurement_path)
    result["measurementDocument"] = {
        "path": measurement_path.relative_to(raw_dir.parent).as_posix(),
        "sha256": measurement_sha}
    metrics["coldPreparation"] = preparation
    if arm_before is not None:
        # A retention operation during the arm moves the durable stamp or the
        # reclaim record's op_seq; either invalidates the arm (protocol 3).
        arm_after = _retention_durable_state(probe_root / "data")
        metrics["armRetention"] = {
            "armSeconds": arm_seconds, "before": arm_before, "after": arm_after}
        if (arm_after.get("lastPruneAt") != arm_before.get("lastPruneAt")
                or arm_after.get("opSeq") != arm_before.get("opSeq")):
            raise RuntimeError(f"{name} arm ran retention maintenance; invalid")
    result["provenance"] = {
        "host": receipt["measurementHost"],
        "fixtureSourceFingerprint": receipt["fixtureSourceFingerprint"],
        "startedAt": result.pop("startedAt"),
        "finishedAt": result.pop("finishedAt"),
        "command": result.pop("command"),
    }
    result["measurements"] = metrics
    return result


def _copy_sqlite_fixture(source: pathlib.Path, target: pathlib.Path) -> None:
    shutil.copy2(source, target)
    for suffix in ("-wal", "-shm"):
        sidecar = pathlib.Path(f"{source}{suffix}")
        if sidecar.is_file():
            shutil.copy2(sidecar, pathlib.Path(f"{target}{suffix}"))


def _sqlite_upgrade_state(path: pathlib.Path) -> tuple[int, int, bool]:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        has_migrations = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='schema_migrations'"
        ).fetchone() is not None
        applied = int(conn.execute(
            "SELECT COUNT(*) FROM schema_migrations"
        ).fetchone()[0]) if has_migrations else 0
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    return version, applied, integrity


def _retained_population(path: pathlib.Path) -> dict:
    """Every row of every ordinary table, as a multiset of value tuples per
    table with its column names (#857 review-F3). Virtual tables and their
    shadow tables are an index over other rows, never retained data; SQLite
    itself names both kinds (`PRAGMA table_list` types `virtual` and
    `shadow`), so an ordinary table whose name merely shares a virtual
    table's prefix is still counted (review F21)."""
    if sqlite3.sqlite_version_info < (3, 37, 0):
        # An unknown pragma returns no rows, which would count nothing.
        raise RuntimeError("PRAGMA table_list needs SQLite 3.37 or newer, "
                           f"not {sqlite3.sqlite_version}")
    with contextlib.closing(sqlite3.connect(
            f"file:{urllib.parse.quote(str(path))}?mode=ro", uri=True)) as conn:
        names = [row[1] for row in conn.execute("PRAGMA main.table_list")
                 if row[2] == "table" and not row[1].startswith("sqlite_")]
        population = {}
        for name in names:
            quoted = '"' + name.replace('"', '""') + '"'
            columns = [row[1] for row in conn.execute(
                f"PRAGMA table_info({quoted})")]
            rows = collections.Counter(
                tuple(row) for row in conn.execute(f"SELECT * FROM {quoted}"))
            population[name] = {"columns": columns, "rows": rows}
    return population


#: Tables an upgrade legitimately empties because the candidate re-derives
#: their rows elsewhere. Each is named with its reason, recorded in the
#: receipt with its pre-upgrade row count, and never chosen at run time.
UPGRADE_REDERIVED_TABLES = {
    "cache-044": {
        "conversation_sessions": (
            "cache.db's conversation tables are permanently empty shells "
            "since the conversations.db split; sessions re-derive there"),
    },
    "conversations-009": {},
}
#: Where each declared table's rows re-derive (review F20): the probe gives
#: every pre-upgrade row a Claude source naming its key, and after the
#: upgrade each key must be present in the destination table, or the
#: declaration would hide a loss rather than name a re-derivation.
UPGRADE_REDERIVED_DESTINATIONS = {
    "cache-044": {
        "conversation_sessions": ("conversations.db", "conversation_sessions",
                                  "session_id"),
    },
}


def _write_rederived_sources(root: pathlib.Path, rows, columns) -> list:
    """One Claude transcript per pre-upgrade session row (a user message and
    its reply at the row's start), so the upgraded install can re-derive it."""
    project = root / "claude" / "projects" / "-bench-upgrade-rederived"
    project.mkdir(parents=True, exist_ok=True)
    keys = []
    for row in rows:
        values = dict(zip(columns, row))
        session = values["session_id"]
        stamp = values.get("started_utc") or "2026-08-01T00:00:00Z"
        lines = [
            {"type": "user", "uuid": f"{session}-u", "parentUuid": None,
             "sessionId": session, "timestamp": stamp, "cwd": "/bench/upgrade",
             "message": {"role": "user", "content": f"rederive {session}"}},
            {"type": "assistant", "uuid": f"{session}-a",
             "parentUuid": f"{session}-u", "sessionId": session,
             "timestamp": stamp, "cwd": "/bench/upgrade",
             "requestId": f"request-{session}",
             "message": {"id": f"message-{session}", "role": "assistant",
                         "model": "claude-sonnet-4-5-20250929",
                         "content": [{"type": "text", "text": "ok"}],
                         "usage": {"input_tokens": 1, "output_tokens": 1,
                                   "cache_read_input_tokens": 0,
                                   "cache_creation_input_tokens": 0}}},
        ]
        (project / f"{session}.jsonl").write_text(
            "".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines))
        keys.append(session)
    return sorted(keys)


def _rederived_presence(data_dir: pathlib.Path, destinations: dict,
                        expected: dict) -> dict:
    """For each declared table, which expected keys its destination holds."""
    out = {}
    for table, (database, destination, column) in destinations.items():
        keys = expected.get(table) or []
        path = data_dir / database
        found = set()
        if path.exists():
            with contextlib.closing(sqlite3.connect(
                    f"file:{urllib.parse.quote(str(path))}?mode=ro", uri=True)) as conn:
                found = {row[0] for row in conn.execute(
                    f'SELECT "{column}" FROM "{destination}"')}
        out[table] = {"destination": f"{database}:{destination}",
                      "expected": list(keys),
                      "missing": sorted(set(keys) - found)}
    return out


def _upgrade_regressions(before: dict, after_path: pathlib.Path, *,
                         rederived=None) -> dict:
    """Retained rows the upgrade lost or changed: each pre-upgrade row,
    projected onto its columns that survive the upgrade, must still be in the
    upgraded table. A dropped table loses every row; a value change counts
    once, as the old row missing. The count is computed from the stores, so
    an upgrade that loses data cannot report zero (#857 review-F3)."""
    after = _retained_population(after_path)
    rederived = dict(rederived or {})
    lost: dict[str, int] = {}
    excluded: dict[str, int] = {}
    for table, entry in sorted(before.items()):
        old_rows = entry["rows"]
        if not old_rows:
            continue
        if table in rederived:
            excluded[table] = sum(old_rows.values())
            continue
        upgraded = after.get(table)
        if upgraded is None:
            lost[table] = sum(old_rows.values())
            continue
        kept = [index for index, column in enumerate(upgraded["columns"])
                if column in entry["columns"]]
        positions = [entry["columns"].index(upgraded["columns"][index])
                     for index in kept]
        projected_old = collections.Counter()
        for row, count in old_rows.items():
            projected_old[tuple(row[position] for position in positions)] += count
        projected_new = collections.Counter()
        for row, count in upgraded["rows"].items():
            projected_new[tuple(row[index] for index in kept)] += count
        missing = sum((projected_old - projected_new).values())
        if missing:
            lost[table] = missing
    return {"regressionCount": sum(lost.values()), "lostRowsByTable": lost,
            "rederivedTables": excluded,
            "retainedRows": sum(sum(entry["rows"].values())
                                for table, entry in before.items()
                                if table not in rederived)}


def _run_upgrade_probe(args, name: str, *, after_upgrade=None) -> dict:
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    fixture_name, database_name = {
        "cache-044": ("045_conversation_render_revision_columns", "cache.db"),
        "conversations-009": (
            "conversations_010_codex_conversation_source_file_identity",
            "conversations.db",
        ),
    }[name]
    source = (checkout / "tests" / "fixtures" / "migrations" /
              "per-migration" / fixture_name / "pre.sqlite")
    if not source.is_file():
        raise RuntimeError(f"{name} upgrade fixture is missing: {source}")
    temporary_parent = getattr(args, "upgrade_temp_parent", None)
    with tempfile.TemporaryDirectory(
        prefix=f"cctally-{name}-", dir=temporary_parent,
    ) as temporary:
        root = pathlib.Path(temporary)
        data_dir = root / "data"
        data_dir.mkdir()
        (root / "claude" / "projects").mkdir(parents=True)
        (root / "codex-evidence" / "sessions").mkdir(parents=True)
        (root / "home").mkdir()
        target = data_dir / database_name
        _copy_sqlite_fixture(source, target)
        before_version, before_applied, before_ok = _sqlite_upgrade_state(target)
        retained = _retained_population(target)
        destinations = UPGRADE_REDERIVED_DESTINATIONS.get(name, {})
        expected_keys = {
            table: _write_rederived_sources(
                root, retained[table]["rows"], retained[table]["columns"])
            for table in destinations if retained.get(table, {}).get("rows")}
        env = _fixture_env(root, production_shaped=True)
        command = [sys.executable, str(checkout / "bin" / "cctally"),
                   "cache-sync", "--source", "all"]
        result = _evidence_execution(command, cwd=checkout, env=env)
        if after_upgrade is not None:
            # Test controls inject retained-row or value loss here.
            after_upgrade(target)
        after_version, after_applied, after_ok = _sqlite_upgrade_state(target)
        regressions = (_upgrade_regressions(
            retained, target, rederived=UPGRADE_REDERIVED_TABLES[name])
            if result["command"]["exitCode"] == 0 else None)
        rederived_presence = _rederived_presence(
            data_dir, destinations, expected_keys)
    if result["command"]["exitCode"] != 0:
        raise RuntimeError(
            f"{name} upgrade probe failed: {result['execution']['stderr'][-2000:]}")
    result["provenance"] = {
        "host": socket.gethostname(),
        "fixtureSourceFingerprint": _fixture_source_fingerprint(
            pathlib.Path(args.fixture_copy)),
        "startedAt": result.pop("startedAt"),
        "finishedAt": result.pop("finishedAt"),
        "command": result.pop("command"),
    }
    result["measurements"] = {
        "schemaBefore": before_version,
        "schemaAfter": after_version,
        "migrationAppliedCount": after_applied - before_applied,
        "integrityCheckOk": before_ok and after_ok,
        "regressionCount": regressions["regressionCount"],
        "lostRowsByTable": regressions["lostRowsByTable"],
        "rederivedTables": regressions["rederivedTables"],
        "rederivedPresence": rederived_presence,
        "retainedRows": regressions["retainedRows"],
        "durationMs": result["execution"]["durationMs"],
    }
    return result


def _write_raw_artifact(path: pathlib.Path, artifact: dict) -> dict:
    payload = (json.dumps(artifact, indent=2, sort_keys=True,
                          allow_nan=False) + "\n").encode()
    with path.open("xb") as handle:
        handle.write(payload)
    return {
        "path": path.relative_to(path.parent.parent).as_posix(),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


def _candidate_tree_identity_problem(
    checkout: pathlib.Path, candidate_sha: str,
) -> str | None:
    """Compare materialized candidate bytes to a named commit, not runner HEAD."""
    if not re.fullmatch(r"[0-9a-f]{40}", candidate_sha):
        return "candidate SHA must be a full 40-character commit ID"
    commit = subprocess.run(
        ["git", "cat-file", "-e", f"{candidate_sha}^{{commit}}"],
        cwd=checkout, capture_output=True,
    )
    if commit.returncode != 0:
        return "candidate commit is unavailable in the runner checkout"
    tracked = subprocess.run(
        ["git", "diff", "--quiet", "--no-ext-diff", candidate_sha,
         "--", "."],
        cwd=checkout, capture_output=True,
    )
    if tracked.returncode != 0:
        return "materialized candidate tree differs from the named commit"
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=checkout, capture_output=True,
    )
    if untracked.returncode != 0:
        return "candidate untracked-file check failed"
    if untracked.stdout:
        return "materialized candidate tree has untracked files"
    return None


def _prepare_retention_prepass_root(args, fingerprint: str) -> None:
    """Normalize the copied root before its single recorded due retention."""
    source = pathlib.Path(args.fixture_copy).expanduser().resolve()
    root = pathlib.Path(args.root).expanduser().resolve()
    if _fixture_source_fingerprint(source) != fingerprint:
        raise RuntimeError("operator fixture changed before clone preparation")
    _prepare_fixture(root, source, args.scale, args.seed)
    if _fixture_source_fingerprint(source) != fingerprint:
        raise RuntimeError("operator fixture changed during clone preparation")
    binary = pathlib.Path(args.checkout or REPO).expanduser().resolve() / "bin" / "cctally"
    env = _fixture_env(root, production_shaped=True)
    _set_offline_config(env, binary)
    _prepare_isolated_frontier_hooks(binary, root)
    # #888 S1 §4.6: `producerDirect` reuses this root, so the prepass's
    # first stats rebuild is its `statsRebuild` (run_soak reads it here).
    args.prepared_stats_rebuild = _initialize_deferred_retention_clone(
        binary, env, root / "data", fingerprint)
    if not _prepared_clone_matches(root, fingerprint):
        raise RuntimeError("prepass clone normalization is incomplete")


def _r20_sweep_end(job, start: dt.datetime) -> dt.datetime:
    """The last hypothetical R20 visit the sweep considers (§4.12 step 1):
    inside a job, its deadline less the teardown allowance and the stated
    estimate of the producer's work after R20; without a job, the start."""
    if not isinstance(job, _LongJob):
        return start
    end = job.deadline - dt.timedelta(
        seconds=JOB_TEARDOWN_ALLOWANCE_SECONDS
        + R20_REMAINING_PRODUCER_ESTIMATE_SECONDS)
    return max(start, end)


def _producer_output_problems(evidence_dir: pathlib.Path, p0_path: pathlib.Path,
                              p0_sha: str, bundle: dict) -> "list[str]":
    """§4.6 producer-output validation before the record: `p0.json` and
    every raw document the manifest names re-read against their digests,
    and every regime's measurement file present and digested."""
    problems = []
    if _sha256_path(p0_path) != p0_sha:
        problems.append(f"{p0_path} changed after it was written")
    references = [("retention-when-due", bundle["retentionWhenDue"]),
                  *bundle["regimes"].items(),
                  *bundle["priorSchemaUpgrades"].items()]
    for name, reference in references:
        path = evidence_dir / reference["path"]
        if _sha256_path(path) != reference["sha256"]:
            problems.append(f"{name} raw document {path} changed")
    for name, reference in bundle["regimes"].items():
        artifact = _strict_json((evidence_dir / reference["path"]).read_bytes())
        document = artifact.get("measurementDocument")
        if not isinstance(document, dict):
            problems.append(f"{name} has no measurement document")
        elif _sha256_path(evidence_dir / document["path"]) != document["sha256"]:
            problems.append(f"{name} measurement document changed")
    return problems


def _produce_evidence(args, candidate_sha: str) -> pathlib.Path:
    """#888 S1 §4.6, §4.12: the evidence producer. In order: the sibling
    layout check (before anything is created), the prepass, P0 written to
    `p0.json`, the R20 census sweep and wait, the recheck and the due pass
    at the visit, the template staged from the R20 root, the
    `producerDirect` soak, the full and small regime tiers, the upgrade
    probes, the manifest, the producer-output validation, the producer
    record and the job record's bindings. `--rehearsal` (without
    `--small-pipeline`) is the non-certifying `smallFixtureTrial` route on
    the supplied fixture; a certifying run needs a job and an F44 receipt."""
    small_pipeline = bool(getattr(args, "small_pipeline", False))
    trial = small_pipeline or bool(getattr(args, "rehearsal", False))
    if not args.fixture_copy and not small_pipeline:
        raise ValueError("--produce-evidence requires --fixture-copy")
    if not args.output:
        raise ValueError("--produce-evidence requires --output manifest path")
    if args.baseline_ref != PRE_EPIC_BASELINE:
        raise ValueError(
            f"--produce-evidence requires baseline {PRE_EPIC_BASELINE}")
    output = pathlib.Path(args.output).expanduser().resolve()
    evidence_dir = output.parent
    raw_dir = evidence_dir / "raw"
    root = pathlib.Path(args.root).expanduser().resolve()
    p0_path = evidence_dir / "p0.json"
    record_path = output.with_name(output.stem + ".producer-record.json")
    if output.exists() or raw_dir.exists():
        raise ValueError("evidence output or raw directory already exists")
    # §4.12 step 5: the root and the evidence directory are siblings;
    # neither may contain the other, refused before either is created.
    _require_disjoint_paths(
        inputs=[args.fixture_copy] if args.fixture_copy else [],
        outputs=[output, raw_dir, p0_path, record_path],
        output_dirs=[root, evidence_dir])
    job = _active_job()
    job = job if isinstance(job, _LongJob) else None
    if not trial and job is None:
        raise ValueError("a certifying producer runs inside a job: pass "
                         "--job-deadline, --job-min-seconds and --work-root")
    f44_receipt, f44_sha = None, None
    if getattr(args, "fixture_receipt", None) is not None:
        f44_receipt, f44_sha = _load_fixture_receipt(
            args.fixture_receipt, args.fixture_copy, rehearsal=trial)
    elif not small_pipeline:
        raise ValueError("--produce-evidence requires --fixture-receipt "
                         "(the F44 receipt)")
    evidence_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir()

    if small_pipeline:
        trial_source, _trial_root, _trial_fingerprint = _prepare_small_fixture(
            args, label="trial")
        args.fixture_copy = trial_source

    fingerprint = _fixture_source_fingerprint(args.fixture_copy)
    if (not trial and
            (pathlib.Path(args.fixture_copy).expanduser().resolve() / "data" /
             "conversations.db").stat().st_size < MIN_PRODUCTION_CONVERSATION_BYTES):
        raise ValueError("full-size evidence requires a multi-GB conversation copy")
    host = socket.gethostname()
    _prepare_retention_prepass_root(args, fingerprint)
    # §4.6: P0 is the candidate's population as the prepass left it, on disk
    # before R20 changes the producer root.
    p0 = _population_capture(root / "data", root)
    empty = [provider for provider, _table in _POPULATION_TABLES
             if not p0["totals"].get(provider)]
    if empty:
        raise ValueError("P0 is empty for " + ", ".join(empty))
    p0_sha = _create_exclusive_json(p0_path, p0)
    if job is not None:
        job.record_output(p0_path, p0_sha)
    # §4.12 steps 1-2: the census sweep chooses the visit; the pass waits
    # for it and rechecks the census there before deleting anything.
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    sweep_start = dt.datetime.now(dt.timezone.utc)
    schedule = _r20_census_schedule(
        checkout, _fixture_env(root, production_shaped=True), root / "data",
        start=sweep_start, end=_r20_sweep_end(job, sweep_start))
    retention_receipt = {"measurementHost": host,
                         "fixtureSourceFingerprint": fingerprint}
    retention_probe = _run_retention_when_due(
        args, retention_receipt, schedule=schedule)
    retention_metrics = retention_probe["measurements"]
    _validate_external_metrics("retention", "retention-when-due", retention_metrics)

    def envelope(kind: str, name: str, probe: dict, tier: str) -> dict:
        artifact = {
            "schemaVersion": 1,
            "kind": kind,
            "name": name,
            "fixtureTier": tier,
            "candidateSha": candidate_sha,
            "baselineSha": PRE_EPIC_BASELINE,
            "provenance": probe["provenance"],
            "execution": probe["execution"],
            "measurements": probe["measurements"],
        }
        if probe.get("measurementDocument") is not None:
            artifact["measurementDocument"] = probe["measurementDocument"]
        _validate_external_metrics(kind, name, artifact["measurements"])
        return artifact

    # Persist the retention evidence before anything else can fail, so a
    # later failure cannot discard the one recorded due retention.
    retention_ref = _write_raw_artifact(
        raw_dir / "retention-when-due.json",
        envelope("retention", "retention-when-due", retention_probe, "fullSize"))
    # §4.12 step 4: the template is the R20 root's state, staged with its
    # dashboard stopped and before the direct soak's recovery can change it.
    _stage_regime_template(root, args, fingerprint=fingerprint,
                           candidate_sha=candidate_sha)
    args.reuse_prepared_root = True
    direct = run_soak(args, role="producerDirect")
    if (direct.get("fixtureSourceFingerprint") != fingerprint or
            fingerprint != _fixture_source_fingerprint(args.fixture_copy)):
        raise RuntimeError("direct soak fixture fingerprint is missing or changed")
    if direct.get("measurementHost") != host:
        raise RuntimeError("direct soak host provenance is inconsistent")
    direct_problems = (_paired_quiet_problems(direct, None)
                       + _stats_rebuild_problems(direct.get("statsRebuild")))
    if direct_problems:
        raise RuntimeError("the producer's direct soak is invalid: "
                           + "; ".join(direct_problems))
    # The observed protocol-2 values, never the #857 prepass's literals.
    direct["retention"] = {
        "protocol": retention_metrics["protocol"],
        "days": retention_metrics["days"],
        "dueGroups": retention_metrics["census"]["groupCount"],
        "verified": not _retention_when_due_problems(retention_metrics),
    }

    regimes = {}
    regime_probes = {}

    def produce_tier(tier_args, receipt, names, tier):
        try:
            for name in names:
                probe = _run_evidence_probe(tier_args, name, receipt)
                regime_probes[name] = probe
                filename = re.sub(
                    r"(?<!^)(?=[A-Z])", "-", name).lower() + ".json"
                regimes[name] = _write_raw_artifact(
                    raw_dir / filename, envelope("regime", name, probe, tier))
        except Exception as exc:
            stamp = getattr(tier_args, "_prepared_regime_stamp", None)
            if stamp is not None:
                raise RuntimeError(
                    f"{exc}; exact replay template preserved at "
                    f"{tier_args._prepared_regime_template}; provenance: {stamp}"
                ) from exc
            raise

    produce_tier(args, direct, FULL_SIZE_REGIMES, "fullSize")
    small_source, small_root, small_fingerprint = _prepare_small_fixture(args)
    _validate_tier_fingerprints({
        "fullSize": fingerprint, "smallFixture": small_fingerprint,
    }, fingerprint)
    small_args = argparse.Namespace(**vars(args))
    small_args.root = str(small_root)
    small_args.fixture_copy = small_source
    small_args.regime_tier = "small"
    small_receipt = {
        "measurementHost": direct["measurementHost"],
        "fixtureSourceFingerprint": small_fingerprint,
    }
    _stage_regime_template(small_root, small_args,
                           fingerprint=small_fingerprint,
                           candidate_sha=candidate_sha)
    produce_tier(small_args, small_receipt, SMALL_FIXTURE_REGIMES, "smallFixture")
    _validate_regime_execution_matrix(regime_probes)
    upgrades = {}
    for name in ("cache-044", "conversations-009"):
        upgrades[name] = _write_raw_artifact(
            raw_dir / f"{name}.json",
            envelope("upgrade", name, _run_upgrade_probe(args, name), "fullSize"))
    bundle = {
        "schemaVersion": 1,
        "candidateSha": candidate_sha,
        "baselineSha": PRE_EPIC_BASELINE,
        "fixtureSourceFingerprint": fingerprint,
        "fixtureTiers": {"fullSize": fingerprint,
                         "smallFixture": small_fingerprint},
        "pipelineMode": ("smallFixtureTrial" if trial
                         else "fullSizeCertification"),
        "retentionWhenDue": retention_ref,
        "regimes": regimes,
        "priorSchemaUpgrades": upgrades,
    }
    _merge_gate_evidence(direct, bundle, candidate_sha, evidence_dir)
    manifest_sha = _create_exclusive(output, (json.dumps(
        bundle, indent=2, sort_keys=True) + "\n").encode())
    if job is not None:
        job.record_output(output, manifest_sha)
    problems = _producer_output_problems(evidence_dir, p0_path, p0_sha, bundle)
    if problems:
        raise RuntimeError("producer output validation failed: "
                           + "; ".join(problems))
    if job is None or f44_sha is None:
        # The consumer binds a producer record through the producer's job
        # record and the F44 receipt (§4.6), so a run outside a job (a
        # rehearsal or --small-pipeline) writes none.
        return output
    probes = {}
    for name, probe in sorted(regime_probes.items()):
        document = probe["measurementDocument"]
        probes[name] = {"measurementFile": str(evidence_dir / document["path"]),
                        "sha256": document["sha256"]}
    record = {
        "schemaVersion": 1, "kind": PRODUCER_RECORD_KIND,
        "jobId": job.job_id,
        "manifest": {"path": str(output), "sha256": manifest_sha},
        "p0": {"path": str(p0_path), "sha256": p0_sha,
               "digest": p0["digest"]},
        "parserDelta": _parser_delta(f44_receipt.get("r0") or {}, p0),
        "fixtureReceiptSha256": f44_sha,
        "candidateSha": candidate_sha,
        "certifying": not trial,
        "r20Schedule": {**schedule,
                        "recheck": retention_metrics.get("r20Recheck"),
                        "statedBoundSeconds":
                            retention_metrics["statedBoundSeconds"],
                        "setupBoundSeconds":
                            retention_metrics.get("setupBoundSeconds")},
        "directSoak": {"regimeQuiet": direct.get("regimeQuiet"),
                       "statsRebuild": direct.get("statsRebuild")},
        "probes": probes,
    }
    job.record_output(record_path, _write_producer_record(record_path, record))
    return output


def _evidence_number(metrics: dict, field: str, minimum: float,
                     maximum: float | None = None, *, integer=False) -> float:
    value = metrics.get(field)
    try:
        finite = math.isfinite(value) if isinstance(value, (int, float)) else False
    except OverflowError:
        finite = False
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not finite or value < minimum
            or (maximum is not None and value > maximum)
            or (integer and not isinstance(value, int))):
        raise ValueError(f"measurement {field} is missing, nonfinite or outside "
                         f"[{minimum}, {maximum if maximum is not None else '∞'}]")
    return value


def _validate_tier_fingerprints(tiers: dict, full_fingerprint: str) -> str:
    def valid(value):
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
    if (not isinstance(tiers, dict) or
            set(tiers) != {"fullSize", "smallFixture"} or
            not valid(tiers.get("fullSize")) or
            tiers["fullSize"] != full_fingerprint):
        raise ValueError("full-size fixture fingerprint mismatch")
    small = tiers["smallFixture"]
    if not valid(small) or small == full_fingerprint:
        raise ValueError("small fixture fingerprint is missing or duplicates full size")
    return small


def _ordered_int_sequence_problem(label: str, seqs, *, after=None) -> "str | None":
    """A ring's sequence numbers must be distinct, contiguous and, when
    ``after`` is given, start right after it (nothing evicted unseen)."""
    if not seqs:
        return f"{label} is empty"
    if any(type(seq) is not int for seq in seqs):
        return f"{label} has a non-integer sequence number"
    ordered = sorted(seqs)
    if len(set(ordered)) != len(ordered):
        return f"{label} repeats a sequence number"
    if ordered != list(range(ordered[0], ordered[0] + len(ordered))):
        return f"{label} has a sequence gap"
    if after is not None and ordered[0] != after + 1:
        return f"{label} does not start right after {after}"
    return None


def _recompute_live_series(diagnostics: dict) -> dict:
    """The gated values from the retained raw series alone, by the
    producer's own formulae (`_measure_active_regime`): every sampled and
    polled field, the retained-owner total from each sample's owner
    estimates, and, where the regime kept visibility facts (the active
    regimes), mutationToRenderMs and the observed events."""
    samples = diagnostics["samples"]
    polls = diagnostics["polls"]
    main = diagnostics["mainRecords"]
    conversation = diagnostics["conversationRecords"]
    full = [row for row in main
            if row.get("dispatch") == "full"
            and row.get("publication") == "final"
            and _finite_positive_series([row.get("duration_ns")])]
    builds = [float(row["duration_ns"]) / 1_000_000 for row in full]
    publish = [float(row["period_ns"]) / 1_000_000 for row in main
               if _finite_positive_series([row.get("period_ns")])]
    conversation_ms = [float(row["period_ns"]) / 1_000_000
                       for row in conversation
                       if _finite_positive_series([row.get("period_ns")])]
    main_duty = _cpu_duty(main)
    conversation_duty = _cpu_duty(conversation)
    owner_peaks: dict[str, int] = {}
    for row in samples:
        for owner, value in row["ownerEstimatedBytes"].items():
            owner_peaks[owner] = max(owner_peaks.get(owner, 0), int(value))
    recomputed = {
        "sampleCount": len(samples),
        "processCpuPercent": max(row["cpuPercent"] for row in samples),
        "processCpuPercentP99": nearest_rank_p99(
            row["cpuPercent"] for row in samples),
        "rssBytes": max(row["rssBytes"] for row in samples),
        "treeRssBytes": max(row["treeRssBytes"] for row in samples),
        "retainedOwnerBytes": sum(owner_peaks.values()),
        "apiP95Ms": percentile([row["latencyMs"] for row in polls], 0.95),
        "combinedCpuDuty": (None if main_duty is None
                            or conversation_duty is None
                            else main_duty + conversation_duty),
        "fullBuildP50Ms": percentile(builds, 0.50),
        "fullBuildP95Ms": percentile(builds, 0.95),
        "publishP95Ms": percentile(publish, 0.95),
        "publishMaxMs": max(publish, default=None),
        "conversationPublishP95Ms": percentile(conversation_ms, 0.95),
        "conversationPublishMaxMs": max(conversation_ms, default=None),
    }
    if diagnostics.get("visibility") is not None:
        recomputed.update(_recompute_visibility(diagnostics))
    return recomputed


def _live_series_problems(metrics: dict) -> "list[str]":
    """#857 review-F4: recompute every gated value from the retained raw
    samples and reject a corrupted series independently of a green summary.

    Completeness and denominators are checked on their own, before any
    percentile: an edited or dropped poll can leave a p95 unchanged, so the
    poll sequence must be whole (0..n-1, n = the recorded poll count) and
    every sample must point at the poll it was taken with and carry that
    poll's latency; each tick ring must be contiguous (the main ring from
    the first tick after the stimulus); every period is a positive
    denominator. Only then are the values recomputed and compared."""
    diagnostics = metrics.get("liveDiagnostics")
    if not isinstance(diagnostics, dict):
        return ["liveDiagnostics is missing"]
    problems = []
    samples = diagnostics.get("samples")
    polls = diagnostics.get("polls")
    main = diagnostics.get("mainRecords")
    conversation = diagnostics.get("conversationRecords")
    for label, value in (("samples", samples), ("polls", polls),
                         ("mainRecords", main),
                         ("conversationRecords", conversation)):
        if not isinstance(value, list) or not all(
                isinstance(row, dict) for row in value):
            problems.append(f"{label} is missing or malformed")
    if problems:
        return problems
    poll_count = diagnostics.get("pollCount")
    if type(poll_count) is not int or poll_count != len(polls):
        problems.append("poll count does not match the retained polls")
    if [row.get("seq") for row in polls] != list(range(len(polls))):
        problems.append("poll sequence is incomplete or reordered")
    if not _finite_positive_series([row.get("latencyMs") for row in polls]):
        problems.append("a poll latency is missing or non-finite")
    for index, row in enumerate(samples):
        if not (_finite_nonnegative(row.get("rssBytes"))
                and _finite_nonnegative(row.get("treeRssBytes"))
                and float(row["treeRssBytes"]) >= float(row["rssBytes"])
                and _finite_nonnegative(row.get("cpuPercent"))):
            problems.append(f"sample {index} is missing RSS, tree RSS or CPU")
            continue
        owners = row.get("ownerEstimatedBytes")
        if not (isinstance(owners, dict) and owners and all(
                type(value) is int and value >= 0 for value in owners.values())):
            problems.append(f"sample {index} is missing its owner estimates")
            continue
        seq = row.get("pollSeq")
        if (type(seq) is not int or not 0 <= seq < len(polls)
                or polls[seq].get("latencyMs") != row.get("apiLatencyMs")):
            problems.append(f"sample {index} does not match its poll")
    initial = diagnostics.get("initialTickSeq")
    gap = _ordered_int_sequence_problem(
        "main tick ring", [row.get("seq") for row in main],
        after=initial if type(initial) is int else None)
    if gap:
        problems.append(gap)
    gap = _ordered_int_sequence_problem(
        "conversation ring", [row.get("seq") for row in conversation])
    if gap:
        problems.append(gap)
    visibility = diagnostics.get("visibility")
    if visibility is not None:
        if not (isinstance(visibility, dict)
                and isinstance(visibility.get("providers"), list)
                and visibility["providers"]
                and all(type((visibility.get(key) or {}).get(p)) is int
                        for key in ("before", "initialIds")
                        for p in visibility["providers"])):
            problems.append("the visibility facts are malformed")
        else:
            elapsed = [row.get("elapsedMs") for row in polls]
            if not all(_finite_nonnegative(value) for value in elapsed) or any(
                    b < a for a, b in zip(elapsed, elapsed[1:])):
                problems.append("poll elapsed times are missing or go backwards")
    for label, rows in (("main", main), ("conversation", conversation)):
        for row in rows:
            period = row.get("period_ns")
            if period is not None and not (type(period) is int and period > 0):
                problems.append(f"a {label} record has a non-positive period")
                break
            cpu = row.get("cpu_ns")
            if cpu is not None and not (type(cpu) is int and cpu >= 0):
                problems.append(f"a {label} record has a negative CPU time")
                break
            # #862 F1.4: the catch-up charge enters the main duty numerator.
            catch_up = row.get("catch_up_cpu_ns")
            if catch_up is not None and not (
                    type(catch_up) is int and catch_up >= 0):
                problems.append(
                    f"a {label} record has a malformed catch-up CPU time")
                break
    if problems:
        return problems
    try:
        recomputed = _recompute_live_series(diagnostics)
    except (KeyError, TypeError, ValueError) as exc:
        return [f"the raw series cannot be recomputed: {exc}"]
    for field, value in recomputed.items():
        reported = metrics.get(field)
        if value is None or reported is None:
            if value != reported:
                problems.append(f"{field} {reported!r} is not the recomputed {value!r}")
        elif not math.isclose(float(reported), float(value),
                              rel_tol=1e-12, abs_tol=1e-9):
            problems.append(f"{field} {reported!r} is not the recomputed {value!r}")
    return problems


def _arm_retention_ring_problems(ring_rows) -> "list[str]":
    """#862 §9.1 R20 protocol 3: a quiet measurement arm is invalid if its
    retained maintenance ring shows any retention delete or reclaim phase.
    The validator recomputes this from the retained rows, never trusting the
    producer's list."""
    seen = set()
    problems = []
    for row in ring_rows or ():
        if not isinstance(row, dict):
            continue
        key = (row.get("seq"), row.get("phase"))
        if row.get("phase") in ("delete", "reclaim") and key not in seen:
            seen.add(key)
            problems.append(
                f"the arm's maintenance ring shows a retention "
                f"{row.get('phase')} phase (seq {row.get('seq')})")
    return problems


def _ring_evidence_problems(ring_rows, reported) -> "list[str]":
    """The arm's ring verdict recomputed from its retained rows; a missing
    ring, or a reported list that is not the recomputed one, fails."""
    if not isinstance(ring_rows, list):
        return ["the arm's maintenance ring is not retained"]
    recomputed = _arm_retention_ring_problems(ring_rows)
    if list(reported or ()) != recomputed:
        return ["the reported ring problems are not the retained ring's"] + recomputed
    return recomputed


@functools.lru_cache(maxsize=1)
def _current_schema_heads() -> dict[str, tuple[int, int]]:
    """(prior schema, current head) per upgrade artifact.

    The current heads are the registry lengths `_cctally_store._expected_head`
    uses, read from this soak's own tree: evidence production refuses any
    other checkout, so these are the heads its upgrade artifacts must reach.
    """
    db = _candidate_module(REPO, "_cctally_db")
    return {
        "cache-044": (44, len(db._CACHE_MIGRATIONS)),
        "conversations-009": (9, len(db._CONVERSATIONS_MIGRATIONS)),
    }


def _validate_external_metrics(kind: str, name: str, metrics: dict) -> None:
    """Bound measurements independently of any self-reported passed flag."""
    if not isinstance(metrics, dict):
        raise ValueError(f"{name} measurements are missing")

    def number(field, minimum=0, maximum=None, *, integer=False):
        return _evidence_number(metrics, field, minimum, maximum, integer=integer)

    def true(field):
        if metrics.get(field) is not True:
            raise ValueError(f"{name} measurement {field} is not true")

    if kind == "regime":
        run_id = metrics.get("measurementRunId")
        if (not isinstance(run_id, str) or len(run_id) != 64 or
                any(char not in "0123456789abcdef" for char in run_id)):
            raise ValueError(f"{name} measurementRunId is malformed")
        number("runtimeObservationCount", 1, integer=True)
        if "codexPruneSettle" in metrics:
            if name not in PRUNE_SETTLE_REGIMES:
                raise ValueError(f"{name} records codexPruneSettle but runs "
                                 "no preliminary soak")
            problems = _prune_settle_problems(metrics["codexPruneSettle"])
            if problems:
                raise ValueError(f"{name} codexPruneSettle: "
                                 + "; ".join(problems))

    if kind == "retention":
        # #862 §9.1 R20 protocol 2: verified from durable-state observations
        # (the #857 prepass's literal dueAtStart/ran/complete are gone).
        problems = _retention_when_due_problems(metrics)
        if problems:
            raise ValueError(f"{name}: " + "; ".join(problems))
        return

    if kind == "upgrade":
        before, current = _current_schema_heads()[name]
        number("schemaBefore", before, before, integer=True)
        number("schemaAfter", current, current, integer=True)
        number(
            "migrationAppliedCount", current - before, current - before,
            integer=True)
        # Computed from the stores' retained rows (#857 review-F3); a probe
        # that compared nothing proves nothing.
        number("retainedRows", 1, integer=True)
        number("regressionCount", 0, 0, integer=True)
        undeclared = set(metrics.get("rederivedTables") or {}) - set(
            UPGRADE_REDERIVED_TABLES.get(name, {}))
        if undeclared:
            raise ValueError(f"{name} measurement rederivedTables names "
                             f"undeclared tables {sorted(undeclared)}")
        # A declared table that held rows must show them re-derived.
        presence = metrics.get("rederivedPresence") or {}
        for table, count in (metrics.get("rederivedTables") or {}).items():
            entry = presence.get(table)
            if count and not (isinstance(entry, dict) and entry.get("expected")
                              and entry.get("missing") == []):
                raise ValueError(f"{name} measurement rederivedPresence does not "
                                 f"show {table} re-derived")
        number("durationMs", 0.001)
        true("integrityCheckOk")
    elif name == "idle":
        number("durationSeconds", QUIET_MIN_SECONDS)
        number("sampleCount", QUIET_MIN_SAMPLES, integer=True)
        number("cpuPercent", 0, IDLE_CPU_PERCENT_CEILING)
        number("tickCount", 4, integer=True)
        number("conversationPassCount", 4, integer=True)
        true("quiet")
        problems = _ring_evidence_problems(
            metrics.get("maintenanceRing"), metrics.get("retentionRingProblems"))
        if problems:
            raise ValueError(f"{name}: " + "; ".join(problems))
    elif name == "bothActive":
        # #857 keeps event visibility, RSS (now the concurrent tree series),
        # retained owners and API p95; #862 §9.1 gates the nine moved fields
        # again at their original ceilings, and a missing one fails. Every
        # gated value is then recomputed from the retained raw series, which
        # must be complete (#857 review-F4): the summary is never trusted.
        number("sampleCount", 4, integer=True)
        for field, limit in (
            ("rssBytes", PROCESS_CEILING_BYTES),
            ("treeRssBytes", PROCESS_CEILING_BYTES),
            ("retainedOwnerBytes", OWNER_TOTAL_CEILING_BYTES),
            ("apiP95Ms", API_P95_CEILING_MS),
        ):
            number(field, 0, limit)
        for provider in ("Claude", "Codex"):
            appended = number(f"appended{provider}Events", 1, integer=True)
            number(f"observed{provider}Events", appended, integer=True)
        if metrics.get("gatedFields") != list(BOTH_ACTIVE_GATED_FIELDS):
            raise ValueError(
                f"{name} measurement gatedFields is not the moved field list")
        for field, limit in BOTH_ACTIVE_GATED_FIELDS.items():
            if metrics.get(field) is None:
                raise ValueError(f"{name} gated measurement {field} is missing")
            number(field, 0, limit)
        problems = _live_series_problems(metrics)
        problems += _ring_evidence_problems(
            (metrics.get("liveDiagnostics") or {}).get("maintenanceRing"),
            metrics.get("retentionRingProblems"))
        if problems:
            raise ValueError(f"{name} raw series: " + "; ".join(problems))
    elif name == "sustained":
        problems = _sustained_problems(metrics)
        if problems:
            raise ValueError(f"{name}: " + "; ".join(problems))
    elif name in ("claudeActive", "codexActive"):
        number("sampleCount", 4, integer=True)
        # The maximum is reported, the nearest-rank p99 gated (#862,
        # operator decision 2026-11-23).
        number("processCpuPercent", 0)
        for field, limit in (
            ("processCpuPercentP99", PROCESS_CPU_PERCENT_CEILING),
            ("combinedCpuDuty", COMBINED_CPU_DUTY_CEILING),
            ("rssBytes", PROCESS_CEILING_BYTES),
            ("treeRssBytes", PROCESS_CEILING_BYTES),
            ("retainedOwnerBytes", OWNER_TOTAL_CEILING_BYTES),
            ("fullBuildP50Ms", FULL_BUILD_P50_CEILING_MS),
            ("fullBuildP95Ms", FULL_BUILD_P95_CEILING_MS),
            ("apiP95Ms", API_P95_CEILING_MS),
            ("publishP95Ms", PUBLISH_P95_CEILING_MS),
            ("conversationPublishP95Ms", CONVERSATION_P95_CEILING_MS),
            ("publishMaxMs", PUBLICATION_GAP_CEILING_MS),
            ("conversationPublishMaxMs", PUBLICATION_GAP_CEILING_MS),
            ("mutationToRenderMs", FRESHNESS_CEILING_MS),
        ):
            number(field, 0, limit)
        if name == "claudeActive":
            number("observedClaudeEvents", 1, integer=True)
        if name == "codexActive":
            number("observedCodexEvents", 1, integer=True)
    elif name in ("missingHook", "ineffectiveHook"):
        number("frontierExpirySeconds", 0.001, 120)
        number("fallbackRefreshCount", 1, integer=True)
        number("trustedFreshFrontierCount", 1, integer=True)
        number("untrustedStaleFrontierCount", 1, integer=True)
        number("observedMutationCount", 1, integer=True)
        number("mutationToRenderMs", 0, FRESHNESS_CEILING_MS)
        true("invalidHookRejected")
    elif name == "mutationRace":
        observed = number("observedMutationCount", 2, integer=True)
        number("renderedMutationCount", observed, observed, integer=True)
        number("lostUpdateCount", 0, 0, integer=True)
        number("mutationToRenderMs", 0, FRESHNESS_CEILING_MS)
    elif name == "pricingSkew":
        observed = number("priceMismatchCount", 1, integer=True)
        number("recalculatedCount", observed, observed, integer=True)
        number("maxCostErrorUsd", 0, 1e-9)
    elif name == "degradedConversation":
        number("degradedCount", 1, integer=True)
        number("recoveredCount", 1, integer=True)
        number("unavailableContentLeaks", 0, 0, integer=True)
        number("conversationPublishP95Ms", 0, CONVERSATION_P95_CEILING_MS)
    elif name == "requestOverload":
        request_count = number("requestCount", 65, integer=True)
        number("maxConcurrentRequests", 65, request_count, integer=True)
        number("overloadCount", 1, request_count, integer=True)
        number("recoveredCount", 1, integer=True)
        number("unexpectedErrorCount", 0, 0, integer=True)
        number("peakRequestThreads", 1, 96, integer=True)
        number("peakRssBytes", 1, PROCESS_CEILING_BYTES, integer=True)
        number("apiP95Ms", 0, API_P95_CEILING_MS)
    else:
        raise ValueError(f"unknown evidence entry {kind}/{name}")


def _verify_measurement_document(artifact: dict, base: pathlib.Path,
                                 name: str) -> None:
    """#888 S1 §4.9: a regime artifact's measurement document is a contained
    file under the evidence directory whose sha256 is the one the artifact
    names and whose every value is in the artifact's measurements."""
    document = artifact["measurementDocument"]
    if not isinstance(document, dict) or set(document) != {"path", "sha256"} \
            or not isinstance(document["path"], str) \
            or not isinstance(document["sha256"], str):
        raise ValueError(f"{name} measurement document reference is malformed")
    relative = pathlib.PurePosixPath(document["path"])
    if (relative.is_absolute() or not relative.parts
            or any(part in (".", "..") for part in relative.parts)):
        raise ValueError(f"{name} measurement document path is not contained")
    path = base.joinpath(*relative.parts)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{name} measurement document {path} is missing")
    metrics, sha = _read_probe_measurements(path)
    if sha != document["sha256"]:
        raise ValueError(f"{name} measurement document {path} digest mismatch")
    measured = artifact["measurements"]
    if any(measured.get(key) != value for key, value in metrics.items()):
        raise ValueError(f"{name} measurement document {path} disagrees with "
                         "the artifact's measurements")
    # #888 S1 rehearsal: only the S1 producer writes a measurement document,
    # and its regime child settles the Codex prune debt before measuring a
    # regime that ran the preliminary soak. Older retained evidence carries
    # no document and never reaches this check.
    if name in PRUNE_SETTLE_REGIMES:
        settle = metrics.get("codexPruneSettle")
        if settle is None:
            raise ValueError(
                f"{name} measurement document {path} records no "
                "codexPruneSettle")
        if settle == _PRUNE_SETTLE_SKIP:
            # The candidate is REPO at C on every consumer path: the producer
            # and the gate refuse any other checkout before they validate.
            try:
                predates = _candidate_predates_prune_debt(REPO)
            except RuntimeError as exc:
                raise ValueError(f"{name} codexPruneSettle skip: {exc}") from exc
            if not predates:
                raise ValueError(
                    f"{name} measurement document {path} skips "
                    "codexPruneSettle for an absent table, but the candidate "
                    f"registers cache migration {PRUNE_DEBT_MIGRATION}")


def _verified_artifact(reference: dict, directory: pathlib.Path, *, kind: str,
                       name: str, candidate_sha: str, fingerprint: str,
                       tier: str) -> tuple[dict, str]:
    if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
        raise ValueError(f"{name} reference requires path and sha256")
    relative = pathlib.PurePosixPath(reference["path"]) if isinstance(
        reference["path"], str) else pathlib.PurePosixPath("/")
    if (relative.is_absolute() or not relative.parts or
            any(part in (".", "..") for part in relative.parts) or
            str(relative) != reference["path"]):
        raise ValueError(f"{name} artifact path must be relative and contained")
    digest = reference["sha256"]
    if (not isinstance(digest, str) or len(digest) != 64 or
            any(char not in "0123456789abcdef" for char in digest)):
        raise ValueError(f"{name} artifact sha256 digest is malformed")
    base = directory.resolve(strict=True)
    path = base.joinpath(*relative.parts)
    if any(part.is_symlink() for part in (path, *path.parents) if part != base and
           base in part.parents):
        raise ValueError(f"{name} artifact path contains a symlink")
    if not path.is_file() or not path.resolve(strict=True).is_relative_to(base):
        raise ValueError(f"{name} artifact path is not a contained regular file")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"{name} artifact digest mismatch")
    artifact = _strict_json(raw)
    if (set(artifact) - {"measurementDocument"} != {
            "schemaVersion", "kind", "name", "fixtureTier", "candidateSha",
            "baselineSha", "provenance", "execution", "measurements"} or
            type(artifact["schemaVersion"]) is not int or
            artifact["schemaVersion"] != 1 or artifact["kind"] != kind or
            artifact["name"] != name or artifact["fixtureTier"] != tier or
            artifact["candidateSha"] != candidate_sha or
            artifact["baselineSha"] != PRE_EPIC_BASELINE):
        raise ValueError(f"{name} artifact schema, identity or candidate SHA mismatch")
    provenance = artifact["provenance"]
    if not isinstance(provenance, dict) or set(provenance) != {
        "host", "fixtureSourceFingerprint", "startedAt", "finishedAt", "command"
    } or provenance["fixtureSourceFingerprint"] != fingerprint:
        raise ValueError(f"{name} artifact provenance or fixture fingerprint mismatch")
    host = provenance["host"]
    if not isinstance(host, str) or not host.strip() or len(host) > 128:
        raise ValueError(f"{name} provenance host is missing")
    try:
        start = dt.datetime.fromisoformat(provenance["startedAt"].replace("Z", "+00:00"))
        end = dt.datetime.fromisoformat(provenance["finishedAt"].replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"{name} provenance timestamps invalid") from exc
    if (start.tzinfo is None or end.tzinfo is None or end <= start):
        raise ValueError(f"{name} provenance timestamps invalid")
    command = provenance["command"]
    if (not isinstance(command, dict) or set(command) != {"argv", "exitCode"} or
            type(command["exitCode"]) is not int or command["exitCode"] != 0 or
            not isinstance(command["argv"], list) or
            len(command["argv"]) < 2 or len(command["argv"]) > 64 or
            any(not isinstance(arg, str) or not arg or "\x00" in arg
                for arg in command["argv"])):
        raise ValueError(f"{name} provenance command argv/exitCode invalid")
    executable = pathlib.Path(command["argv"][0]).name
    remote_wrapper = "bin/cctally-test-remote"  # mirror-private-ok: compared as text with a provenance argv, never opened or run
    if (command["argv"][0] != remote_wrapper
            and executable not in {"python", "python3"}
            and not executable.startswith("python3.")):
        raise ValueError(f"{name} provenance command is not an executable probe")
    execution = artifact["execution"]
    if not isinstance(execution, dict) or set(execution) != {
        "durationMs", "stdout", "stderr"
    }:
        raise ValueError(f"{name} execution receipt is malformed")
    _evidence_number(execution, "durationMs", 0.001)
    if any(not isinstance(execution[field], str) or len(execution[field]) > 200_000
           for field in ("stdout", "stderr")):
        raise ValueError(f"{name} execution output is malformed")
    _validate_external_metrics(kind, name, artifact["measurements"])
    if "measurementDocument" in artifact:
        _verify_measurement_document(artifact, base, name)
    return {"passed": True, "evidence": dict(reference), "fixtureTier": tier,
            "measurements": artifact["measurements"],
            "provenance": provenance, "execution": execution}, host


def _merge_gate_evidence(receipt: dict, bundle: dict, candidate_sha: str,
                         evidence_dir: pathlib.Path | None = None) -> dict:
    """Validate same-tree, digested raw artifacts; never rewrite direct-soak facts.

    Structural and numerical validation is not execution authenticity. An
    independent reviewer must inspect the raw artifacts before final closure.
    """
    if not isinstance(bundle, dict):
        raise ValueError("supplemental evidence must be an object")
    if bundle.get("candidateSha") != candidate_sha:
        raise ValueError("supplemental evidence candidate SHA does not match")
    if bundle.get("baselineSha") != PRE_EPIC_BASELINE:
        raise ValueError("supplemental evidence baseline SHA is not pre-epic")
    if (set(bundle) != {"schemaVersion", "candidateSha", "baselineSha",
                        "fixtureSourceFingerprint", "fixtureTiers", "pipelineMode",
                        "retentionWhenDue", "regimes", "priorSchemaUpgrades"}
            or type(bundle["schemaVersion"]) is not int or
            bundle["schemaVersion"] != 1):
        raise ValueError("supplemental evidence schemaVersion 1 contract invalid")
    fingerprint = receipt.get("fixtureSourceFingerprint")
    if (not isinstance(fingerprint, str) or len(fingerprint) != 64 or
            any(char not in "0123456789abcdef" for char in fingerprint) or
            bundle["fixtureSourceFingerprint"] != fingerprint):
        raise ValueError("supplemental evidence fixture fingerprint mismatch")
    small_fingerprint = _validate_tier_fingerprints(
        bundle["fixtureTiers"], fingerprint)
    mode = bundle["pipelineMode"]
    if (not isinstance(mode, str) or
            mode not in {"fullSizeCertification", "smallFixtureTrial"}):
        raise ValueError("supplemental evidence pipeline mode invalid")
    regimes = bundle["regimes"]
    upgrades = bundle["priorSchemaUpgrades"]
    if not isinstance(regimes, dict) or set(regimes) != set(REQUIRED_REGIMES):
        raise ValueError("supplemental evidence missing or unexpected regime")
    if not isinstance(upgrades, dict) or set(upgrades) != {
        "cache-044", "conversations-009"
    }:
        raise ValueError("supplemental evidence missing or unexpected prior-schema upgrade")
    if evidence_dir is None:
        raise ValueError("supplemental evidence artifact directory is missing")
    hosts = set()
    verified_regimes = {}
    verified_upgrades = []
    verified_retention, host = _verified_artifact(
        bundle["retentionWhenDue"], evidence_dir, kind="retention",
        name="retention-when-due", candidate_sha=candidate_sha,
        fingerprint=fingerprint, tier="fullSize")
    hosts.add(host)
    for name in REQUIRED_REGIMES:
        tier = "fullSize" if name in FULL_SIZE_REGIMES else "smallFixture"
        verified, host = _verified_artifact(
            regimes[name], evidence_dir, kind="regime", name=name,
            candidate_sha=candidate_sha,
            fingerprint=(fingerprint if tier == "fullSize" else small_fingerprint),
            tier=tier)
        hosts.add(host)
        verified_regimes[name] = verified
    for name in ("cache-044", "conversations-009"):
        verified, host = _verified_artifact(
            upgrades[name], evidence_dir, kind="upgrade", name=name,
            candidate_sha=candidate_sha, fingerprint=fingerprint,
            tier="fullSize")
        hosts.add(host)
        verified_upgrades.append({
            "from": name, "passed": True, "evidence": verified["evidence"],
            "measurements": verified["measurements"],
        })
    _validate_regime_execution_matrix(verified_regimes)
    if len(hosts) != 1:
        raise ValueError("supplemental evidence host provenance differs across artifacts")
    if hosts != {receipt.get("measurementHost")}:
        raise ValueError("supplemental evidence host does not match the direct soak")
    merged = dict(receipt)
    # #888 S1 §4.9: the direct soak's own observations survive the merge
    # that replaces them with the verified evidence's.
    merged["directObservations"] = {
        "retention": receipt.get("retention"),
        "mutationToRenderMs": receipt.get("mutationToRenderMs"),
        "frontierPolicy": receipt.get("frontierPolicy"),
    }
    merged["regimes"] = {
        name: {key: value for key, value in verified.items()
               if key not in {"provenance", "execution"}}
        for name, verified in verified_regimes.items()
    }
    merged["priorSchemaUpgrades"] = verified_upgrades
    merged["retentionWhenDue"] = {
        "passed": True, "evidence": verified_retention["evidence"],
        "measurements": verified_retention["measurements"],
    }
    retention_measurements = verified_retention["measurements"]
    merged["retention"] = {
        "protocol": retention_measurements.get("protocol"),
        "days": retention_measurements["days"],
        "dueGroups": (retention_measurements.get("census") or {}).get("groupCount"),
        # `_verified_artifact` validated it; recorded from that verdict.
        "verified": not _retention_when_due_problems(retention_measurements),
    }
    merged["fixtureTiers"] = dict(bundle["fixtureTiers"])
    merged["pipelineMode"] = mode
    merged["mutationToRenderMs"] = verified_regimes[
        "mutationRace"]["measurements"]["mutationToRenderMs"]
    merged["frontierPolicy"] = {
        **(receipt.get("frontierPolicy") or {}), "trustEnabled": True,
    }
    merged["externalEvidenceVerified"] = mode == "fullSizeCertification"
    merged["externalEvidenceHost"] = next(iter(hosts))
    merged["candidateSha"] = candidate_sha
    return merged


def _summary(receipt: dict) -> dict:
    samples = receipt.get("samples") or []
    return {
        "schemaVersion": receipt.get("schemaVersion"),
        "checkoutRef": receipt.get("checkoutRef"),
        "measurementHost": receipt.get("measurementHost"),
        "candidateSha": receipt.get("candidateSha"),
        "baselineRef": receipt.get("baselineRef"),
        "scale": receipt.get("scale"),
        "fixtureKind": receipt.get("fixtureKind"),
        "fixtureSourceFingerprint": receipt.get("fixtureSourceFingerprint"),
        "conversationStoreBytes": receipt.get("conversationStoreBytes"),
        "retention": receipt.get("retention"),
        "frontierPolicy": receipt.get("frontierPolicy"),
        "durationSeconds": receipt.get("durationSeconds"),
        "sampleCount": len(samples),
        "peakRssBytes": max(
            (int(row.get("rssBytes", 0)) for row in samples), default=0),
        "postWarmupRssSlopeBytesPerSecond": receipt.get(
            "postWarmupRssSlopeBytesPerSecond"),
        "postWarmupRssSlopeConfidence": receipt.get(
            "postWarmupRssSlopeConfidence"),
        "ownerEstimatedBytes": max(
            (int(row.get("ownerEstimatedBytes", 0)) for row in samples),
            default=0),
        "ownerCount": len(receipt.get("owners") or {}),
        "owners": receipt.get("owners"),
        "mainCpuDuty": receipt.get("mainCpuDuty"),
        "conversationCpuDuty": receipt.get("conversationCpuDuty"),
        "combinedCpuDuty": receipt.get("combinedCpuDuty"),
        "idleCpuPercent": receipt.get("idleCpuPercent"),
        "quietWindow": receipt.get("quietWindow"),
        "externalEvidenceVerified": receipt.get("externalEvidenceVerified"),
        "fullBuildP50Ms": percentile(receipt.get("fullBuildMs") or [], 0.50),
        "fullBuildP95Ms": percentile(receipt.get("fullBuildMs") or [], 0.95),
        "publishP95Ms": percentile(
            [float(value) / 1_000_000 for value in
             receipt.get("publishPeriodsNs") or []], 0.95),
        "publishMaxMs": max(
            (float(value) / 1_000_000 for value in
             receipt.get("publishPeriodsNs") or []), default=None),
        "conversationPublishP95Ms": percentile(
            [float(value) / 1_000_000 for value in
             receipt.get("conversationPeriodsNs") or []], 0.95),
        "conversationPublishMaxMs": max(
            (float(value) / 1_000_000 for value in
             receipt.get("conversationPeriodsNs") or []), default=None),
        "mutationToRenderMs": receipt.get("mutationToRenderMs"),
        "regimes": receipt.get("regimes"),
        "priorSchemaUpgrades": receipt.get("priorSchemaUpgrades"),
        "diskIoOpsPerSecond": receipt.get("diskIoOpsPerSecond"),
        "threadPeak": max(
            (int(row.get("threadCount", 0)) for row in samples), default=0),
        "apiP95Ms": receipt.get("apiP95Ms"),
        "graphs": receipt.get("graphs"),
        "stress": receipt.get("stress"),
        "sqliteSettingsStable": (
            receipt.get("sqliteBefore") == receipt.get("sqliteAfter")),
        "shutdown": receipt.get("shutdown"),
        "comparison": receipt.get("comparison"),
        # #888 S1 §4.7, §4.9, §4.14.
        "role": receipt.get("role"),
        "armCpu": receipt.get("armCpu"),
        "pairedQuiet": _quiet_summary(receipt.get("pairedQuiet")),
        "beforeReceipt": receipt.get("beforeReceipt"),
        "parserDelta": receipt.get("parserDelta"),
        "jobId": receipt.get("jobId"),
        "fixtureReceiptSha256": receipt.get("fixtureReceiptSha256"),
        "producerRecordSha256": receipt.get("producerRecordSha256"),
        "verdict": receipt.get("verdict"),
        "certifying": receipt.get("certifying"),
        "failProblems": receipt.get("failProblems"),
        "invalidProblems": receipt.get("invalidProblems"),
        "nonCertifyingProblems": receipt.get("nonCertifyingProblems"),
        "problems": receipt.get("problems"),
    }


def _quiet_summary(quiet) -> "dict | None":
    """A quiet object's verdicts without its raw observations."""
    if not isinstance(quiet, dict):
        return None
    return {"protocol": quiet.get("protocol"), "role": quiet.get("role"),
            "checks": quiet.get("checks"), "problems": quiet.get("problems")}


# ── #901 §6.4: the full-size write-budget leg ─────────────────────────────
# A dedicated leg, NOT a change to #857's `bothActive` contract: idle and
# small-append arms on a compacted clone of the full-size fixture, and a
# backlog arm that KEEPS its free pages (no compaction) and admits due
# deletion only after warm admission by rewinding the retention stamp 25 h.
# Gated on the candidate's own `_lib_write_budget.LIMITS` (never above the I2
# caps) and the soak's existing process ceilings. `diskIoOpsPerSecond` stays a
# separate, non-discriminating gate: it counts I/O operations, not bytes, and
# it passed through the #901 defect.
WRITE_BUDGET_ARMS = ("idle", "append", "backlog")
WRITE_BUDGET_SECONDS = {"idle": 300, "append": 300, "backlog": 1800}
WRITE_BUDGET_SAMPLE_SECONDS = 15
WRITE_BUDGET_APPEND_INTERVAL_SECONDS = 0.5
WRITE_BUDGET_EXPIRING_GROUP_MIN_ROWS = 5_000
WRITE_BUDGET_MIN_RECLAIMS = 4
#: §6.4 (Q8): the backlog arm rewinds the retention stamp this far into its
#: 30 measured minutes, as §6.3 C does, so reclaim progresses first.
WRITE_BUDGET_REWIND_AFTER_SECONDS = 600
#: §6.4 (Q10): the soak certifies pacing, the limits, the ceilings and the
#: operation records - never the per-deletion I4 bound, which C-op, R-cov
#: and C certify with deletion receipts and G3s/G3v guard in every gate.
WRITE_BUDGET_I4_NOTE = "I4 not certified (Q10)"
#: §6.4 (Q11): each arm drains its fixture's ingest backlog before warm
#: admission with §6.3's certifiable-sync predicates, inside this deadline.
WRITE_BUDGET_ADMISSION_SECONDS = 900
_CATCHUP_TOOL = (pathlib.Path(__file__).resolve().parent / "write-attribution"
                 / "catchup.py")
_MIB = 1024 * 1024
# ── Q18 (dc15 F1): the leg's full-build gate is non-regression ─────────────
# Append is gated against append and backlog against backlog, each at p50
# and p95 on its own: candidate <= 1.2 x a recorded, qualified `56e66f07a`
# reference for that arm (equality passes). The absolute 5 s / 10 s ceilings
# are #881's and #857 Task B's: reported, never gated here. Idle has no full
# build to gate and reports it as not applicable on complete evidence.
#
# Capture the reference once per host and P0 fixture image (it runs the
# baseline's append for five minutes and its backlog for thirty, serially,
# once each, on clones of the baseline tree's P1 image; preparation v2,
# bench/README.md "Write-budget leg, preparation v2"):
#   dashboard-soak.py --write-budget-leg --capture-baseline-reference \
#       --fixture-image W/p1-BASE.sparsebundle --image-receipt W/p1-BASE.json \
#       --root W --output W/reference.json
# then reuse it for every candidate leg while it still qualifies:
#   dashboard-soak.py --write-budget-leg --fixture-image W/p1-CAND.sparsebundle \
#       --image-receipt W/p1-CAND.json --root W \
#       --baseline-reference W/reference.json --gate
# A missing, mismatched, empty, nonfinite or nonpositive reference makes the
# leg INVALID (exit 2) before any arm runs; a qualification mismatch needs a
# new capture, never another host's, baseline's or historical percentile.
# The one exception (#937 SD8, WRITE_BUDGET_REFERENCE_POLICY): a reference
# whose only defect is a demonstrated empty backlog population is usable, so
# every arm runs, but the leg stays INVALID (exit 2) and backlog full-build
# non-regression is uncertified.
WRITE_BUDGET_BASELINE_SHA = "56e66f07aacacc4b2d90b378190e99724064c1b4"
WRITE_BUDGET_GATED_ARMS = ("append", "backlog")
WRITE_BUDGET_FULL_BUILD_FACTOR = 1.2
_WRITE_BUDGET_FACTOR = fractions.Fraction(6, 5)
WRITE_BUDGET_REFERENCE_KIND = "writeBudgetBaselineReference"
#: The warm-build collector's identity; bump it when its selection changes.
WRITE_BUDGET_COLLECTOR = "warm-in-window/1"
#: #937 (Codex design thread 01a1c114, Q1-Q3): how a loaded reference is
#: adjudicated, arm by arm. A faithfully prepared backlog arm can be append-
#: free on `56e66f07a`: every tick then takes the idle decision and the arm
#: has no warm full build at all (measured on the #857 fixture: 348 of 348
#: window ticks idle, complete evidence). That demonstrated empty backlog
#: population - complete, gap-free tick evidence recorded AND recomputed from
#: its digest-bound raw diagnostics, n 0 - is the one defect this policy
#: recognizes. Every other reference arm and every shared qualification,
#: attestation, job and teardown requirement still binds. The capture's
#: bytes and `valid: false` are never rewritten. The leg then runs every
#: requested arm, gates append against append, keeps backlog's full-build
#: comparison INVALID ("uncertified") whatever the candidate's samples, and
#: still judges backlog's write, steady, RSS, API and maintenance gates. The
#: leg can never carry a verdict on such a reference (INVALID, exit 2). Builds
#: are never manufactured (dc21 D3).
WRITE_BUDGET_REFERENCE_POLICY = "per-arm/1"
WRITE_BUDGET_EMPTY_POPULATION = "empty warm full-build population"
WRITE_BUDGET_EMPTY_POPULATION_ARMS = ("backlog",)
WRITE_BUDGET_UNCERTIFIED = (
    "the 56e66f07a reference has no warm full build in this arm: "
    "full-build non-regression is uncertified (#937)")
WRITE_BUDGET_WARM_WINDOW = (
    "after the first warm final publication, the arm's measured window "
    "[start, end]: distinct tick seq, dispatch full, cold false, "
    "published_at inside the window")
#: The per-arm preparation contract a reference is bound to (version it
#: whenever `_run_write_budget_arm`'s setup changes). Version 2 (#937, spec
#: §5.6): the image replaces v1's per-arm clone of --fixture-copy.
WRITE_BUDGET_PREPARATION = {
    "version": 2,
    "image": ("P0: the fixture stream extracted into an APFS sparse-bundle "
              "image attached at its canonical root, normalized by its "
              "producer and sealed; P1: one clonefile(2) of P0 per tree, "
              "settled by that tree and sealed; P2: one clonefile(2) of the "
              "tree's P1 per arm, attached at the canonical root"),
    "identity": ("sealed (st_dev, st_ino, size, mtime_ns) equality at every "
                 "arm; no restamp"),
    "roots": ("data under the canonical root inside the image; logs, "
              "receipts and evidence under W/evidence/<step>/ and temp files "
              "under W/tmp/<step>/ on the backing volume"),
    "offline": "update.check.enabled=false",
    "idle": "db vacuum --db conversations; retention stamp now",
    "append": "db vacuum --db conversations; retention stamp now",
    "backlog": ("retention_days - 1 with its free pages kept; retention "
                "stamp now; rewound 25 h at 600 s"),
    "admission": ("catchup.py image-mode drain and verification "
                  "(WRITE_ATTRIBUTION_INPUTS=image:<p2-manifest>, the "
                  "manifest bound to the arm's identity receipt, exact "
                  "membership) inside 900 s, then the first warm final "
                  "publication"),
    "environment": ("HOME, CLAUDE_CONFIG_DIR, CODEX_HOME and TMPDIR under "
                    "the clone; PYTHONDONTWRITEBYTECODE=1"),
}
#: Teardown bounds for every process family the leg starts.
FAMILY_TERM_GRACE_SECONDS = 15.0
FAMILY_KILL_WAIT_SECONDS = 10.0


def _positive_finite(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _iso_epoch(value) -> "float | None":
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        return None
    return stamp.timestamp()


def _warm_full_builds(diagnostics, start: float, end: float, *,
                      polled_at=None) -> dict:
    """The leg's full-build collector (Q18, dc15 F1): distinct ticks across
    the polled diagnostics, then only warm (`cold` false) full builds
    published inside [start, end]. Sequence deduplication alone does not
    establish warm-window membership, so cold and out-of-window records are
    excluded and counted. Complete only when every poll carried tick records,
    every record is stamped, the window's sequence numbers have no gap, and
    (Amendment 19 HR-20, the frozen-C coverage rule) the window's edges are
    covered: its first record's predecessor was published before the
    window, and its last record is within the window's longest publish
    period of the last poll (`polled_at`, else the window's end) - a
    sampling outage at an edge could hide a full build, so the idle arm's
    "not applicable" needs both."""
    records, problems, missing = {}, [], 0
    for diagnostic in diagnostics or ():
        tick = diagnostic.get("tick") if isinstance(diagnostic, dict) else None
        rows = tick.get("records") if isinstance(tick, dict) else None
        if not isinstance(rows, list):
            missing += 1
            continue
        for row in rows:
            if isinstance(row, dict) and row.get("seq") is not None:
                records[int(row["seq"])] = row
    if missing:
        problems.append(f"{missing} diagnostic sample(s) carried no tick records")
    excluded = {"cold": 0, "outOfWindow": 0, "unstamped": 0}
    window_seqs, samples, seqs = [], [], []
    for seq, row in sorted(records.items()):
        at = _iso_epoch(row.get("published_at"))
        if at is None:
            excluded["unstamped"] += 1
            continue
        inside = start <= at <= end
        if inside:
            window_seqs.append(seq)
        if row.get("cold") is True:
            excluded["cold"] += 1
            continue
        if not inside:
            excluded["outOfWindow"] += 1
            continue
        if row.get("cold") is not False:
            excluded["unstamped"] += 1
            continue
        if row.get("dispatch") != "full":
            continue
        duration = row.get("duration_ns")
        if (not isinstance(duration, (int, float)) or isinstance(duration, bool)
                or not math.isfinite(duration)):
            excluded["unstamped"] += 1
            continue
        samples.append(float(duration) / 1_000_000)
        seqs.append(seq)
    if excluded["unstamped"]:
        problems.append(f"{excluded['unstamped']} tick record(s) without a "
                        "publication time, cold flag or duration")
    if not window_seqs:
        problems.append("no tick records in the window")
    else:
        if window_seqs[-1] - window_seqs[0] + 1 != len(window_seqs):
            problems.append("the tick evidence has gaps (missing seq numbers "
                            "in the window)")
        before = records.get(window_seqs[0] - 1)
        before_at = _iso_epoch((before or {}).get("published_at"))
        if before_at is None or before_at >= start:
            problems.append("incomplete window coverage: no tick record "
                            "published before the window precedes its first")
        periods = [records[q]["period_ns"] / 1e9 for q in window_seqs
                   if isinstance(records[q].get("period_ns"), (int, float))]
        edge = max(polled_at) if polled_at else end
        tail = edge - (_iso_epoch(records[window_seqs[-1]].get("published_at"))
                       or start)
        if not periods or tail > max(periods):
            problems.append(f"incomplete window coverage: the last tick record "
                            f"is {tail:.1f} s before the last poll, longer "
                            "than the window's longest publish period")
    return {"samplesMs": samples, "seqs": seqs, "n": len(samples),
            "p50Ms": percentile(samples, 0.50),
            "p95Ms": percentile(samples, 0.95), "ticks": len(window_seqs),
            "excluded": excluded, "complete": not problems,
            "problems": problems}


def _reference_population_problems(full) -> "list[str]":
    """A reference population: complete, nonempty, every sample finite and
    positive, and n, p50 and p95 exactly what the samples give."""
    if not isinstance(full, dict):
        return ["no full-build population"]
    problems = []
    if full.get("complete") is not True:
        problems.append("incomplete tick evidence: "
                        + "; ".join(full.get("problems") or ["unknown"]))
    samples = full.get("samplesMs")
    if not isinstance(samples, list) or not samples:
        problems.append(WRITE_BUDGET_EMPTY_POPULATION)
        return problems
    if not all(_positive_finite(value) for value in samples):
        problems.append("a nonfinite or nonpositive warm sample")
        return problems
    if full.get("n") != len(samples):
        problems.append(f"n {full.get('n')!r} does not match {len(samples)} "
                        "samples")
    for q, rank in (("p50Ms", 0.50), ("p95Ms", 0.95)):
        value = full.get(q)
        if not _positive_finite(value):
            problems.append(f"{q} {value!r} is nonfinite or nonpositive")
        elif value != percentile(samples, rank):
            problems.append(f"{q} {value} is not the samples' nearest-rank "
                            f"percentile {percentile(samples, rank)}")
    return problems


def _harness_write_io():
    """The write counter is harness instrumentation: always this tree's,
    never the measured checkout's (the baseline has none)."""
    return _candidate_module(REPO, "_lib_write_io")


def _sysctl(name: str) -> "str | None":
    try:
        done = subprocess.run(["sysctl", "-n", name], capture_output=True,
                              text=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None


def _host_identity() -> dict:
    memory = None
    if sys.platform == "darwin":
        model, raw = _sysctl("hw.model"), _sysctl("hw.memsize")
        memory = int(raw) if raw and raw.isdigit() else None
    else:
        model = platform.processor() or None
        try:
            memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        except (AttributeError, OSError, ValueError):
            memory = None
    return {"hostname": socket.gethostname(), "machine": platform.machine(),
            "model": model, "cpuCount": os.cpu_count(), "memoryBytes": memory}


def _runtime_identity() -> dict:
    return {"os": platform.system(), "osRelease": platform.release(),
            "osVersion": platform.mac_ver()[0] or platform.version(),
            "python": platform.python_version(),
            "pythonExecutable": os.path.realpath(sys.executable),
            "sqlite": sqlite3.sqlite_version}


def _storage_identity(path) -> dict:
    """{class: internal|external, mountPoint, fsType} of the volume `path`
    (or its nearest existing ancestor) lives on."""
    identity = {"class": None, "mountPoint": None, "fsType": None}
    if not path:
        return identity
    here = pathlib.Path(path).expanduser().resolve()
    while not here.exists() and here != here.parent:
        here = here.parent
    mount = here
    while not os.path.ismount(mount) and mount != mount.parent:
        mount = mount.parent
    identity["mountPoint"] = str(mount)
    if sys.platform == "darwin":
        try:
            info = plistlib.loads(subprocess.run(
                ["diskutil", "info", "-plist", str(mount)],
                capture_output=True, check=True, timeout=60).stdout)
        except (OSError, subprocess.SubprocessError, ValueError,
                plistlib.InvalidFileException):
            info = None
        if isinstance(info, dict) and "Internal" in info:
            identity["class"] = "internal" if info["Internal"] else "external"
            identity["fsType"] = info.get("FilesystemType")
            return identity
    internal = {os.stat("/").st_dev}
    try:
        internal.add(os.stat(pwd.getpwuid(os.getuid()).pw_dir).st_dev)
    except (KeyError, OSError):
        pass
    identity["class"] = ("internal" if here.stat().st_dev in internal
                         else "external")
    return identity


def _image_receipt_of(args) -> "dict | None":
    """The P1 receipt `--image-receipt` names, or None when absent or
    unreadable (the attestation then says why)."""
    path = getattr(args, "image_receipt", None)
    if not path:
        return None
    try:
        receipt = _strict_json(pathlib.Path(path).expanduser().read_bytes())
    except (OSError, ValueError):
        return None
    return receipt if isinstance(receipt, dict) else None


def _write_budget_qualification(args) -> dict:
    """The SHARED keys a reference must match to be reused (dc15 F1; v2,
    spec §5.6): the P0 seal and P0 receipt digest (from the P1 receipt) and
    the preparation contract, host and hardware, OS, Python and SQLite, the
    backing storage plus the image descriptor, instrumentation and the
    workload protocol with P0's restored retention. The tree SHAs are
    deliberately absent: each run's P1 attests on its own
    (`_p1_attestation_problems`), never compared between runs."""
    p0 = (_image_receipt_of(args) or {}).get("p0") or {}
    days = p0.get("retentionDays")
    days = days if isinstance(days, int) and not isinstance(days, bool) else None
    sync = getattr(args, "sync_interval", None)
    qualification = {
        "fixture": {"p0Seal": p0.get("seal"),
                    "p0ReceiptSha256": p0.get("sha256"),
                    "preparation": WRITE_BUDGET_PREPARATION},
        "host": _host_identity(),
        "runtime": _runtime_identity(),
        "storage": {**_storage_identity(getattr(args, "root", None)),
                    "image": V2_IMAGE_DESCRIPTOR},
        "instrumentation": {
            "collector": WRITE_BUDGET_COLLECTOR, "percentile": "nearest-rank",
            "diagnostic": "/api/debug/backend tick.records",
            "sampleSeconds": WRITE_BUDGET_SAMPLE_SECONDS,
            "writeCounter": _harness_write_io().ProcessWriteCounter().source},
        "workload": {
            "syncIntervalSeconds": None if sync is None else float(sync),
            "armSeconds": dict(WRITE_BUDGET_SECONDS),
            "appendIntervalSeconds": WRITE_BUDGET_APPEND_INTERVAL_SECONDS,
            "appendProviders": ["claude", "codex"],
            "rewindAfterSeconds": WRITE_BUDGET_REWIND_AFTER_SECONDS,
            "rewindHours": 25, "retentionDays": days,
            "backlogRetentionDays": None if days is None else max(1, days - 1),
            "expiringGroupMinRows": WRITE_BUDGET_EXPIRING_GROUP_MIN_ROWS,
            "admissionSeconds": WRITE_BUDGET_ADMISSION_SECONDS,
            "warmWindow": WRITE_BUDGET_WARM_WINDOW},
    }
    return json.loads(json.dumps(qualification))


def _p1_attestation_problems(p1_receipt, *, expected_tree, p0_seal,
                             bundle) -> "list[str]":
    """One run's per-tree attestation (spec §5.6): a passing P1 receipt of
    exactly this run's tree, built on the shared P0 seal, whose seal still
    matches the bundle the arms clone."""
    if not isinstance(p1_receipt, dict):
        return ["no readable P1 receipt (--image-receipt)"]
    problems = []
    if (p1_receipt.get("kind") != P1_RECEIPT_KIND
            or p1_receipt.get("passed") is not True):
        problems.append(f"the P1 receipt is not a passing {P1_RECEIPT_KIND}")
    tree = p1_receipt.get("treeSha")
    if not expected_tree or tree != expected_tree:
        problems.append(f"the P1 receipt's tree {tree} is not this run's tree "
                        f"{expected_tree}")
    seal = (p1_receipt.get("p0") or {}).get("seal")
    if not p0_seal or seal != p0_seal:
        problems.append(f"the P1 receipt's P0 seal {seal} is not the shared "
                        f"P0 seal {p0_seal}")
    recorded = p1_receipt.get("seal")
    if not bundle:
        problems.append("no P1 bundle (--fixture-image)")
    elif not isinstance(recorded, dict):
        problems.append("the P1 receipt records no seal")
    else:
        try:
            seal_problems = _soak_image().seal_metadata_problems(
                recorded, pathlib.Path(bundle).expanduser())
        except (OSError, ValueError) as exc:
            seal_problems = [f"unreadable ({exc})"]
        problems.extend(f"the P1 bundle {bundle} does not match its seal: {p}"
                        for p in seal_problems)
    return problems


def _qualification_mismatches(reference, run) -> "list[str]":
    """Every leaf of either qualification whose value differs or is absent
    on the other side, as `dotted.path: reference X, this run Y`."""
    if not isinstance(reference, dict) or not reference:
        return ["the reference records no qualification"]
    if not isinstance(run, dict) or not run:
        return ["this run has no qualification"]

    def flatten(node, prefix, out):
        if isinstance(node, dict) and node:
            for key, value in node.items():
                flatten(value, f"{prefix}.{key}" if prefix else str(key), out)
        else:
            out[prefix] = node

    left, right = {}, {}
    flatten(reference, "", left)
    flatten(json.loads(json.dumps(run)), "", right)
    absent = object()
    return [f"{key}: reference {left.get(key, '<absent>')!r}, this run "
            f"{right.get(key, '<absent>')!r}"
            for key in sorted(set(left) | set(right))
            if left.get(key, absent) != right.get(key, absent)]


# ── bounded, reaped process families (Q18: every exit reaps the family) ────

_PS_STATE_TIMEOUT_S = 5.0


def _exited_unreaped(pid: int) -> bool:
    """True once `pid` (our child) has exited, without reaping it."""
    if not hasattr(os, "waitid"):
        # Python added `os.waitid` on macOS only in 3.13, and the README
        # supports 3.11. An exited child we have not reaped is a zombie, so
        # ask `ps` for its state instead; no row means it is already gone.
        # A `ps` that hangs is bounded and read as "not exited yet", so the
        # caller's own deadline still decides.
        try:
            state = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(int(pid))],
                capture_output=True, text=True, timeout=_PS_STATE_TIMEOUT_S,
                env=dict(os.environ, LC_ALL="C")).stdout.strip()
        except subprocess.TimeoutExpired:
            return False
        return not state or state.startswith("Z")
    try:
        info = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return True
    return info is not None and info.si_pid == pid


def _await_exit(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + max(0.0, seconds)
    while not _exited_unreaped(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _signal_group(pgid: int, sig) -> bool:
    if pgid == os.getpgrp():
        return False
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _group_members(pgid: int) -> "list[int] | None":
    """Live (non-zombie) processes in group `pgid`; None when `ps` fails."""
    try:
        listing = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,stat="],
                                 capture_output=True, text=True, timeout=30,
                                 check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    members = []
    for line in listing.splitlines():
        fields = line.split()
        if (len(fields) >= 3 and fields[1] == str(pgid)
                and not fields[2].startswith("Z")):
            members.append(int(fields[0]))
    return members


def _reap_group(pgid: int) -> dict:
    """Kill whatever is left of a child's own process group and prove it."""
    found = _group_members(pgid)
    if found:
        _signal_group(pgid, signal.SIGKILL)
    survivors = found
    deadline = time.monotonic() + FAMILY_KILL_WAIT_SECONDS
    while survivors:
        survivors = _group_members(pgid)
        if not survivors or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    return {"pgid": pgid, "killed": found or [],
            "survivors": survivors, "verified": survivors is not None}


def _terminate_family(proc, *, grace: float, final_reader=None,
                      group_term: bool = False) -> dict:
    """Stop a child started in its own session and reap its whole family:
    SIGTERM (the child, or with `group_term` its group), SIGKILL to the group
    after `grace`, the child's terminal counter read while it is an unreaped
    zombie, then the reap and a verified kill of the group's remainder."""
    pid = proc.pid
    evidence = {"pid": pid, "signal": None, "exitCode": None,
                "finalWriteBytes": None, "finalWriteStatus": "not read"}
    if proc.returncode is not None:
        evidence.update(exitCode=proc.returncode,
                        finalWriteStatus="reaped before teardown")
    else:
        exited = _exited_unreaped(pid)
        if not exited:
            evidence["signal"] = "SIGTERM"
            if group_term:
                _signal_group(pid, signal.SIGTERM)
            else:
                with contextlib.suppress(ProcessLookupError):
                    proc.send_signal(signal.SIGTERM)
            exited = _await_exit(pid, grace)
        if not exited:
            evidence["signal"] = "SIGKILL"
            _signal_group(pid, signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            exited = _await_exit(pid, FAMILY_KILL_WAIT_SECONDS)
        if exited and final_reader is not None:
            try:
                reading = final_reader(pid)
                evidence.update(finalWriteBytes=reading.value,
                                finalWriteStatus=reading.status)
            except Exception as exc:  # evidence, never a teardown failure
                evidence["finalWriteStatus"] = f"error: {exc}"
        try:
            evidence["exitCode"] = proc.wait(timeout=FAMILY_KILL_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            evidence["exitCode"] = None
    evidence["group"] = _reap_group(pid)
    return evidence


def _child_label(cmd) -> str:
    parts = [str(part) for part in cmd]
    if (len(parts) > 1 and pathlib.Path(parts[0]).name.startswith("python")
            and not parts[1].startswith("-")):
        label = pathlib.Path(parts[1]).name
    else:
        label = "-".join([pathlib.Path(parts[0]).name] + parts[1:3])
    return re.sub(r"[^A-Za-z0-9._-]+", "_", label)[:64] or "child"


class _MeasuredRun:
    """`subprocess.run`'s shape for one setup child of the leg: it runs in
    its own session with stdin closed and stdout/stderr in files under
    `log_dir`, under a finite deadline; on exit or timeout its final write
    counter is read before the reap and its whole group is killed. Each call
    leaves a record (label, exit, timeout, duration, write bytes, group)."""

    def __init__(self, *, log_dir, counter_factory=None, on_spawn=None,
                 on_exit=None):
        self.log_dir = pathlib.Path(log_dir)
        self.records: list[dict] = []
        self._counter_factory = counter_factory
        # Preparation v2: the job records every child it starts (pid and
        # start identity) so its teardown and its watchdog own them.
        self._on_spawn = on_spawn
        self._on_exit = on_exit

    def _read_final(self, pid):
        if self._counter_factory is not None:
            return self._counter_factory(pid).read()
        return _harness_write_io().ProcessWriteCounter(pid=pid).read()

    def __call__(self, cmd, *, env=None, cwd=None, stdout=None, stderr=None,
                 capture_output=False, text=False, timeout=None, check=False,
                 **_ignored):
        self.log_dir.mkdir(parents=True, exist_ok=True)
        label = _child_label(cmd)
        stem = self.log_dir / f"{len(self.records):02d}-{label}"
        out_path, err_path = (stem.with_name(stem.name + ".stdout"),
                              stem.with_name(stem.name + ".stderr"))
        started = time.monotonic()
        with open(out_path, "wb") as out_fh, open(err_path, "wb") as err_fh:
            proc = subprocess.Popen(
                [str(part) for part in cmd], env=env, cwd=cwd,
                stdin=subprocess.DEVNULL, stdout=out_fh, stderr=err_fh,
                start_new_session=True)
        if self._on_spawn is not None:
            self._on_spawn(proc.pid)
        timed_out = False
        teardown = None
        try:
            deadline = None if timeout is None else started + float(timeout)
            while not _exited_unreaped(proc.pid):
                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    break
                time.sleep(0.05)
        finally:
            teardown = _terminate_family(
                proc, grace=FAMILY_TERM_GRACE_SECONDS,
                final_reader=self._read_final, group_term=True)
            if self._on_exit is not None:
                self._on_exit(proc.pid)
            self.records.append({
                "label": label, "returncode": teardown["exitCode"],
                "timedOut": timed_out,
                "durationS": round(time.monotonic() - started, 3),
                "writeBytes": teardown["finalWriteBytes"],
                "writeStatus": teardown["finalWriteStatus"],
                "group": teardown["group"],
                "logs": {"stdout": str(out_path), "stderr": str(err_path)}})

        def captured(path, wanted):
            if not wanted:
                return None
            data = path.read_bytes()
            return data.decode(errors="replace") if text else data
        out_value = captured(out_path, capture_output or stdout == subprocess.PIPE)
        err_value = captured(err_path, capture_output or stderr == subprocess.PIPE)
        if timed_out:
            raise subprocess.TimeoutExpired(cmd, timeout, output=out_value,
                                            stderr=err_value)
        code = teardown["exitCode"]
        if check and code:
            raise subprocess.CalledProcessError(code, cmd, out_value, err_value)
        return subprocess.CompletedProcess(cmd, code, out_value, err_value)


def _is_family_command(pid: int) -> "tuple[bool, str]":
    try:
        command = subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                                 capture_output=True, text=True,
                                 timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False, ""
    lowered = command.lower()
    return ("python" in lowered or "cctally" in lowered), command


def _sweep_clone_holders(data_dir) -> dict:
    """The last teardown check of an arm: any process still holding one of
    the clone's store files open. Detached product workers leave the
    dashboard's group, but not its stores. Python/cctally holders are the
    arm's family and are killed; anything else is recorded, never touched."""
    data_dir = pathlib.Path(data_dir)
    try:
        files = sorted(str(path) for path in data_dir.iterdir()
                       if path.is_file())
    except OSError as exc:
        return {"verified": False, "error": str(exc), "killed": [],
                "survivors": [], "otherHolders": []}

    def holders():
        if not files:
            return []
        try:
            done = subprocess.run(["lsof", "-t", "--", *files],
                                  capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode not in (0, 1):
            return None
        return sorted({int(x) for x in done.stdout.split() if x.isdigit()}
                      - {os.getpid()})

    found = holders()
    if found is None:
        return {"verified": False, "error": "lsof could not list the holders",
                "files": len(files), "killed": [], "survivors": [],
                "otherHolders": []}
    family, others = [], []
    for pid in found:
        member, command = _is_family_command(pid)
        (family if member else others).append(
            pid if member else {"pid": pid, "command": command[:200]})
    for pid in family:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    survivors = family
    deadline = time.monotonic() + FAMILY_KILL_WAIT_SECONDS
    while survivors:
        now = holders()
        if now is None:
            break
        survivors = [pid for pid in now if pid in family]
        if not survivors or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    return {"verified": True, "files": len(files), "killed": family,
            "survivors": survivors, "otherHolders": others}


def _teardown_problems(teardown: dict) -> "list[str]":
    problems = []
    groups = [child.get("group") for child in teardown.get("setupChildren") or ()]
    dashboard = teardown.get("dashboard")
    if dashboard:
        groups.append(dashboard.get("group"))
    for group in groups:
        if not isinstance(group, dict):
            continue
        if group.get("survivors") is None:
            problems.append(f"process group {group.get('pgid')} could not be "
                            "verified empty")
        elif group["survivors"]:
            problems.append(f"process group {group.get('pgid')} kept "
                            f"{group['survivors']} alive")
    holders = teardown.get("holders")
    if holders is not None:
        # v2: `ImageLifecycle.holders()` replaces the sweep; a holder this
        # run did not start is reported, never signalled, and invalidates.
        if holders.get("verified") is not True:
            problems.append("the image's holders could not be enumerated: "
                            f"{holders.get('error')}")
        elif holders.get("otherHolders"):
            problems.append("processes this run did not start hold files on "
                            f"the image: {holders['otherHolders'][:5]}")
        problems.extend(f"owned worker: {p}"
                        for p in holders.get("ownedProblems") or [])
    image = teardown.get("image")
    if isinstance(image, dict):
        problems.extend(f"image teardown: {p}"
                        for p in image.get("problems") or [])
    if "sweep" in teardown or holders is None:
        sweep = teardown.get("sweep") or {}
        if sweep.get("verified") is not True:
            problems.append("the clone's holder sweep could not run: "
                            f"{sweep.get('error')}")
        elif sweep.get("survivors"):
            problems.append(f"{sweep['survivors']} still hold the clone's "
                            "stores")
    return problems


def _candidate_module(checkout: pathlib.Path, name: str):
    """Import `name` from the CANDIDATE checkout's bin/, never this tree's."""
    bin_dir = str(pathlib.Path(checkout).resolve() / "bin")
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    return importlib.import_module(name)


def _clone_tree(source: pathlib.Path, target: pathlib.Path) -> None:
    """An APFS clone where the platform has one, else a plain copy."""
    if sys.platform == "darwin":
        result = subprocess.run(["cp", "-c", "-R", str(source), str(target)],
                                capture_output=True, text=True)
        if result.returncode == 0:
            return
    shutil.copytree(source, target)


def _retention_days_of(data_dir: pathlib.Path) -> int:
    try:
        config = json.loads((data_dir / "config.json").read_text())
    except (OSError, ValueError):
        config = {}
    block = config.get("conversation") if isinstance(config, dict) else None
    days = block.get("retention_days", 90) if isinstance(block, dict) else 90
    return int(days)


def _set_retention_days(data_dir: pathlib.Path, days: int) -> None:
    path = data_dir / "config.json"
    config = json.loads(path.read_text()) if path.exists() else {}
    config.setdefault("conversation", {})["retention_days"] = int(days)
    path.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n")


def _set_retention_stamp(data_dir: pathlib.Path, when: dt.datetime) -> None:
    with contextlib.closing(sqlite3.connect(data_dir / "conversations.db")) as conn:
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("conversation_retention_last_prune_at", when.isoformat()))
        conn.commit()


def _expiry_batch(data_dir: pathlib.Path, days: int) -> dict:
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
              ).strftime("%Y-%m-%dT%H:%M:%SZ")
    uri = f"file:{urllib.parse.quote(str(data_dir / 'conversations.db'))}?mode=ro"
    batch = {"cutoff": cutoff, "days": days}
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        for provider, table, key in (
                ("claude", "conversation_messages", "session_id"),
                ("codex", "codex_conversation_events", "conversation_key")):
            rows = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {key} IS NOT NULL "
                f"GROUP BY {key} HAVING MAX(timestamp_utc) < ?",
                (cutoff,)).fetchall()
            batch[provider] = {"groups": len(rows),
                               "rows": sum(r[0] for r in rows),
                               "largest": max((r[0] for r in rows), default=0)}
    return batch


def _expiring_group_problem(batch: dict) -> "str | None":
    largest = max(batch["claude"]["largest"], batch["codex"]["largest"])
    if largest < WRITE_BUDGET_EXPIRING_GROUP_MIN_ROWS:
        return (f"the fixture's due batch has no group of at least "
                f"{WRITE_BUDGET_EXPIRING_GROUP_MIN_ROWS} rows (largest {largest})")
    return None


_WA_WORKLOAD = None


def _wa_workload():
    """bench/write-attribution/workload.py, which owns the one I2 feed of
    the candidate kernel (Amendment 19 HR-8): `steady_evaluate` and
    `kernel_deletions` over `_lib_write_budget` from this tree's bin/."""
    global _WA_WORKLOAD
    if _WA_WORKLOAD is None:
        import importlib.util
        path = (pathlib.Path(__file__).resolve().parent / "write-attribution"
                / "workload.py")
        spec = importlib.util.spec_from_file_location("soak_wa_workload", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _WA_WORKLOAD = module
    return _WA_WORKLOAD


def _write_budget_steady(window: dict, ops: dict) -> dict:
    """The arm's I2 statistic from the candidate kernel (HR-8): every
    counter sample (a failed read is a sample without bytes, never dropped)
    with the publication count polled beside it, and the marked deletion
    operations bounded conservatively from the samples around them."""
    wa = _wa_workload()
    budget = wa._candidate("_lib_write_budget")
    samples = []
    for sample, debug in zip(window["samples"], window["diagnostics"]):
        ok = sample.get("status") == "ok" and sample.get("bytes") is not None
        samples.append(budget.CounterSample(
            int(round(float(sample["t"]) * 1e9)),
            int(sample["bytes"]) if ok else None,
            int(((debug or {}).get("tick") or {}).get("tick_seq") or 0)))
    deletions = wa.kernel_deletions(samples, _replayed_deletions(ops.values()))
    return wa.steady_evaluate(samples, deletions, start=window["start"],
                              end=window["end"],
                              warm=window.get("warm", window["start"]))


def _replayed_deletions(ops) -> list:
    """The ring's committed deletion receipts as `kernel_deletions` input:
    each one's start (`started_at`), end (+ `duration_ns`) and the fields
    its exclusion replays from (#1136: `excluded_bytes` over T1 for a
    version-3 receipt, never `process_write_bytes`)."""
    out = []
    for op in ops:
        if op.get("phase") != "delete" or op.get("outcome") != "ok":
            continue
        begun = _iso_epoch(op.get("started_at"))
        if begun is None:
            continue
        out.append({
            "began": begun,
            "ended": begun + float(op.get("duration_ns") or 0) / 1e9,
            "process_write_bytes": op.get("process_write_bytes"),
            "reservation_version": op.get("reservation_version"),
            "excluded_bytes": op.get("excluded_bytes"),
            "interval_write_bytes": op.get("interval_write_bytes"),
            "t1_ns": op.get("t1_ns"),
            "rows": op.get("rows") or 0})
    return out


def _maintenance_completeness(ops: list, start_snap, end_snap) -> "list[str]":
    """Amendment 19 HR-18: the backlog arm's operations come from a
    16-record ring polled every 15 s, which can lose records. #1136 §7.4,
    §13.10: two quiescent record endpoints bracket the window; each op_seq
    between them needs exactly one committed receipt with that `op_id`, and
    the ledger must grow bucket by bucket by the receipts' durable charges
    (`workload.bracket_problems`)."""
    return _wa_workload().bracket_problems(
        ops, start_snap, end_snap,
        missing="no record snapshots bracket the window (op_seq)")


def _record_seq_snapshot(data_dir: pathlib.Path, *, clock=time.monotonic,
                         sleep=time.sleep) -> dict:
    """The #780 record's op_seq and charged ledger by bucket, read-only, and
    taken only once no deletion is settling (#1136 §13.10: retried every
    0.5 s for up to 120 s; else the endpoint is not quiescent)."""
    wa = _wa_workload()
    record, quiescent, waits = wa.quiescent_record(
        lambda: wa.read_retention_record(data_dir / "conversations.db"),
        clock=clock, sleep=sleep)
    return wa.endpoint(record, quiescent=quiescent, waits=waits)


def _maintenance_conditions(ops: list, start: float, end: float,
                            retention) -> dict:
    """§6.3 C conditions over the published operation records."""
    def epoch(iso):
        return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()

    inside = [op for op in ops if start <= epoch(op["started_at"]) <= end]
    deletions = [op for op in inside if op["phase"] == "delete"
                 and op["outcome"] == "ok"]
    reclaims = [op for op in inside if op["phase"] == "reclaim"
                and op["outcome"] == "ok" and op["pages_reclaimed"] > 0]
    if not deletions or len(reclaims) < WRITE_BUDGET_MIN_RECLAIMS:
        return {"invalid": (f"{len(deletions)} deletion and {len(reclaims)} "
                            "reclaim operations inside the interval")}
    committed = [op for op in inside if op["outcome"] == "ok"]
    problems = [f"op {op['op_id']}: its durable charge is unknown "
                f"(settlement {op.get('settlement')})"
                for op in committed if op.get("charged_bytes") is None]
    charged = [int(op["charged_bytes"]) for op in committed
               if op.get("charged_bytes") is not None]
    # #1136 §4.7: the exact-seconds allowance (integer microseconds).
    allowance = _wa_workload().maintenance_allowance(
        start, end, max(charged, default=0))
    if sum(charged) > allowance:
        problems.append(f"charged {sum(charged)} > allowance {allowance}")
    for op in committed:
        if op.get("charged_bytes") is None:
            continue
        # Q8/Q9: the charge is recomputed from the record's own inputs; a
        # version-3 deletion's is its settled charge (#1136 §13.7).
        expected = retention.recompute_charge(op)
        if expected is None or op["charged_bytes"] != expected:
            problems.append(f"op {op['op_id']} charge != its recomputed charge")
        if (op.get("balance_before_bytes") or 0) < 0:
            problems.append(f"op {op['op_id']} started in debt")
    return {"deletions": len(deletions), "reclaims": len(reclaims),
            "chargedBytes": sum(charged), "allowanceBytes": allowance,
            "problems": problems}


# ── #1136 §13.13, §14.11: the warm-retention arm ─────────────────────────

WARM_RETENTION_SCHEMA = "dashboard-soak-warm-retention/1"


def _iso_utc(t: float) -> str:
    return dt.datetime.fromtimestamp(float(t), dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ")


def _evictions_of(debug) -> "int | None":
    """The dashboard's `writeIo.exclusionEvictions` counter (#1136), None
    when the diagnostic does not carry it."""
    value = ((debug or {}).get("writeIo") or {}).get("exclusionEvictions")
    return value if isinstance(value, int) and not isinstance(value, bool) \
        else None


def _settled_bound(op) -> "int | None":
    """L = f x (2P + 48) + 32 from a receipt's `frames_written` and
    `page_size`; None without them."""
    frames, page = op.get("frames_written"), op.get("page_size")
    if not isinstance(frames, int) or not isinstance(page, int) or page <= 0:
        return None
    return frames * (2 * page + 48) + 32


def warm_retention_report(window: dict, *, warm: float, start_snap=None,
                          end_snap=None) -> dict:
    """The arm's receipt over one measured window (pure over the samples and
    diagnostics `_measure_write_window` collected): the candidate kernel's
    trailing five-minute I2 windows of the warm interval with exclusions
    replayed from the receipts' `excluded_bytes`, each with the write-io
    ring's evictions between its base and end polls; every warm final
    publication's own process bytes; every committed deletion receipt with
    X (`interval_write_bytes`, a process-delta measure) beside L; and the
    receipt bracket (`_maintenance_completeness`)."""
    wa = _wa_workload()
    budget = wa._candidate("_lib_write_budget")
    ops = {}
    for debug in window["diagnostics"]:
        for row in (debug.get("tick") or {}).get("maintenance") or ():
            if row.get("op_id"):
                ops[_maintenance_row_key(row)] = row
    samples, polls = [], []
    for sample, debug in zip(window["samples"], window["diagnostics"]):
        ok = sample.get("status") == "ok" and sample.get("bytes") is not None
        t_ns = int(round(float(sample["t"]) * 1e9))
        samples.append(budget.CounterSample(
            t_ns, int(sample["bytes"]) if ok else None,
            int(((debug or {}).get("tick") or {}).get("tick_seq") or 0)))
        polls.append((t_ns, _evictions_of(debug)))
    deletions = wa.kernel_deletions(samples, _replayed_deletions(ops.values()))
    warm_ns = int(round(float(warm) * 1e9))
    end = float(window["end"])
    windows = []
    for index, sample in enumerate(samples):
        if sample.bytes is None or not (
                warm_ns + budget.WINDOW_SECONDS * 1_000_000_000
                <= sample.t_ns <= int(round(end * 1e9))):
            continue
        stat = budget.steady_statistic(samples, deletions, now_ns=sample.t_ns,
                                       warm_admitted_ns=warm_ns)
        span_s = (stat.window_seconds if stat.window_seconds is not None
                  else float(budget.WINDOW_SECONDS))
        base_ns = sample.t_ns - int(round(span_s * 1e9))
        base = [ev for t_ns, ev in polls[:index + 1] if t_ns <= base_ns]
        before = base[-1] if base else None
        after = polls[index][1]
        windows.append({
            "startAt": _iso_utc(base_ns / 1e9), "endAt": _iso_utc(sample.t_ns / 1e9),
            "bytes": stat.bytes_written, "qualified": stat.status == "qualified",
            "status": stat.status, "reasons": list(stat.reasons),
            "publications": stat.publications,
            "meanBytesPerPublication": stat.mean_bytes_per_publication,
            "excludedBytes": stat.excluded_bytes,
            "exclusionEvictions": (None if before is None or after is None
                                   else after - before)})
    publications, seen = [], set()
    for debug in window["diagnostics"]:
        for rec in (debug.get("tick") or {}).get("records") or ():
            seq = rec.get("seq")
            if seq in seen or rec.get("publication") != "final" or rec.get("cold"):
                continue
            at = _iso_epoch(rec.get("published_at"))
            if at is None or not warm <= at <= end:
                continue
            seen.add(seq)
            nbytes = rec.get("process_write_bytes")
            publications.append({
                "at": rec.get("published_at"), "seq": seq, "bytes": nbytes,
                "qualified": (rec.get("write_status") == "ok"
                              and not rec.get("write_overlap")
                              and isinstance(nbytes, int))})
    publications.sort(key=lambda p: p["seq"])
    receipts = {}
    for op in ops.values():
        if op.get("phase") == "delete" and op.get("outcome") == "ok":
            receipts.setdefault(op.get("op_id"), op)
    rows = []
    for op_id in sorted(receipts):
        op = receipts[op_id]
        began = _iso_epoch(op.get("started_at"))
        ended = None if began is None else (
            began + float(op.get("duration_ns") or 0) / 1e9)
        rows.append({
            "opId": op_id, "startedAt": op.get("started_at"),
            "rows": op.get("rows"), "reservationVersion":
                op.get("reservation_version"),
            "settlement": op.get("settlement"),
            "settlementReason": op.get("settlement_reason"),
            "chargeBasis": op.get("charge_basis"),
            "processWriteBytes": op.get("interval_write_bytes"),
            "L": _settled_bound(op),
            "excludedBytes": op.get("excluded_bytes"),
            "chargedBytes": op.get("charged_bytes"),
            "reservedBytes": op.get("reserved_bytes"),
            "inWarmInterval": (began is not None and warm <= began
                               and ended <= end)})
    in_warm = [ev for t_ns, ev in polls if t_ns >= warm_ns]
    total = (None if not in_warm or None in in_warm
             else in_warm[-1] - in_warm[0])
    ratios = sorted(r["processWriteBytes"] / r["L"] for r in rows
                    if isinstance(r["processWriteBytes"], int)
                    and isinstance(r["L"], int) and r["L"] > 0)
    bracket = _maintenance_completeness(list(ops.values()), start_snap, end_snap)
    qualified = [w for w in windows if w["qualified"]]
    return {
        "schema": WARM_RETENTION_SCHEMA,
        "warmAdmittedAt": _iso_utc(warm), "endedAt": _iso_utc(end),
        "warmSeconds": end - float(warm),
        "windows": windows, "publications": publications, "deletions": rows,
        "exclusionEvictions": total,
        "summary": {
            "qualifiedWindows": len(qualified),
            "qualifiedPublications": sum(1 for p in publications
                                         if p["qualified"]),
            "settledMeasured": sum(
                1 for r in rows if r["inWarmInterval"]
                and r["settlement"] == "settled"
                and r["chargeBasis"] == "measured"),
            "settlements": dict(collections.Counter(
                r["settlement"] for r in rows)),
            # #1136 review F12: deletions whose durable charge is unknown
            # (the kit's soak verdict fails on any).
            "unknownCharges": sum(1 for r in rows
                                  if r["chargedBytes"] is None),
            "worstWindowBytesPerMinute": max(
                (w["bytes"] * 60 / max(1e-9, (_iso_epoch(w["endAt"])
                                              - _iso_epoch(w["startAt"])))
                 for w in qualified), default=None),
            # X/L: the process's bytes inside each deletion's first
            # transaction over its L, a process-delta ratio that makes no
            # claim about which thread wrote them (§14.11).
            "xOverL": {"n": len(ratios),
                       "min": ratios[0] if ratios else None,
                       "p50": percentile(ratios, 0.5) if ratios else None,
                       "p95": percentile(ratios, 0.95) if ratios else None,
                       "max": ratios[-1] if ratios else None}},
        "receipts": {"complete": not bracket, "problems": bracket,
                     "recordSnapshots": {"start": start_snap, "end": end_snap}},
    }


def _check_in_place_fixture(fixture: pathlib.Path,
                            out_dir: pathlib.Path) -> None:
    """`--in-place` runs the dashboard on `fixture` itself, so the fixture's
    normalization marker must name exactly that root: its conversation
    source rows and cursors are keyed by the marker root's absolute paths,
    and a dashboard on a relocated store would re-ingest the whole corpus
    or fail the prepared-cursor check. `--root` (the arm's evidence) must
    not lie inside the disposable fixture."""
    marker_path = fixture / _NORMALIZED_MARKER
    try:
        marker = _strict_json(marker_path.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f"--in-place needs the fixture's {_NORMALIZED_MARKER}"
                         f" marker: {exc}") from exc
    named = marker.get("root") if isinstance(marker, dict) else None
    if not isinstance(named, str) or not named:
        raise ValueError(f"--in-place: the fixture's marker {marker_path} "
                         "names no root")
    if os.path.realpath(named) != os.path.realpath(fixture):
        raise ValueError(f"--in-place: the fixture's marker root {named} is "
                         f"not the fixture {fixture}; run the arm on the "
                         "image attached at that root")
    if out_dir == fixture or fixture in out_dir.parents:
        raise ValueError(f"--in-place: --root {out_dir} lies inside the "
                         f"fixture {fixture}")


def run_warm_retention_arm(args) -> dict:
    """#1136 §13.13: the candidate dashboard on an APFS clone of
    `--fixture-copy` under `--root`, with retention due (one day shorter
    than the clone's setting, the prune stamp rewound 25 h at warm
    admission) and funded, measured for `--duration-seconds` after warm
    admission. Reuses the write-budget leg's warm admission, its sampling
    window and its kernel; the receipt is `warm_retention_report`, written
    to `--warm-retention-out`. Raises when the arm cannot run.

    With `--in-place` the fixture is a disposable store at its canonical
    root (`_check_in_place_fixture`): no clone is made, the candidate's
    foreground `db rebuild --db stats` runs first (the store was prepared
    with another tree) and `--root` holds only the arm's evidence."""
    fixture = pathlib.Path(args.fixture_copy).expanduser().resolve()
    if not (fixture / "data" / "conversations.db").is_file():
        raise ValueError(f"the fixture has no data/conversations.db: {fixture}")
    out_dir = pathlib.Path(args.root).expanduser().resolve()
    in_place = bool(getattr(args, "in_place", False))
    if in_place:
        _check_in_place_fixture(fixture, out_dir)
    out_dir.mkdir(parents=True, exist_ok=False)
    if in_place:
        root = fixture
    else:
        root = out_dir / "clone"
        _clone_tree(fixture, root)
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    binary = checkout / "bin" / "cctally"
    data_dir = root / "data"
    env = _write_budget_env(root)
    _checked(subprocess.run(_product(checkout, "config", "set",
                                     "update.check.enabled", "false"),
                            env=env, capture_output=True, text=True,
                            timeout=600),
             "config set update.check.enabled false")
    stats_rebuild = None
    if in_place:
        began = time.monotonic()
        done = _foreground_stats_rebuild(binary, env, "in-place fixture")
        try:
            parsed = json.loads(done.stdout) if done.stdout else None
        except ValueError:
            parsed = None
        stats_rebuild = {"exit": done.returncode,
                         "seconds": round(time.monotonic() - began, 3),
                         "result": parsed}
    days = max(1, _retention_days_of(data_dir) - 1)
    _set_retention_days(data_dir, days)
    _set_retention_stamp(data_dir, dt.datetime.now(dt.timezone.utc))
    retention = _candidate_module(checkout, "_lib_conversation_retention")
    wa = _wa_workload()
    now = dt.datetime.now(dt.timezone.utc)
    state = retention.PacingState.from_record(
        wa.read_retention_record(data_dir / "conversations.db"), now)
    setup = {"fixture": str(fixture),
             "clone": None if in_place else str(root),
             "inPlace": in_place, "statsRebuild": stats_rebuild,
             "checkout": str(checkout), "retentionDays": days,
             "availableBytesAtStart": state.available(now)}
    wio = _harness_write_io()
    admit_deadline = time.monotonic() + WRITE_BUDGET_ADMISSION_SECONDS
    with _live_regime_dashboard(
            root, binary, env, args.sync_interval, reap_family=True,
            final_write_bytes=lambda pid: wio.ProcessWriteCounter(
                pid=pid).read(),
            log_path=out_dir / "regime-dashboard.log") as live:
        _await_warm_publication(live.port, "warm-retention",
                                deadline=admit_deadline)
        warm = time.time()
        # Retention due from warm admission on (§13.13).
        _set_retention_stamp(data_dir, dt.datetime.now(dt.timezone.utc)
                             - dt.timedelta(hours=25))
        setup["batch"] = _expiry_batch(data_dir, days)
        start_snap = _record_seq_snapshot(data_dir)
        window = _measure_write_window(
            live, args.duration_seconds,
            wio.ProcessWriteCounter(pid=live.proc.pid))
        end_snap = _record_seq_snapshot(data_dir)
    report = warm_retention_report(window, warm=warm, start_snap=start_snap,
                                   end_snap=end_snap)
    report["setup"] = setup
    report["dashboard"] = getattr(live, "teardown", None)
    return report


def _measure_write_window(live, seconds: float, counter, *,
                          append_root: "pathlib.Path | None" = None,
                          midway=None, midway_after: float = 0.0) -> dict:
    samples, diagnostics, rss, latencies = [], [], [], []
    stop = threading.Event()
    appended = {"events": 0}

    def appender():
        try:
            while not stop.wait(WRITE_BUDGET_APPEND_INTERVAL_SECONDS):
                for provider in ("claude", "codex"):
                    _append_provider_event(append_root, provider,
                                           f"wb-{secrets.token_hex(6)}")
                    appended["events"] += 1
        except Exception as exc:  # noqa: BLE001 - a dead appender invalidates
            appended["error"] = f"{type(exc).__name__}: {exc}"

    thread = (threading.Thread(target=appender, daemon=True)
              if append_root is not None else None)
    started = time.time()
    began = time.monotonic()
    deadline = began + seconds
    midway_result = None
    if thread is not None:
        thread.start()
    try:
        while True:
            if live.proc.poll() is not None:
                raise RuntimeError("write-budget dashboard exited")
            if (midway is not None and midway_result is None
                    and time.monotonic() - began >= midway_after):
                midway_result = {"at": time.time(), "result": midway()}
            reading = counter.read()
            debug, latency = _live_debug(live.port)
            now = time.time()
            samples.append({"t": now, "bytes": reading.value,
                            "status": reading.status})
            diagnostics.append(debug)
            latencies.append(latency)
            rss.append({"t": now, **_process_sample(live.proc.pid)})
            if time.monotonic() >= deadline:
                break
            time.sleep(WRITE_BUDGET_SAMPLE_SECONDS)
    finally:
        stop.set()
        if thread is not None:
            thread.join(5)
    return {"start": started, "end": time.time(), "samples": samples,
            "diagnostics": diagnostics, "rss": rss,
            "apiLatenciesMs": latencies, "appendedEvents": appended["events"],
            "appenderError": appended.get("error"),
            "midway": midway_result}


def _drain_before_admission(checkout: pathlib.Path, env: dict,
                            root: pathlib.Path, *, run=None,
                            deadline_s: float = WRITE_BUDGET_ADMISSION_SECONDS,
                            image_manifest: "pathlib.Path | None" = None
                            ) -> "tuple[dict, str | None]":
    """§6.4 (Q11): the same drained admission as §6.3 - the candidate's
    unbudgeted `cache-sync --source all` plus a verification pass, admitted
    only on the certifiable-sync predicates (`catchup.py`). Returns the
    receipt and the reason the arm is invalid, if it is. `deadline_s` is
    what remains of the arm's one admission deadline (Amendment 19 HR-21:
    the drain and the warm admission share it). With `image_manifest`
    (preparation v2) catchup runs in its image mode,
    `WRITE_ATTRIBUTION_INPUTS=image:<manifest>`; `root` is then the arm's
    evidence root, never the data root."""
    out = root / "catchup.json"
    runner = subprocess.run if run is None else run
    if image_manifest is not None:
        env = {**env, "WRITE_ATTRIBUTION_INPUTS": f"image:{image_manifest}"}
    if deadline_s <= 0:
        return {}, "the admission deadline expired before the drain"
    try:
        child = runner(
            [sys.executable, str(_CATCHUP_TOOL), "--tree", str(checkout),
             "--out", str(out), "--deadline-s", str(int(deadline_s))],
            env=env, capture_output=True, text=True,
            timeout=deadline_s + 60)
    except subprocess.TimeoutExpired:
        return {}, "the drain overran its admission deadline"
    receipt = json.loads(out.read_text()) if out.exists() else {}
    if child.returncode != 0 or not receipt.get("admitted"):
        return receipt, ("the fixture's backlog was not drained: "
                         + "; ".join(receipt.get("problems") or
                                     [child.stderr.strip()[-200:]]))
    return receipt, None


def _maintenance_row_key(row: dict) -> tuple:
    """One maintenance ring record's identity across overlapping polls
    (#937 SD10): its ring `seq` with its phase, op_id, outcome and start. A
    skipped reclaim chunk carries the op_id (the record's op_seq) of the
    chunk committed just before it in the same visit, so (phase, op_id)
    alone collapses the two and drops the committed chunk and its charge."""
    return (row.get("seq"), row.get("phase"), row.get("op_id"),
            row.get("outcome"), row.get("started_at"))


def _write_budget_metrics(window: dict) -> dict:
    bad = [s["status"] for s in window["samples"] if s["status"] != "ok"]
    ops = {}
    for debug in window["diagnostics"]:
        for row in (debug.get("tick") or {}).get("maintenance") or ():
            if row.get("op_id"):
                ops[_maintenance_row_key(row)] = row
    # Amendment 19 HR-8: the candidate kernel's statistic and its rules.
    steady = _write_budget_steady(window, ops)
    # Q18: warm, in-window full builds only (cold and out-of-window records
    # excluded), with their raw samples, counts and completeness.
    full = _warm_full_builds(window["diagnostics"], window["start"],
                             window["end"],
                             polled_at=[s["t"] for s in window["samples"]])
    return {
        "counterStatus": bad[0] if bad else "ok",
        "steady": steady,
        "worstBytesPerMinute": steady["worstBytesPerMinute"],
        "worstBytesPerPublication": steady["worstBytesPerPublication"],
        "windows": steady["qualified"],
        "operations": sorted(ops.values(), key=lambda o: (
            o["op_id"], o.get("seq") or 0)),
        "fullBuild": full,
        "fullBuildP50Ms": full["p50Ms"],
        "fullBuildP95Ms": full["p95Ms"],
        "apiP95Ms": percentile(window["apiLatenciesMs"], 0.95),
        "rssMaxBytes": max(r["rssBytes"] for r in window["rss"]),
        "rssSlopeBytesPerSecond": linear_slope(window["rss"], "t", "rssBytes"),
        "appendedEvents": window["appendedEvents"],
        "start": window["start"], "end": window["end"],
    }


def _child_env(data_root: "pathlib.Path | None",
               tmp: pathlib.Path) -> dict:
    """The one base of every write-budget child's environment, v1 and v2
    (#937 F13): `_fixture_env(data_root)`'s isolated roots for a product
    child (the inherited environment for a tool), TMPDIR at `tmp` and
    PYTHONDONTWRITEBYTECODE=1. An inherited WRITE_ATTRIBUTION_INPUTS never
    selects catchup's input mode; the drain sets it explicitly."""
    env = (_fixture_env(pathlib.Path(data_root), production_shaped=True)
           if data_root is not None else dict(os.environ))
    env.pop("WRITE_ATTRIBUTION_INPUTS", None)
    env.pop(_soak_image().OWNER_TOKEN_ENV, None)
    tmp = pathlib.Path(tmp)
    tmp.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(tmp) + os.sep
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _write_budget_env(root: pathlib.Path) -> dict:
    """The v1 arm's environment: the fixture's isolated roots, and TMPDIR
    under the clone so temp files stay on the clone's (external) volume."""
    return _child_env(root, root / "tmp")


def _write_volumes(window: "dict | None", children: list,
                   dashboard: "dict | None") -> dict:
    """Setup, measured and terminal write volume, recorded separately: the
    setup children's own counters (read at exit) and the dashboard's bytes
    before the window; the window's bytes; the dashboard's bytes from the
    window's last sample to its exit."""
    ok = [s["bytes"] for s in (window or {}).get("samples") or ()
          if s.get("status") == "ok"]
    first, last = (ok[0], ok[-1]) if ok else (None, None)
    final = (dashboard or {}).get("finalWriteBytes")
    setup = [{"label": c["label"], "writeBytes": c["writeBytes"],
              "writeStatus": c["writeStatus"]} for c in children]
    return {"setup": {"children": setup,
                      "childrenBytes": (None if any(c["writeBytes"] is None
                                                    for c in setup)
                                        else sum(c["writeBytes"] for c in setup)),
                      "dashboardBeforeWindowBytes": first},
            "measuredBytes": None if first is None else last - first,
            "terminalBytes": (None if final is None or last is None
                              else final - last),
            "terminalStatus": (dashboard or {}).get("finalWriteStatus")}


def _run_write_budget_arm(args, name: str, *, p1_bundle, p1_receipt: dict,
                          data_root: pathlib.Path, evidence_root: pathlib.Path,
                          checkout: pathlib.Path, job,
                          capture: bool = False) -> dict:
    """One arm on its own clone of the tree's P1 image (spec §5.5, steps
    1-6): verify the P1 seal, clonefile and attach at the data root, require
    identity equality with the P1 seal before any product process starts,
    run v1's remaining per-arm preparation, admit in catchup's image mode,
    measure, then tear down through the job's lifecycle owner and remove the
    arm's bundle. Every log, receipt and the dashboard log go to
    `evidence_root` on the backing volume, never under `data_root`.
    `capture` measures the `56e66f07a` reference (Q18): no candidate module
    is imported from that checkout, the candidate-specific maintenance gates
    are not applied, and the raw diagnostics are returned for the
    reference's evidence."""
    si = _soak_image()
    checkout = pathlib.Path(checkout)
    data_root = pathlib.Path(data_root)
    evidence_root = pathlib.Path(evidence_root)
    working = pathlib.Path(job.working_root)
    mode = "reference" if capture else "candidate"
    if working not in evidence_root.parents:
        raise ValueError(f"the evidence root {evidence_root} is not under the "
                         f"working root {working}")
    evidence_root.mkdir(parents=True, exist_ok=False)
    binary = checkout / "bin" / "cctally"
    data_dir = data_root / "data"
    record = {"arm": name, "mode": mode, "root": str(data_root),
              "evidenceRoot": str(evidence_root),
              "preparationVersion": WRITE_BUDGET_PREPARATION["version"],
              "setup": {}, "admission": {}}
    try:
        seal_problems = si.seal_metadata_problems(
            (p1_receipt or {}).get("seal") or {}, pathlib.Path(p1_bundle))
    except (OSError, ValueError) as exc:
        seal_problems = [f"unreadable ({exc})"]
    if seal_problems:
        record["invalid"] = ("the P1 bundle does not match its seal: "
                             + "; ".join(seal_problems[:5]))
        return record
    arm_bundle = working / f"arm-{mode}-{name}-{_utc_stamp()}.sparsebundle"
    si.clonefile_bundle(pathlib.Path(p1_bundle), arm_bundle)
    record["bundle"] = str(arm_bundle)
    wio = _harness_write_io()
    attached = runner = live = window = None
    days = retention = None
    try:
        attached = job.lifecycle.attach(arm_bundle)
        record["image"] = attached.as_dict()
        # Step 2 (D1, D2): identity equality, before any product process.
        equality = si.identity_equality(
            attached, si.source_inventory(data_root), p1_receipt)
        manifest = si.write_admission_inputs(evidence_root / "admission",
                                             equality)
        record["identity"] = {
            "passed": equality["passed"], "problems": equality["problems"],
            "deviceMismatch": equality["deviceMismatch"],
            "manifestSha256": equality["manifestSha256"],
            "receipt": str(evidence_root / "admission" /
                           "identity-receipt.json")}
        if not equality["passed"]:
            record["invalid"] = ("identity equality with the P1 seal: "
                                 + "; ".join(equality["problems"][:5]))
            return record
        job.check()
        # Step 3: v1's remaining per-arm preparation, recorded as setup.
        env = _v2_env(_V2Step(f"arm-{mode}-{name}", working, data_root))
        runner = job.run(evidence_root / "logs")
        _checked(runner(_product(checkout, "config", "set",
                                 "update.check.enabled", "false"),
                        env=env, capture_output=True, text=True,
                        timeout=max(1.0, job.remaining())),
                 "config set update.check.enabled false")
        if name in ("idle", "append"):
            record["setup"]["compaction"] = _compact_reclaim_backlog(
                binary, env, data_dir,
                timeout_seconds=RECLAIM_COMPACTION_TIMEOUT_SECONDS, run=runner)
        else:
            days = max(1, _retention_days_of(data_dir) - 1)
            _set_retention_days(data_dir, days)
        _set_retention_stamp(data_dir, dt.datetime.now(dt.timezone.utc))
        retention = (None if capture else
                     _candidate_module(checkout, "_lib_conversation_retention"))
        job.check()
        # Step 4: image-mode admission. Amendment 19 HR-21: ONE 900 s
        # deadline covers the drain and the warm admission, as in §6.3.
        admit_deadline = time.monotonic() + WRITE_BUDGET_ADMISSION_SECONDS
        receipt, problem = _drain_before_admission(
            checkout, env, evidence_root, run=runner,
            deadline_s=admit_deadline - time.monotonic(),
            image_manifest=manifest)
        record["setup"]["catchUp"] = receipt
        record["admission"].update({
            "deadlineSeconds": WRITE_BUDGET_ADMISSION_SECONDS,
            "inputMode": receipt.get("inputMode"),
            "catchUpAdmitted": bool(receipt.get("admitted")),
            "catchUpElapsedS": receipt.get("elapsedS"),
            "catchUpProblems": receipt.get("problems") or []})
        if problem:
            record["invalid"] = problem
            return record
        job.check()
        # Step 5: measure, unchanged from v1; appends go to the data root,
        # whose glob and stored spelling agree by construction.
        with _live_regime_dashboard(
                data_root, binary, env, args.sync_interval, reap_family=True,
                final_write_bytes=lambda pid: wio.ProcessWriteCounter(
                    pid=pid).read(),
                log_path=evidence_root / "regime-dashboard.log",
                on_spawn=job.register) as live:
            try:
                _await_warm_publication(live.port, f"write-budget {name}",
                                        deadline=admit_deadline)
            except RuntimeError as exc:
                record["invalid"] = (f"no warm admission inside the "
                                     f"{WRITE_BUDGET_ADMISSION_SECONDS} s "
                                     f"admission deadline ({exc})")
                return record
            record["admission"]["warmAdmittedAt"] = time.time()
            midway = None
            if name == "backlog":
                # The batch the rewind will make due is checked now (an arm
                # without a large expiring group is invalid before it
                # measures) and recorded again at the rewind (Q8).
                problem = _expiring_group_problem(_expiry_batch(data_dir, days))
                if problem:
                    record["invalid"] = problem
                    return record

                def midway():
                    batch = _expiry_batch(data_dir, days)
                    _set_retention_stamp(
                        data_dir,
                        dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=25))
                    return batch
            seq_start = (_record_seq_snapshot(data_dir)
                         if name == "backlog" else None)
            window = _measure_write_window(
                live, WRITE_BUDGET_SECONDS[name],
                wio.ProcessWriteCounter(pid=live.proc.pid),
                append_root=data_root if name == "append" else None,
                midway=midway, midway_after=WRITE_BUDGET_REWIND_AFTER_SECONDS)
            window["warm"] = record["admission"]["warmAdmittedAt"]
            if window.get("appenderError"):
                record["invalid"] = ("the appender failed "
                                     f"({window['appenderError']}); a dead "
                                     "appender invalidates the workload")
            if name == "backlog":
                window["recordSnapshots"] = {
                    "start": seq_start, "end": _record_seq_snapshot(data_dir)}
    finally:
        # Step 6: the lifecycle owner tears down; evidence is already under
        # the evidence root.
        children = list(getattr(runner, "records", None) or [])
        teardown = {
            "setupChildren": [{key: child.get(key) for key in
                               ("label", "returncode", "timedOut", "durationS",
                                "group")} for child in children],
            "dashboard": getattr(live, "teardown", None)}
        if attached is not None:
            try:
                # #937 SD7: this job's owned detached workers (a product
                # worker a recorded child started in its own session) are
                # reaped first; only a holder neither recorded nor owned is
                # an other holder, reported and never signalled.
                owned, owned_problems = job.lifecycle.reap_owned_workers()
                found = job.lifecycle.holders()
                teardown["holders"] = {
                    "verified": True,
                    "recorded": sorted(int(h["pid"]) for h in found
                                       if h.get("recorded")),
                    "ownedWorkers": owned,
                    "ownedProblems": owned_problems,
                    "otherHolders": [
                        {"pid": h.get("pid"), "command": h.get("command")}
                        for h in found
                        if not h.get("recorded") and not h.get("owned")]}
            except si.HolderEnumerationFailed as exc:
                teardown["holders"] = {"verified": False, "error": str(exc),
                                       "otherHolders": []}
            teardown["image"] = job.lifecycle.detach(attached).as_dict()
        record["teardown"] = teardown
        record["writes"] = _write_volumes(window, children,
                                          teardown["dashboard"])
        problems = _teardown_problems(teardown)
        if problems and not record.get("invalid"):
            record["invalid"] = "teardown: " + "; ".join(problems)
        stopped = _stop_problems(job)
        if stopped and not record.get("invalid"):
            # #937 F1: a stop during in-process work invalidates the arm.
            record["invalid"] = "; ".join(stopped)
        image = teardown.get("image") or {}
        if (attached is not None and not image.get("problems")
                and arm_bundle.is_dir()):
            # Session-created data: removed once the image is detached.
            shutil.rmtree(arm_bundle)
            record["bundleRemoved"] = True
    metrics = _write_budget_metrics(window)
    record["metrics"] = metrics
    record["window"] = {"start": window["start"], "end": window["end"]}
    if name == "backlog":
        record["setup"]["batch"] = (window.get("midway") or {}).get("result")
        record["setup"]["rewoundAt"] = (window.get("midway") or {}).get("at")
        if capture:
            record["maintenance"] = {
                "applies": False, "problems": [],
                "reason": "candidate-specific maintenance gates do not bind "
                          "the 56e66f07a reference (dc15)"}
        else:
            conditions = _maintenance_conditions(
                metrics["operations"], window["start"], window["end"],
                retention)
            if "invalid" in conditions and not record.get("invalid"):
                record["invalid"] = conditions["invalid"]
            snaps = window.get("recordSnapshots") or {}
            lost = _maintenance_completeness(
                metrics["operations"], snaps.get("start"), snaps.get("end"))
            conditions["completeness"] = {"complete": not lost,
                                          "problems": lost,
                                          "recordSnapshots": snaps}
            if lost and not record.get("invalid"):
                record["invalid"] = "operation records: " + "; ".join(lost)
            record["maintenance"] = conditions
        record["i4"] = WRITE_BUDGET_I4_NOTE
    if capture:
        record["diagnostics"] = window["diagnostics"]
        # #937 SD8: the poll times the collector's tail edge used, so the
        # loader recomputes completeness exactly as the capture judged it.
        record["polledAt"] = [s["t"] for s in window["samples"]]
    return record


def _requested_arms(leg: dict) -> list:
    requested = leg.get("requestedArms")
    return list(requested if requested is not None else (leg.get("arms") or {}))


def full_build_gate(leg: dict) -> dict:
    """Per arm, the Q18 full-build evaluation. Pure: `leg` is the receipt.
    Gated arms compare the candidate's warm p50/p95 with the qualified
    reference's for the same arm (exact rational compare: <= 6/5, equality
    passes); idle reports not applicable on complete evidence."""
    reference = leg.get("baselineReference")
    reference_ok = isinstance(reference, dict) and reference.get("valid") is True
    # #937 (01a1c114 Q1): a usable reference qualifies arm by arm.
    usable = isinstance(reference, dict) and reference.get("usable") is True
    out = {}
    for name, arm in (leg.get("arms") or {}).items():
        if not isinstance(arm, dict) or arm.get("invalid") or "metrics" not in arm:
            continue
        metrics = arm["metrics"]
        full = metrics.get("fullBuild")
        if name not in WRITE_BUDGET_GATED_ARMS:
            if not isinstance(full, dict) or full.get("complete") is not True:
                out[name] = {"gated": False, "valid": False, "problems": list(
                    (full or {}).get("problems")
                    or ["no full-build instrumentation"])}
            elif not full.get("n"):
                out[name] = {"gated": False, "valid": True,
                             "applicable": False, "n": 0, "p50Ms": None,
                             "p95Ms": None,
                             "reason": "no warm full build in the idle window "
                                       "(complete tick evidence)"}
            else:
                out[name] = {"gated": False, "valid": True, "applicable": True,
                             "n": full["n"],
                             "p50Ms": metrics.get("fullBuildP50Ms"),
                             "p95Ms": metrics.get("fullBuildP95Ms"),
                             "reason": "idle is not a gated arm; absolute "
                                       "values reported"}
            continue
        candidate = {"n": (full or {}).get("n"),
                     "p50Ms": metrics.get("fullBuildP50Ms"),
                     "p95Ms": metrics.get("fullBuildP95Ms")}
        problems = []
        if not isinstance(full, dict):
            problems.append("no full-build instrumentation")
        else:
            if full.get("complete") is not True:
                problems.extend(full.get("problems") or ["incomplete tick evidence"])
            if not full.get("n"):
                problems.append("no warm full build in the window")
        for q in ("p50Ms", "p95Ms"):
            if not _positive_finite(candidate[q]):
                problems.append(f"candidate {q} {candidate[q]!r} is missing, "
                                "nonfinite or nonpositive")
        ref_arm = ((reference.get("arms") or {}).get(name)
                   if reference_ok or usable else None)
        uncertified = (not reference_ok and isinstance(ref_arm, dict)
                       and ref_arm.get("population") == "empty")
        if (not reference_ok and isinstance(ref_arm, dict)
                and ref_arm.get("qualified") is not True):
            ref_arm = None
        matched = None
        if uncertified:
            # INVALID whatever the candidate's samples (01a1c114 Q3).
            problems.append(WRITE_BUDGET_UNCERTIFIED)
        elif not isinstance(ref_arm, dict):
            problems.append("no qualified 56e66f07a reference for this arm")
        else:
            matched = {key: ref_arm.get(key) for key in ("n", "p50Ms", "p95Ms")}
            for q in ("p50Ms", "p95Ms"):
                if not _positive_finite(matched[q]):
                    problems.append(f"reference {q} {matched[q]!r} is missing, "
                                    "nonfinite or nonpositive")
        entry = {"gated": True, "valid": not problems, "problems": problems,
                 "factor": WRITE_BUDGET_FULL_BUILD_FACTOR,
                 "candidate": candidate, "reference": matched,
                 "ratios": None, "failures": []}
        if uncertified:
            entry["uncertified"] = True
        if not problems:
            entry["ratios"] = {q: candidate[q] / matched[q]
                               for q in ("p50Ms", "p95Ms")}
            entry["failures"] = [
                q for q in ("p50Ms", "p95Ms")
                if fractions.Fraction(candidate[q])
                > _WRITE_BUDGET_FACTOR * fractions.Fraction(matched[q])]
        out[name] = entry
    return out


def write_budget_invalid_reasons(leg: dict) -> "list[str]":
    """Why the leg cannot carry a verdict ([] when it can): an invalid arm,
    a missing or unqualified reference while a gated arm is requested, or
    incomplete or empty full-build evidence. Pure."""
    reasons = [f"{name}: {arm['invalid']}"
               for name, arm in (leg.get("arms") or {}).items()
               if isinstance(arm, dict) and arm.get("invalid")]
    # Amendment 19 HR-21 / HR-8: a failed write counter, or a window the
    # candidate kernel cannot qualify, is missing evidence - INVALID, never
    # a FAIL.
    reasons.extend(_steady_invalid_reasons(leg))
    attestation = leg.get("imageAttestation")
    if isinstance(attestation, dict) and attestation.get("problems"):
        reasons.append("imageAttestation: "
                       + "; ".join(attestation["problems"]))
    reasons.extend(f"job: {problem}" for problem in leg.get("jobProblems") or [])
    if any(name in WRITE_BUDGET_GATED_ARMS for name in _requested_arms(leg)):
        reference = leg.get("baselineReference")
        if not isinstance(reference, dict):
            reasons.append("baselineReference: missing (capture one with "
                           "--capture-baseline-reference; dc15 F1)")
        elif reference.get("valid") is not True:
            reasons.append("baselineReference: " + "; ".join(
                reference.get("problems") or ["invalid"]))
    for name, gate in full_build_gate(leg).items():
        if not gate["valid"]:
            reasons.append(f"{name}: full build: "
                           + "; ".join(gate["problems"]))
    return reasons


def _steady_invalid_reasons(leg: dict) -> "list[str]":
    out = []
    for name, arm in (leg.get("arms") or {}).items():
        if not isinstance(arm, dict) or arm.get("invalid") or "metrics" not in arm:
            continue
        metrics = arm["metrics"]
        if metrics.get("counterStatus") != "ok":
            out.append(f"{name}: write counter {metrics.get('counterStatus')}")
            continue
        steady = metrics.get("steady")
        if not isinstance(steady, dict):
            out.append(f"{name}: no kernel steady statistic")
        elif not steady.get("valid"):
            out.append(f"{name}: " + "; ".join(steady.get("problems")
                                                 or ["the kernel's statistic "
                                                     "is invalid"]))
    return out


def evaluate_write_budget_leg(leg: dict) -> list:
    """Every gate the leg applies. Pure: `leg` is the receipt."""
    limits = leg["limits"]
    problems = []
    if any(name in WRITE_BUDGET_GATED_ARMS for name in _requested_arms(leg)):
        reference = leg.get("baselineReference")
        if not isinstance(reference, dict) or reference.get("valid") is not True:
            problems.append("baseline reference INVALID: " + "; ".join(
                (reference or {}).get("problems") or ["missing"]))
    gates = full_build_gate(leg)
    for name in WRITE_BUDGET_ARMS:
        arm = (leg.get("arms") or {}).get(name)
        if arm is None:
            problems.append(f"{name}: arm missing")
            continue
        if arm.get("invalid"):
            problems.append(f"{name}: INVALID: {arm['invalid']}")
            continue
        metrics = arm["metrics"]
        gate = gates.get(name)
        if gate is not None and not gate["valid"]:
            problems.append(f"{name}: INVALID: full build: "
                            + "; ".join(gate["problems"]))
        elif gate is not None and gate["gated"]:
            for q in gate["failures"]:
                field = "fullBuild" + q[0].upper() + q[1:]
                problems.append(
                    f"{name}: {field} {gate['candidate'][q]:.0f} over 1.2 x "
                    f"the 56e66f07a reference {gate['reference'][q]:.0f} "
                    f"(ratio {gate['ratios'][q]:.3f})")
        if metrics["counterStatus"] != "ok":
            problems.append(f"{name}: INVALID: write counter "
                            f"{metrics['counterStatus']}")
            continue
        steady = metrics.get("steady")
        if not isinstance(steady, dict) or not steady.get("valid"):
            problems.append(f"{name}: INVALID: " + "; ".join(
                (steady or {}).get("problems") or ["no kernel steady statistic"]))
            continue
        worst = metrics["worstBytesPerMinute"]
        if worst is None:
            problems.append(f"{name}: no five-minute window")
        elif worst > limits["bytesPerMinute"]:
            problems.append(f"{name}: {worst:.0f} B/min over the "
                            f"{limits['bytesPerMinute']} B/min limit")
        per_pub = metrics["worstBytesPerPublication"]
        if per_pub is not None and per_pub > limits["bytesPerPublication"]:
            problems.append(f"{name}: {per_pub:.0f} B/publication over the "
                            f"{limits['bytesPerPublication']} limit")
        if metrics["rssMaxBytes"] > PROCESS_CEILING_BYTES:
            problems.append(f"{name}: RSS {metrics['rssMaxBytes']} over ceiling")
        if metrics["rssSlopeBytesPerSecond"] > RSS_SLOPE_CEILING_BYTES_PER_SECOND:
            problems.append(f"{name}: RSS slope over ceiling")
        value = metrics.get("apiP95Ms")
        if value is not None and value > API_P95_CEILING_MS:
            problems.append(f"{name}: apiP95Ms {value:.0f} over "
                            f"{API_P95_CEILING_MS:.0f}")
        if name == "backlog":
            problems.extend(f"backlog: {p}"
                            for p in arm["maintenance"]["problems"])
    return problems


# ── the reference: capture once, reuse while it qualifies (dc15 F1) ───────

def _reference_evidence_dir(output: pathlib.Path) -> pathlib.Path:
    return output.with_name(output.name + ".evidence")


def _reference_arm(record: dict, evidence: pathlib.Path,
                   base: pathlib.Path) -> dict:
    """One captured arm as the reference keeps it: the warm population, the
    window, admission, teardown and write evidence, and its raw diagnostics
    (and dashboard log) as digest-bound artifacts beside the reference."""
    diagnostics = record.get("diagnostics")
    arm = {key: value for key, value in record.items()
           if key not in ("diagnostics", "polledAt")}
    arm["fullBuild"] = (record.get("metrics") or {}).get("fullBuild")
    # dc15 F1: the baseline is expected to fail the write budget (that is
    # the #901 defect); its write evidence is recorded, never judged, and
    # never invalidates otherwise valid latency evidence.
    arm["writeBudgetJudged"] = False
    artifacts = {}

    def keep(name, raw: bytes):
        path = evidence / record["arm"] / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return {"path": path.relative_to(base).as_posix(),
                "sha256": hashlib.sha256(raw).hexdigest()}
    if diagnostics is not None:
        body = {"window": record.get("window"), "diagnostics": diagnostics}
        if record.get("polledAt") is not None:
            body["polledAt"] = record["polledAt"]
        artifacts["diagnostics"] = keep("diagnostics.json", json.dumps(
            body, sort_keys=True, allow_nan=False).encode())
    # v2: the dashboard log lives under the arm's evidence root, which
    # outlives the detached image (spec §5.2).
    log_dir = record.get("evidenceRoot") or record.get("root")
    log = pathlib.Path(log_dir) / "regime-dashboard.log" if log_dir else None
    if log is not None and log.is_file():
        artifacts["dashboardLog"] = keep("regime-dashboard.log",
                                         log.read_bytes())
    arm["artifacts"] = artifacts
    if record.get("invalid"):
        problems = [str(record["invalid"])]
    else:
        problems = _reference_population_problems(arm["fullBuild"])
        if diagnostics is None:
            problems.append("no raw diagnostics were kept")
    arm["valid"] = not problems
    arm["problems"] = problems
    return arm


def capture_write_budget_reference(args, harness_sha: str) -> "tuple[dict, int]":
    """Capture the qualified `56e66f07a` reference (dc15 F1): one five-minute
    append and one thirty-minute backlog arm, serially, once each, with the
    leg's unchanged setup, admission deadline and retention rewind, on
    separately prepared clones under `--root` (never extra backlog). Refuses
    before any work unless `--output` is a new file inside `--root` and the
    root is on external storage. An invalid append stops the capture: the
    expensive backlog is never run for a reference that is already invalid,
    and nothing is ever repeated automatically. Exit 0 valid, 2 otherwise."""
    root = pathlib.Path(args.root).expanduser().resolve()
    output = (pathlib.Path(args.output).expanduser().resolve()
              if getattr(args, "output", None) else None)
    problems = []
    if output is None:
        problems.append("--output (the reference file, inside --root) is "
                        "required")
    else:
        if root not in output.parents:
            problems.append(f"the reference {output} is not inside --root "
                            f"{root}: the capture writes only under its root")
        if output.exists() or _reference_evidence_dir(output).exists():
            problems.append(f"{output} or its evidence directory exists; a "
                            "reference is never overwritten")
    storage = _storage_identity(root)
    if storage.get("class") != "external":
        problems.append(f"--root {root} is on {storage.get('class')} storage "
                        f"({storage.get('mountPoint')}); stores, temp files "
                        "and evidence go on the external drive")
    # Preparation v2: the reference measures clones of the baseline tree's
    # own sealed P1 image, which must attest before any work.
    p1_receipt = _image_receipt_of(args)
    bundle = getattr(args, "fixture_image", None)
    problems.extend(f"P1 attestation: {problem}" for problem in
                    _p1_attestation_problems(
                        p1_receipt, expected_tree=WRITE_BUDGET_BASELINE_SHA,
                        p0_seal=((p1_receipt or {}).get("p0") or {}).get("seal"),
                        bundle=bundle))
    if problems:
        return {"schemaVersion": 1, "kind": WRITE_BUDGET_REFERENCE_KIND,
                "status": "refused", "problems": problems}, 2
    root.mkdir(parents=True, exist_ok=True)
    sys.dont_write_bytecode = True
    started = dt.datetime.now(dt.timezone.utc).isoformat()
    bundle = pathlib.Path(bundle).expanduser().resolve()
    canonical = pathlib.Path(getattr(args, "canonical_root", None)
                             or p1_receipt["canonicalRoot"])
    checkout = materialize_checkout_ref(
        WRITE_BUDGET_BASELINE_SHA, root / "baseline-checkout",
        env=_v2_env(_V2Step("reference-git", root)))
    reference = {
        "schemaVersion": 1, "kind": WRITE_BUDGET_REFERENCE_KIND,
        "baselineSha": WRITE_BUDGET_BASELINE_SHA,
        "capturedWithSha": harness_sha, "capturedAt": started,
        "command": {"argv": [str(arg) for arg in sys.argv]},
        "factor": WRITE_BUDGET_FULL_BUILD_FACTOR,
        "qualification": _write_budget_qualification(args),
        "attestation": {
            "treeSha": WRITE_BUDGET_BASELINE_SHA, "bundle": str(bundle),
            "p1ReceiptSha256": hashlib.sha256(pathlib.Path(
                args.image_receipt).expanduser().read_bytes()).hexdigest(),
            "p1Receipt": p1_receipt},
        "arms": {},
    }
    evidence = _reference_evidence_dir(output)
    stamp = _utc_stamp()
    job_problems = []
    job = _V2Job(working_root=root, canonical_root=canonical, kind="full",
                 deadline_s=_soak_image().BudgetWatchdog.KINDS["full"][
                     "seconds"], ledger=root / "budget.json")
    try:
        with job:
            for name in WRITE_BUDGET_GATED_ARMS:
                try:
                    record = _run_write_budget_arm(
                        args, name, p1_bundle=bundle, p1_receipt=p1_receipt,
                        data_root=canonical,
                        evidence_root=root / "evidence" /
                        f"reference-{name}-{stamp}",
                        checkout=checkout, job=job, capture=True)
                except (OSError, RuntimeError, ValueError, sqlite3.Error,
                        subprocess.SubprocessError) as exc:
                    record = {"arm": name,
                              "invalid": f"the reference arm failed: {exc}"}
                reference["arms"][name] = _reference_arm(record, evidence,
                                                         output.parent)
                if not reference["arms"][name]["valid"]:
                    break
    except (OSError, RuntimeError, ValueError, sqlite3.Error,
            subprocess.SubprocessError) as exc:
        job_problems.append(_refusal_text(exc))
    reference["job"] = job.records
    job_problems.extend(f"teardown: {p}" for p in
                        (job.records.get("teardown") or {}).get("problems")
                        or [])
    job_problems.extend(_stop_problems(job))
    reference["finishedAt"] = dt.datetime.now(dt.timezone.utc).isoformat()
    reference["problems"] = (
        [f"job: {problem}" for problem in job_problems]
        + [f"{name}: {problem}" for name, arm in reference["arms"].items()
           for problem in arm["problems"]]
        + [f"{name}: not captured (an earlier reference arm was invalid)"
           for name in WRITE_BUDGET_GATED_ARMS if name not in reference["arms"]])
    reference["valid"] = not reference["problems"]
    output.write_text(json.dumps(reference, indent=2, sort_keys=True,
                                 allow_nan=False) + "\n")
    return reference, 0 if reference["valid"] else 2


def _reference_artifact_problems(arm: dict, base: pathlib.Path) -> "list[str]":
    """The diagnostics artifact must be a contained regular file whose digest
    matches, and the collector must recompute the recorded samples from it."""
    artifact = (arm.get("artifacts") or {}).get("diagnostics")
    if not isinstance(artifact, dict):
        return ["no raw diagnostics artifact"]
    relative, digest = artifact.get("path"), artifact.get("sha256")
    parts = pathlib.PurePosixPath(relative).parts if isinstance(relative, str) else ()
    if (not parts or pathlib.PurePosixPath(relative).is_absolute()
            or any(part in (".", "..") for part in parts)):
        return ["the diagnostics artifact path must be relative and contained"]
    path = base.joinpath(*parts)
    if (any(node.is_symlink() for node in (path, *path.parents)
            if base in node.parents) or not path.is_file()
            or not path.resolve().is_relative_to(base)):
        return ["the diagnostics artifact is not a contained regular file"]
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        return ["the diagnostics artifact digest does not match"]
    try:
        data = _strict_json(raw)
    except ValueError as exc:
        return [f"the diagnostics artifact is not valid JSON: {exc}"]
    window = arm.get("window") or {}
    if not all(isinstance(window.get(k), (int, float)) for k in ("start", "end")):
        return ["the reference arm records no measured window"]
    # #937 SD8 (01a1c114 Q2): the window is consistent across the artifact,
    # the arm and its metrics.
    metrics = arm.get("metrics") or {}
    if data.get("window") != window or (metrics.get("start"), metrics.get(
            "end")) != (window["start"], window["end"]):
        return ["the measured window differs between the diagnostics "
                "artifact, the arm and its metrics"]
    polled = data.get("polledAt")
    polled = (polled if isinstance(polled, list) and polled and all(
        _positive_finite(t) for t in polled) else None)
    full = _warm_full_builds(data.get("diagnostics") or [], window["start"],
                             window["end"], polled_at=polled)
    recorded = arm.get("fullBuild") or {}
    if (full["samplesMs"] != recorded.get("samplesMs")
            or full["seqs"] != recorded.get("seqs")):
        return ["the recorded warm samples differ from those recomputed from "
                "the raw diagnostics"]
    # #937 (01a1c114 Q2): completeness is recomputed too, so a recorded
    # `complete` the raw evidence does not support never qualifies an arm.
    if not full["complete"] or full["problems"]:
        return ["the tick evidence recomputed from the raw diagnostics is "
                "incomplete: " + "; ".join(full["problems"])]
    if (full["ticks"] != recorded.get("ticks")
            or full["excluded"] != recorded.get("excluded")):
        return ["the recorded tick and exclusion counts differ from those "
                "recomputed from the raw diagnostics"]
    return []


def load_write_budget_reference(path, qualification) -> dict:
    """Read and qualify a reference for this run (dc15 F1). Valid only with
    the schema, kind and `56e66f07a` identity, a valid capture, every
    qualification field matched, and for append and backlog a complete,
    nonempty, finite and positive population recomputed from its
    digest-bound raw diagnostics. Usable (#937 SD8, per-arm/1) when it is
    valid, or when its sole defect is a demonstrated empty backlog
    population (`_empty_population_gaps`) with the capture's own
    verdict and job records consistent with exactly that; the summary's
    `adjudication` records the policy, the digest and each arm's status."""
    summary = {"path": None if path is None else str(path), "sha256": None,
               "valid": False, "usable": False, "problems": [], "arms": {},
               "qualification": None,
               "adjudication": {"policy": WRITE_BUDGET_REFERENCE_POLICY,
                                "collector": WRITE_BUDGET_COLLECTOR,
                                "referenceSha256": None, "captureValid": None,
                                "qualifiedArms": [], "uncertifiedArms": []}}
    problems = summary["problems"]
    if path is None:
        problems.append("no baseline reference (--baseline-reference); "
                        "capture one with --capture-baseline-reference on "
                        "this host and fixture")
        return summary
    path = pathlib.Path(path).expanduser()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        problems.append(f"cannot read the reference {path}: {exc}")
        return summary
    summary["sha256"] = hashlib.sha256(raw).hexdigest()
    try:
        reference = _strict_json(raw)
    except ValueError as exc:
        problems.append(f"the reference is not valid JSON: {exc}")
        return summary
    for key, expected in (("schemaVersion", 1),
                          ("kind", WRITE_BUDGET_REFERENCE_KIND),
                          ("baselineSha", WRITE_BUDGET_BASELINE_SHA)):
        if reference.get(key) != expected:
            problems.append(f"{key} {reference.get(key)!r} is not {expected!r}")
    summary.update(baselineSha=reference.get("baselineSha"),
                   capturedWithSha=reference.get("capturedWithSha"),
                   capturedAt=reference.get("capturedAt"))
    capture_problems = reference.get("problems")
    capture_problems = (list(capture_problems)
                        if isinstance(capture_problems, list) else None)
    mismatches = _qualification_mismatches(reference.get("qualification"),
                                           qualification)
    summary["qualification"] = {"matched": not mismatches,
                                "mismatches": mismatches}
    problems.extend(f"qualification mismatch (a new capture is required): {m}"
                    for m in mismatches)
    # Spec §5.6: the reference's P1 attests on its own (tree 56e66f07a, the
    # shared P0 seal, a seal that still matches the bundle its arms cloned).
    attestation = reference.get("attestation")
    attestation = attestation if isinstance(attestation, dict) else {}
    attested = _p1_attestation_problems(
        attestation.get("p1Receipt"), expected_tree=WRITE_BUDGET_BASELINE_SHA,
        p0_seal=((qualification or {}).get("fixture") or {}).get("p0Seal"),
        bundle=attestation.get("bundle"))
    summary["attestation"] = {"passed": not attested, "problems": attested}
    problems.extend(f"reference P1 attestation: {p}" for p in attested)
    arms = reference.get("arms") if isinstance(reference.get("arms"), dict) else {}
    base = path.resolve().parent
    empty_arms = []
    for name in WRITE_BUDGET_GATED_ARMS:
        arm = arms.get(name)
        if not isinstance(arm, dict):
            problems.append(f"{name}: no reference arm")
            continue
        full = arm.get("fullBuild")
        population = _reference_population_problems(full)
        artifact = _reference_artifact_problems(arm, base)
        gaps = _empty_population_gaps(name, arm, population, artifact)
        empty = gaps == []
        arm_problems = []
        if empty:
            empty_arms.append(name)
        else:
            if arm.get("valid") is not True:
                arm_problems.append("the reference arm is not valid")
            arm_problems.extend(population)
            arm_problems.extend(artifact)
            if gaps:
                arm_problems.append("not a demonstrated empty population: "
                                    + "; ".join(gaps))
        problems.extend(f"{name}: {problem}" for problem in arm_problems)
        if isinstance(full, dict):
            summary["arms"][name] = {key: full.get(key) for key in
                                     ("n", "p50Ms", "p95Ms", "samplesMs")}
            summary["arms"][name].update(
                qualified=not arm_problems and not empty,
                population=("empty" if empty else
                            "invalid" if arm_problems else "qualified"))
    # The capture's own verdict is superseded only when its sole problems
    # are exactly the demonstrated empty populations (no job, teardown or
    # other arm problem); its bytes and `valid: false` stay as recorded.
    if empty_arms:
        # The exception needs a capture that judged itself invalid for
        # exactly these populations, and job records that show no teardown
        # problem and no watchdog stop.
        if reference.get("valid") is not False:
            problems.append("the capture's valid flag is not false although "
                            "a reference population is empty")
        if capture_problems != [f"{name}: {WRITE_BUDGET_EMPTY_POPULATION}"
                                for name in empty_arms]:
            problems.append("the reference capture was not valid: "
                            + "; ".join(capture_problems or ["unknown"]))
        problems.extend(_capture_job_problems(reference.get("job")))
    elif reference.get("valid") is not True:
        problems.append("the reference capture was not valid: " + "; ".join(
            capture_problems or ["unknown"]))
    summary["usable"] = not problems
    problems.extend(f"{name}: {WRITE_BUDGET_UNCERTIFIED}" for name in empty_arms)
    summary["valid"] = not problems
    summary["adjudication"] = {
        "policy": WRITE_BUDGET_REFERENCE_POLICY,
        "collector": WRITE_BUDGET_COLLECTOR,
        "referenceSha256": summary["sha256"],
        "captureValid": reference.get("valid") is True,
        "qualifiedArms": [name for name, arm in summary["arms"].items()
                          if arm.get("qualified") and summary["usable"]],
        "uncertifiedArms": empty_arms}
    return summary


def _empty_population_gaps(name: str, arm: dict, population: list,
                           artifact: list) -> "list[str] | None":
    """The per-arm policy's one recognized defect (#937, 01a1c114 Q2). None
    when the arm is no candidate for it (not backlog, or a population
    problem other than emptiness); [] when it is a demonstrated empty
    population: a backlog arm whose capture judged it solely an empty
    population over its full measured duration, whose recorded evidence is
    complete with no sample, and whose digest-bound raw diagnostics
    recompute the same complete, empty evidence; otherwise why it is not."""
    if (name not in WRITE_BUDGET_EMPTY_POPULATION_ARMS
            or population != [WRITE_BUDGET_EMPTY_POPULATION]):
        return None
    full = arm.get("fullBuild")
    gaps = []
    if artifact:
        gaps.append("its raw diagnostics do not recompute it")
    if not (isinstance(full, dict) and full.get("complete") is True
            and full.get("problems") == [] and full.get("n") == 0
            and full.get("samplesMs") == [] and full.get("seqs") == []
            and full.get("p50Ms") is None and full.get("p95Ms") is None):
        gaps.append("its recorded evidence is not complete and empty")
    if (arm.get("invalid") or arm.get("valid") is not False
            or arm.get("problems") != [WRITE_BUDGET_EMPTY_POPULATION]):
        gaps.append("the capture did not judge it solely an empty population")
    seconds = _window_seconds(arm)
    if seconds < WRITE_BUDGET_SECONDS[name] - WRITE_BUDGET_SAMPLE_SECONDS:
        gaps.append(f"its window is {seconds:.0f} s, shorter than the arm's "
                    f"{WRITE_BUDGET_SECONDS[name]} s")
    return gaps


def _window_seconds(arm: dict) -> float:
    window = arm.get("window") or {}
    start, end = window.get("start"), window.get("end")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
               and math.isfinite(v) for v in (start, end)):
        return 0.0
    return end - start


def _capture_job_problems(job) -> "list[str]":
    """A capture's job records cross-checked (#937 SD8): a teardown problem
    or a watchdog stop disqualifies the empty-population exception even when
    the capture's own problem list omits it."""
    if not isinstance(job, dict):
        return ["the capture records no job"]
    out = [f"the capture's job teardown recorded: {p}"
           for p in (job.get("teardown") or {}).get("problems") or []]
    stop = (job.get("watchdog") or {}).get("stopReason")
    if stop:
        out.append(f"the capture's budget watchdog stopped it: {stop}")
    return out


def run_write_budget_leg(args, candidate_sha: str) -> dict:
    checkout = pathlib.Path(args.checkout or REPO).expanduser().resolve()
    budget = _candidate_module(checkout, "_lib_write_budget")
    limits = budget.validate_limits(budget.LIMITS)
    arms = [a for a in args.write_budget_arms.split(",") if a]
    unknown = sorted(set(arms) - set(WRITE_BUDGET_ARMS))
    if unknown:
        raise ValueError(f"unknown write-budget arms: {unknown}")
    leg = {"schemaVersion": 1, "kind": "writeBudgetLeg",
           "candidateSha": candidate_sha, "i4": WRITE_BUDGET_I4_NOTE,
           "policyVersion": limits.policy_version,
           "limits": {"bytesPerMinute": limits.bytes_per_minute,
                      "bytesPerPublication": limits.bytes_per_publication},
           "fullBuildFactor": WRITE_BUDGET_FULL_BUILD_FACTOR,
           "requestedArms": arms, "baselineReference": None, "arms": {}}
    if any(name in WRITE_BUDGET_GATED_ARMS for name in arms):
        # Qualify the reference BEFORE any arm spends the fixture's writes:
        # a leg that cannot be judged is INVALID without running (dc15 F1),
        # except on a usable reference (#937 SD8), whose arms still run.
        leg["qualification"] = _write_budget_qualification(args)
        leg["baselineReference"] = load_write_budget_reference(
            getattr(args, "baseline_reference", None), leg["qualification"])
    # Spec §5.6: the candidate's own P1 attests (tree = this run's tree,
    # the shared P0 seal, a seal matching the bundle the arms clone).
    p1_receipt = _image_receipt_of(args)
    bundle = getattr(args, "fixture_image", None)
    shared = (leg.get("qualification") or {}).get("fixture") or {}
    p0_seal = shared.get("p0Seal") if "qualification" in leg else \
        ((p1_receipt or {}).get("p0") or {}).get("seal")
    leg["imageAttestation"] = {
        "treeSha": candidate_sha, "bundle": None if bundle is None
        else str(bundle), "problems": _p1_attestation_problems(
            p1_receipt, expected_tree=candidate_sha, p0_seal=p0_seal,
            bundle=bundle)}
    reference = leg["baselineReference"]
    # #937 (01a1c114 Q1): a usable reference (its only defect a demonstrated
    # empty backlog population) runs every requested arm; the leg still
    # cannot carry a verdict.
    if ((reference is None or reference["valid"]
         or reference.get("usable") is True)
            and not leg["imageAttestation"]["problems"] and arms):
        root = pathlib.Path(args.root).expanduser().resolve()
        canonical = pathlib.Path(getattr(args, "canonical_root", None)
                                 or p1_receipt["canonicalRoot"])
        stamp = _utc_stamp()
        job = _V2Job(working_root=root, canonical_root=canonical,
                     kind="full", deadline_s=_soak_image().BudgetWatchdog.KINDS[
                         "full"]["seconds"], ledger=root / "budget.json")
        leg["jobProblems"] = []
        try:
            with job:
                for name in arms:
                    leg["arms"][name] = _run_write_budget_arm(
                        args, name, p1_bundle=pathlib.Path(bundle).expanduser(),
                        p1_receipt=p1_receipt, data_root=canonical,
                        evidence_root=root / "evidence" /
                        f"candidate-{name}-{stamp}",
                        checkout=checkout, job=job)
        except (OSError, RuntimeError, ValueError, sqlite3.Error,
                subprocess.SubprocessError) as exc:
            leg["jobProblems"].append(_refusal_text(exc))
        leg["job"] = job.records
        leg["jobProblems"].extend(
            f"teardown: {p}" for p in
            (job.records.get("teardown") or {}).get("problems") or [])
        leg["jobProblems"].extend(_stop_problems(job))
    leg["fullBuildGate"] = full_build_gate(leg)
    leg["invalidReasons"] = write_budget_invalid_reasons(leg)
    leg["invalid"] = sorted({reason.split(":", 1)[0]
                             for reason in leg["invalidReasons"]})
    leg["problems"] = evaluate_write_budget_leg(leg)
    return leg


# ── #937: write-budget preparation v2 (spec §5.2-§5.7) ─────────────────────
# P0, once: the operator fixture arrives as a pax tar stream on stdin, is
# extracted into an APFS sparse-bundle image attached at its canonical root C
# (the fixture marker's root), normalized there by its producer with a pinned
# retention clock, compared with the retained stores and sealed. P1, once per
# tree: a clonefile(2) of P0 upgraded by that tree into its settled state and
# sealed on the device it presents. P2, per arm: a clonefile(2) of the tree's
# P1 attached with exactly the sealed identity and admitted by catchup's image
# mode. `bench/soak_image.py` owns the image lifecycle, seals, inventories,
# the budget watchdog, the host lock and P0's comparator; this section owns
# the flows. Data lives under C (inside the image); evidence lives under
# W/evidence/<step>/ on the backing volume and outlives every attach.

P0_PRODUCER_SHA = "4892abbec595a26cc47402671304fc1ac6339264"
P0_STATS_USER_VERSION = 1015
P0_SOURCE_FILES = 31_112
#: F17: the fixture's recorded `reclaim_pending.attempted_at`, the clock of
#: the one forced prune that produced its retained population.
P0_PRUNE_NOW_UTC = dt.datetime(2026, 9, 22, 16, 6, 30, 341988,
                               tzinfo=dt.timezone.utc)
P0_RETENTION_DAYS = 30
P0_LAST_PRUNE_AT = "2026-09-20T16:06:36.153568+00:00"
#: #857's recorded metadata fingerprint (2d3620b6...51b3): provenance only.
P0_857_FINGERPRINT_EDGES = ("2d3620b6", "51b3")
P1_DEADLINE_SECONDS = 7200
P1_STATS_REBUILD_SECONDS = 3600
P0_RECEIPT_KIND = "writeBudgetFixtureImage"
#: #937 I4: P0's sealed checkpoints, after the verified extraction and after
#: the producer's rebuild, so a later failure never re-streams or re-rebuilds.
P0_CHECKPOINT_KIND = "writeBudgetFixtureCheckpoint"
P0_CHECKPOINT_STAGES = ("extracted", "rebuilt")
P1_RECEIPT_KIND = "writeBudgetTreeImage"
#: The image every v2 step attaches (spec §5.2), as the qualification binds it.
V2_IMAGE_DESCRIPTOR = {"type": "SPARSEBUNDLE", "fs": "APFS",
                       "caseSensitive": False, "sizeGiB": 300,
                       "attach": "hdiutil attach -nobrowse -noautoopen "
                                 "-owners on -mountpoint C"}
_SIDECAR = ".segment-summaries"
_SOAK_IMAGE = None
#: The running `_V2Job`'s owner token, which `_v2_env` gives every child
#: (#937 SD7); None outside a job.
_V2_OWNER_TOKEN = None


def _soak_image():
    """bench/soak_image.py, loaded once by path."""
    global _SOAK_IMAGE
    if _SOAK_IMAGE is None:
        path = pathlib.Path(__file__).resolve().parent / "soak_image.py"
        loader = importlib.machinery.SourceFileLoader("soak_image", str(path))
        spec = importlib.util.spec_from_loader("soak_image", loader)
        module = importlib.util.module_from_spec(spec)
        # dataclasses resolve their module through sys.modules
        sys.modules["soak_image"] = module
        loader.exec_module(module)
        _SOAK_IMAGE = module
    return _SOAK_IMAGE


_CATCHUP_MODULE = None


def _catchup_module():
    """catchup.py's pure state readers (retained_state), loaded once."""
    global _CATCHUP_MODULE
    if _CATCHUP_MODULE is None:
        _CATCHUP_MODULE = _soak_image()._catchup()
    return _CATCHUP_MODULE


class _V2Step(tuple):
    """One v2 step's identity for its children: its name (W/tmp/<name>/), the
    working root W, and the data root C when the child is a product process.
    (A plain tuple: this script is loaded by path without a sys.modules entry,
    which a dataclass's annotation resolution needs.)"""
    __slots__ = ()

    def __new__(cls, name, working_root, data_root=None):
        return super().__new__(cls, (name, working_root, data_root))

    name = property(lambda self: self[0])
    working_root = property(lambda self: self[1])
    data_root = property(lambda self: self[2])


def _v2_env(step) -> dict:
    """The single constructor of a v2 child's environment (spec §5.2, Global
    Constraint 7): TMPDIR=W/tmp/<step>/ and PYTHONDONTWRITEBYTECODE=1 for every
    child (preparation, oracle, hdiutil, git, tar), plus `_fixture_env(C)`'s
    HOME, CLAUDE_CONFIG_DIR, CODEX_HOME and CCTALLY_DATA_DIR for a product
    child, through `_child_env` (shared with v1's `_write_budget_env`). Inside
    a `_V2Job` every child also inherits the job's owner token (#937 SD7),
    which the product's detached workers inherit in turn. The working root
    must be on external storage."""
    si = _soak_image()
    working = pathlib.Path(step.working_root)
    storage = _storage_identity(working)
    if storage.get("class") != "external":
        raise si.ImageRefusal(
            f"the working root {working} is on {storage.get('class')} storage "
            f"({storage.get('mountPoint')}), not external",
            "put the working root on an external volume: the image, temp "
            "files, bytecode and evidence never go to internal storage")
    env = _child_env(step.data_root, working / "tmp" / step.name)
    if _V2_OWNER_TOKEN is not None:
        env[si.OWNER_TOKEN_ENV] = _V2_OWNER_TOKEN
    return env


def _utc_stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _write_new_json(path: pathlib.Path, payload: dict) -> None:
    """A receipt, written once: an existing path is never overwritten."""
    data = (json.dumps(payload, indent=2, sort_keys=True, default=str,
                       allow_nan=False) + "\n").encode()
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


# -- tree children: a separate interpreter bound to one tree's bin/ --------

#: Production runs every tree child isolated (`python3 -I`); the prelude also
#: sets `sys.path` to the tree's bin/ plus the standard library, so no other
#: tree's or site's module can answer an import.
_TREE_CHILD_FLAGS = ("-I",)
_TREE_CHILD_PRELUDE = r'''
import importlib, importlib.machinery, importlib.util, json, os, sys, sysconfig
_bin = os.path.realpath(sys.argv[1])
_std = [os.path.realpath(sysconfig.get_path(k)) for k in ("stdlib", "platstdlib")]
def _stdlib(entry):
    real = os.path.realpath(entry)
    return entry.endswith(".zip") or any(
        real == s or real.startswith(s + os.sep) for s in _std)
sys.path[:] = [_bin] + [p for p in sys.path
                        if p and "site-packages" not in p and _stdlib(p)]
def _tree():
    loader = importlib.machinery.SourceFileLoader(
        "cctally", os.path.join(_bin, "cctally"))
    spec = importlib.util.spec_from_loader("cctally", loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules["cctally"] = module
    loader.exec_module(module)
    # A tree child is its own process owner (#787 / #861); a producer tree
    # older than the store-authority services has no such entry to call.
    own = getattr(sys.modules.get("_cctally_core"), "establish_script_owner",
                  None)
    if own is not None:
        own()
    return module
def _emit(payload):
    payload["sysPath"] = list(sys.path)
    payload["modules"] = {
        name: module.__file__ for name, module in sorted(sys.modules.items())
        if getattr(module, "__file__", None)
        and os.path.realpath(module.__file__).startswith(_bin + os.sep)}
    print("\n" + json.dumps(payload, sort_keys=True, default=str), flush=True)
'''


def _tree_child(checkout, body: str, argv, env: dict, *, run=None,
                timeout=None) -> dict:
    """Run `body` in a separate interpreter bound to `checkout`'s bin/ only
    and return the JSON object it prints last."""
    runner = subprocess.run if run is None else run
    bindir = pathlib.Path(checkout).resolve() / "bin"
    cmd = [sys.executable, *_TREE_CHILD_FLAGS, "-c", _TREE_CHILD_PRELUDE + body,
           str(bindir), *(str(arg) for arg in argv)]
    done = runner(cmd, env=env, capture_output=True, text=True,
                  timeout=timeout)
    lines = [line for line in (done.stdout or "").splitlines() if line.strip()]
    if done.returncode != 0 or not lines:
        raise RuntimeError(f"tree child of {bindir} exited {done.returncode}: "
                           f"{(done.stderr or '').strip()[-1500:]}")
    return json.loads(lines[-1])


_PINNED_PRUNE_BODY = r'''
import dataclasses, datetime
now = datetime.datetime.fromisoformat(sys.argv[2])
days = int(sys.argv[3])
c = _tree()
cache = c._load_sibling("_cctally_cache")
retention = importlib.import_module("_lib_conversation_retention")
conn = cache.open_conversations_db(attach_cache=False)
try:
    if conn.in_transaction:
        raise SystemExit("the dedicated connection has an open transaction")
    result = retention._maybe_prune_conversation_retention(
        conn, now_utc=now, retention_days=days, force=True)
finally:
    conn.close()
if result is not None:
    result = (dataclasses.asdict(result) if dataclasses.is_dataclass(result)
              else dict(vars(result)))
_emit({"result": result, "nowUtc": now.isoformat(), "retentionDays": days})
'''


def _pinned_prune_contract_problems(now_utc, retention_days) -> "list[str]":
    """P0 step 5's clock contract (F17): an aware datetime equal to the
    fixture's recorded prune instant, and the fixture's 30 days."""
    problems = []
    if (not isinstance(now_utc, dt.datetime) or now_utc.tzinfo is None
            or now_utc.utcoffset() is None):
        problems.append(f"the clock {now_utc!r} is not an aware datetime")
    elif now_utc != P0_PRUNE_NOW_UTC:
        problems.append(
            f"the clock {now_utc.isoformat()} is not the fixture's recorded "
            f"prune instant {P0_PRUNE_NOW_UTC.isoformat()}; another clock "
            "prunes another population")
    if retention_days != P0_RETENTION_DAYS:
        problems.append(f"retention_days {retention_days!r} is not the "
                        f"fixture's {P0_RETENTION_DAYS}")
    return problems


def _pinned_retention_prune(producer_checkout: pathlib.Path, env: dict, *,
                            now_utc: dt.datetime, retention_days: int,
                            run=None) -> dict:
    """Spec §5.3 step 5: in a separate process bound to the producer's bin/
    only, the producer's own `_maybe_prune_conversation_retention` on a
    dedicated `open_conversations_db(attach_cache=False)` connection, forced,
    on the pinned clock. A skipped prune (None: another holder had the
    maintenance or a provider lock) refuses, as does any other clock."""
    problems = _pinned_prune_contract_problems(now_utc, retention_days)
    if problems:
        raise ValueError("the pinned prune refuses: " + "; ".join(problems))
    out = _tree_child(producer_checkout, _PINNED_PRUNE_BODY,
                      [now_utc.isoformat(), retention_days], env, run=run)
    if out.get("result") is None:
        raise RuntimeError("the pinned prune was skipped: another holder had "
                           "the maintenance or a provider lock")
    out["checkout"] = str(producer_checkout)
    return out


_SEGMENT_SUMMARY_BODY = r'''
lss = importlib.import_module("_lib_segment_summary")
path = os.path.join(sys.argv[2], lss.SIDECAR_NAME)
present = os.path.lexists(path)
summaries = lss.read_sidecar(path) if present else None
lj = importlib.import_module("_lib_journal")
segments = sorted(
    name for name in os.listdir(sys.argv[2])
    if name.endswith(".jsonl")
    and (name.startswith(lj.BOOTSTRAP_PREFIX)
         or name.startswith(lj.SEGMENT_PREFIX))
    and os.path.isfile(os.path.join(sys.argv[2], name)))
_emit({"sidecar": path, "present": present, "readable": summaries is not None,
       "segments": segments,
       "summaries": {name: {"st_dev": s.st_dev, "st_ino": s.st_ino}
                     for name, s in (summaries or {}).items()}})
'''


def _segment_summary_identity_problems(tree_checkout: pathlib.Path,
                                       journal_dir: pathlib.Path, *,
                                       env: "dict | None" = None,
                                       run=None) -> "list[str]":
    """Spec §5.4 step 4: the sidecar decoded through the tree's own
    `_lib_segment_summary`; every persisted summary's (st_dev, st_ino) must
    equal its segment's current `os.stat`, and every journal segment (named
    by the tree's own `_lib_journal` prefixes) must have a summary (#937 F5:
    a segment without one passed). An unreadable sidecar is a problem too."""
    journal_dir = pathlib.Path(journal_dir)
    if env is None:
        env = {**os.environ, "CCTALLY_DATA_DIR": str(journal_dir.parent),
               "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
               "PYTHONDONTWRITEBYTECODE": "1"}
    decoded = _tree_child(tree_checkout, _SEGMENT_SUMMARY_BODY, [journal_dir],
                          env, run=run)
    problems = []
    if decoded.get("present") and not decoded.get("readable"):
        problems.append(f"the sidecar {decoded.get('sidecar')} is unreadable "
                        "by the tree's reader")
    summarized = decoded.get("summaries") or {}
    if "segments" not in decoded:
        problems.append("the tree child listed no journal segments")
    for name in decoded.get("segments") or ():
        if name not in summarized:
            problems.append(f"{name}: the journal segment has no summary")
    for name, identity in sorted(summarized.items()):
        try:
            st = os.stat(journal_dir / name)
        except FileNotFoundError:
            problems.append(f"{name}: a summary names a missing segment")
            continue
        current = [st.st_dev, st.st_ino]
        recorded = [identity.get("st_dev"), identity.get("st_ino")]
        if recorded != current:
            problems.append(f"{name}: summary identity (st_dev, st_ino) "
                            f"{recorded} differs from the segment's {current}")
    return problems


def _settle_segment_summaries(tree_checkout: pathlib.Path,
                              journal_dir: pathlib.Path, rebuild, *,
                              env: "dict | None" = None, run=None) -> dict:
    """After the stats rebuild: check the summaries' identities; when any is
    stale, remove the sidecar once (a pure re-derivable cache, inside the
    isolated image), call `rebuild()` and check again. Still stale refuses
    and names the segment (spec §5.4 step 4, D2)."""
    journal_dir = pathlib.Path(journal_dir)
    first = _segment_summary_identity_problems(tree_checkout, journal_dir,
                                               env=env, run=run)
    record = {"checked": True, "initialProblems": first, "removed": False,
              "recovered": False, "problems": []}
    if not first:
        return record
    sidecar = journal_dir / _SIDECAR
    if os.path.lexists(sidecar):
        os.unlink(sidecar)
        record["removed"] = True
    rebuild()
    second = _segment_summary_identity_problems(tree_checkout, journal_dir,
                                                env=env, run=run)
    record["problems"] = second
    if second:
        raise RuntimeError("segment summaries are still stale after one "
                           "remove-and-rebuild: " + "; ".join(second[:5]))
    record["recovered"] = True
    return record


_P1_CURSOR_FAMILIES = ("session_files", "conversation_source_files",
                       "codex_session_files", "codex_conversation_source_files")


#: The cursor families each pending-maintenance key re-reads (a reingest,
#: rebuild, rewalk or replay of that family's sources), by EXACT name (#937
#: F12). A key whose work is derived-only (aggregates, titles, search,
#: projections, the replay's blocked/deferred states) re-reads no cursor
#: family. A key missing here is unknown: P1 refuses and names it.
P1_PENDING_KEY_FAMILIES = {
    "cache_creation_split_rewalk_pending": ("session_files",),
    "conversation_rebuild_claude_pending": ("conversation_source_files",),
    "conversation_backfill_pending": ("conversation_source_files",),
    "conversation_reingest_pending": ("conversation_source_files",),
    "conversation_source_tool_use_reingest_pending": (
        "conversation_source_files",),
    "conversation_reingest_enrichment_pending": ("conversation_source_files",),
    "conversation_media_reingest_pending": ("conversation_source_files",),
    "conversation_queued_prompt_reingest_pending": (
        "conversation_source_files",),
    "conversation_reingest_nested_agent_pending": (
        "conversation_source_files",),
    "conversation_reingest_file_touches_pending": (
        "conversation_source_files",),
    "conversation_background_mcp_reingest_pending": (
        "conversation_source_files",),
    "codex_replay_from_zero_pending": ("codex_session_files",),
    "codex_conversation_replay_from_zero_pending": (
        "codex_conversation_source_files",),
    "conversation_rebuild_codex_pending": ("codex_conversation_source_files",),
    "conversation_sessions_backfill_pending": (),
    "ai_titles_backfill_pending": (),
    "conversation_search_split_pending": (),
    "conversation_promote_command_args_pending": (),
    "conversation_title_fts_backfill_pending": (),
    "codex_find_projection_backfill_pending": (),
    # #1072: the rollup's full re-derive and its deleted-session set rebuild
    # `conversation_sessions` from stored messages and accounting rows only.
    "conversation_sessions_rederive_cursor": (),
    "conversation_sessions_rederive_pending": (),
    "codex_replay_from_zero_blocked": (),
    "codex_replay_from_zero_deferred": (),
}


def _pending_keys_by_family(keys, registry) -> dict:
    """{cursor family: [pending keys re-reading it]} for the pending keys
    step 3's migrations set (spec §5.4 step 7), classified by exact name
    against the tested tree's own maintenance registry (`registry`: its
    `_PENDING_META_KEYS`, `_CONVERSATION_PENDING_META_KEYS` and
    `_TARGETED_DECLINE_FLAGS`) and `P1_PENDING_KEY_FAMILIES`. A key the tree
    does not register, or this table does not classify, refuses with its
    name (#937 F12): a guess could attribute a replay to the wrong family."""
    known = set(registry or ())
    unknown = sorted(key for key in keys
                     if key not in known or key not in P1_PENDING_KEY_FAMILIES)
    if unknown:
        raise RuntimeError(
            "pending key(s) the tested tree's maintenance registry or the "
            f"harness's family table does not name: {unknown}"
            + ("" if known else " (the tree exposed no registry)"))
    out = {}
    for key in sorted(keys):
        for family in P1_PENDING_KEY_FAMILIES[key]:
            out.setdefault(family, []).append(key)
    return out


def _p1_replay_attribution(before_state, after_state, pending_keys) -> dict:
    """Spec §5.4 step 7: every cursor row replay between the pre-migration
    state and the settled state (a new or vanished cursor, an offset below
    the earlier one, a changed inode or incarnation, a changed root key, an
    advanced Codex file incarnation), by family, attributed to the pending
    keys step 3 set for that family. An unattributed replay raises."""
    before_rows = (before_state or {}).get("rows") or {}
    after_rows = (after_state or {}).get("rows") or {}
    replayed = {}

    def note(table, kind, path):
        entry = replayed.setdefault(table, {"count": 0, "kinds": {},
                                            "first": []})
        entry["count"] += 1
        entry["kinds"][kind] = entry["kinds"].get(kind, 0) + 1
        if len(entry["first"]) < 20:
            entry["first"].append(f"{kind}: {path}")

    for key in sorted(set(before_rows) | set(after_rows)):
        a, b = before_rows.get(key), after_rows.get(key)
        row = a or b
        kind = None
        if a is None:
            kind = "new cursor"
        elif b is None:
            kind = "vanished cursor"
        elif int(b.get("last_byte_offset") or 0) < int(a.get("last_byte_offset")
                                                        or 0):
            kind = "reset"
        elif any(column in a and a.get(column) != b.get(column)
                 for column in ("inode", "source_incarnation_id")):
            kind = "new incarnation"
        elif "source_root_key" in a and a.get("source_root_key") != \
                b.get("source_root_key"):
            kind = "root-key change"
        if kind:
            note(row["table"], kind, row["path"])
    inc_a = (before_state or {}).get("incarnations") or {}
    inc_b = (after_state or {}).get("incarnations") or {}
    for identity in sorted(set(inc_a) | set(inc_b)):
        if identity not in inc_a or identity not in inc_b \
                or int(inc_b[identity]) != int(inc_a[identity]):
            note("codex_session_files", "codex file incarnation", identity)
    keys = pending_keys or {}
    unattributed = sorted(table for table in replayed if not keys.get(table))
    result = {"replayed": replayed,
              "attribution": {table: list(keys.get(table) or [])
                              for table in replayed},
              "unattributed": unattributed}
    if unattributed:
        raise RuntimeError(
            f"unattributed replay in {', '.join(unattributed)}: no migration "
            "of the migrating open set a pending key naming that family's "
            "reingest or rebuild ("
            + "; ".join(f"{t}: {replayed[t]['kinds']}" for t in unattributed)
            + ")")
    return result


# -- store helpers ---------------------------------------------------------

def _ro_db(path: pathlib.Path) -> sqlite3.Connection:
    return sqlite3.connect(
        f"file:{urllib.parse.quote(str(path))}?mode=ro", uri=True)


def _user_version(path: pathlib.Path) -> int:
    with contextlib.closing(_ro_db(path)) as conn:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _meta_value(db: pathlib.Path, key: str) -> "str | None":
    with contextlib.closing(_ro_db(db)) as conn:
        try:
            row = conn.execute("SELECT value FROM cache_meta WHERE key = ?",
                               (key,)).fetchone()
        except sqlite3.OperationalError:
            return None
    return None if row is None else row[0]


def _set_meta(db: pathlib.Path, key: str, value: "str | None") -> None:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        if value is None:
            conn.execute("DELETE FROM cache_meta WHERE key = ?", (key,))
        else:
            conn.execute("INSERT INTO cache_meta(key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, value))
        conn.commit()


def _store_meta(data_dir: pathlib.Path) -> dict:
    """{store: {"migrations": [...], "cacheMeta": {key: value}}}, read-only."""
    out = {}
    for store in ("cache.db", "conversations.db"):
        path = data_dir / store
        if not path.exists():
            continue
        entry = {"migrations": [], "cacheMeta": {}}
        with contextlib.closing(_ro_db(path)) as conn:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            if "schema_migrations" in tables:
                columns = [r[1] for r in conn.execute(
                    "PRAGMA table_info(schema_migrations)")]
                column = "name" if "name" in columns else columns[0]
                entry["migrations"] = sorted(
                    str(r[0]) for r in conn.execute(
                        f"SELECT {column} FROM schema_migrations"))
            if "cache_meta" in tables:
                entry["cacheMeta"] = {str(k): v for k, v in conn.execute(
                    "SELECT key, value FROM cache_meta")}
        out[store] = entry
    return out


def _pending_set_by(before: dict, after: dict) -> dict:
    """The pending keys (and the migrations) the migrating open applied."""
    keys, migrations = {}, {}
    for store, entry in after.items():
        prior = before.get(store) or {"migrations": [], "cacheMeta": {}}
        migrations[store] = sorted(set(entry["migrations"])
                                   - set(prior["migrations"]))
        for key, value in entry["cacheMeta"].items():
            if "pending" in key and prior["cacheMeta"].get(key) != value:
                keys[key] = value
    return {"pendingKeys": keys, "appliedMigrations": migrations}


def _checkpoint_stores(data_dir: pathlib.Path) -> dict:
    """`PRAGMA wal_checkpoint(TRUNCATE)` on each store (quiesce before seal)."""
    out = {}
    for store in ("cache.db", "conversations.db", "stats.db"):
        path = data_dir / store
        if not path.exists():
            continue
        with contextlib.closing(sqlite3.connect(path)) as conn:
            out[store] = list(conn.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
    return out


def _defer_retention(data_dir: pathlib.Path) -> dict:
    """The deferred-retention configuration (as
    `_initialize_deferred_retention_clone` applies it): retention_days 0 and
    the retention stamp now; returns what `_restore_retention` puts back."""
    config_path = data_dir / "config.json"
    original = config_path.read_bytes()
    config = _strict_json(original)
    if not isinstance(config, dict):
        raise ValueError("the fixture's config.json is not an object")
    conversation = config.setdefault("conversation", {})
    if not isinstance(conversation, dict):
        raise ValueError("the fixture's conversation config is not an object")
    days = conversation.get("retention_days")
    conversations = data_dir / "conversations.db"
    stamp = _meta_value(conversations, "conversation_retention_last_prune_at")
    conversation["retention_days"] = 0
    _set_meta(conversations, "conversation_retention_last_prune_at",
              dt.datetime.now(dt.timezone.utc).isoformat())
    config_path.write_text(json.dumps(config, sort_keys=True) + "\n")
    return {"config": original, "stamp": stamp, "retentionDays": days,
            "configSha256": hashlib.sha256(original).hexdigest()}


def _restore_retention(data_dir: pathlib.Path, saved: dict) -> None:
    (data_dir / "config.json").write_bytes(saved["config"])
    _set_meta(data_dir / "conversations.db",
              "conversation_retention_last_prune_at", saved["stamp"])


def _clonefile(src: pathlib.Path, dst: pathlib.Path) -> None:
    """One clonefile(2) of a file (P0's retained originals); no fallback."""
    clone = _soak_image()._libc().clonefile
    clone.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
    clone.restype = ctypes.c_int
    if clone(os.fsencode(str(src)), os.fsencode(str(dst)), 0) != 0:
        err = ctypes.get_errno() or 5
        raise OSError(err, f"clonefile({src}, {dst}) failed: {os.strerror(err)}")


def _image_fixture_fingerprint(root: pathlib.Path) -> str:
    """`_fixture_source_fingerprint` of the attached volume, its housekeeping
    excluded, so it equals the source host's pre-pass over the plain tree."""
    housekeeping = _soak_image().HOUSEKEEPING
    root = pathlib.Path(root)
    digest = hashlib.sha256()
    for walk_root, directories, files in os.walk(root, followlinks=False):
        if pathlib.Path(walk_root) == root:
            directories[:] = [d for d in directories if d not in housekeeping]
            files = [f for f in files if f not in housekeeping]
        directories.sort()
        for name in sorted(files):
            path = pathlib.Path(walk_root) / name
            st = path.stat()
            relative = path.relative_to(root).as_posix()
            digest.update(f"{relative}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def _journal_carriers(data_dir: pathlib.Path) -> dict:
    """F18's device-sensitive persistent carriers, present or absent, with
    their (st_ino, size, mtime_ns), plus the reclaim plan's record."""
    out = {}
    for name in _soak_image().JOURNAL_CARRIERS:
        try:
            st = os.lstat(data_dir / "journal" / name)
            out[name] = {"present": True,
                         "identity": [st.st_ino, st.st_size, st.st_mtime_ns]}
        except FileNotFoundError:
            out[name] = {"present": False}
    conversations = data_dir / "conversations.db"
    out["reclaimRecord"] = {"present": conversations.exists() and _meta_value(
        conversations, "conversation_retention_reclaim_pending") is not None}
    out["backupFiles"] = sorted(p.name for p in data_dir.glob("*.bak*"))
    return out


# -- one v2 job: host lock, budget watchdog, image lifecycle ----------------

def _v2_host_lock() -> int:
    return _soak_image().acquire_host_lock()


def _v2_meter(working_root: pathlib.Path):
    """The budget meter of the volume holding the working root. `diskutil
    info` resolves a volume only by its mount point (a subdirectory exits 1),
    so the meter is built from that mount point."""
    si = _soak_image()
    env = _v2_env(_V2Step("meter", working_root))
    mount = pathlib.Path(working_root).expanduser().resolve()
    while not os.path.ismount(mount) and mount != mount.parent:
        mount = mount.parent
    return si.disk_write_meter(
        mount, run=lambda argv, **kw: subprocess.run(argv, env=env, **kw))


class _V2Refusal(RuntimeError):
    """A v2 step refuses; the job unwinds through its teardown."""


class _V2Job:
    """One v2 job (spec §5.2, §5.7): the runner host lock, held until the
    teardown completes; the budget watchdog, started before the first
    attach; the image lifecycle owner; the processes the steps start. A
    watchdog stop sends SIGTERM to the active children's groups, SIGKILL after
    the kind's grace, and the step then unwinds to the teardown."""

    def __init__(self, *, working_root: pathlib.Path,
                 canonical_root: pathlib.Path, kind: str, deadline_s: float,
                 ledger: pathlib.Path):
        self.si = _soak_image()
        self.working_root = pathlib.Path(working_root)
        self.canonical_root = pathlib.Path(canonical_root)
        self.kind = kind
        self.deadline_s = float(deadline_s)
        self.ledger = pathlib.Path(ledger)
        self.started = None
        self.lock_fd = None
        self.watchdog = None
        self.lifecycle = None
        self.stop_reason = None
        self.records = {}
        self._active = set()
        self._mutex = threading.Lock()
        #: Inherited by every child (`_v2_env`) and so by the product's
        #: detached workers: what proves a volume holder is this job's own.
        self.owner_token = secrets.token_hex(16)

    def __enter__(self):
        global _V2_OWNER_TOKEN
        si = self.si
        self.started = time.monotonic()
        self.lock_fd = _v2_host_lock()
        _V2_OWNER_TOKEN = self.owner_token
        self.records["ownerToken"] = {"env": si.OWNER_TOKEN_ENV,
                                      "token": self.owner_token}
        try:
            self.ledger.parent.mkdir(parents=True, exist_ok=True)
            self.watchdog = si.BudgetWatchdog(
                kind=self.kind, ledger=self.ledger,
                meter=_v2_meter(self.working_root),
                free_bytes=si.free_bytes_of(self.working_root),
                deadline_s=self.deadline_s, on_stop=self._on_stop)
            self.watchdog.start()
            self.lifecycle = si.ImageLifecycle(
                working_root=self.working_root,
                canonical_root=self.canonical_root,
                env=_v2_env(_V2Step("image", self.working_root)),
                grace_s=FAMILY_TERM_GRACE_SECONDS,
                kill_wait_s=FAMILY_KILL_WAIT_SECONDS,
                owner_token=self.owner_token)
            self.lifecycle.install_signal_handlers()
        except BaseException:
            self._finish()
            raise
        return self

    def __exit__(self, *exc):
        self._finish()
        return False

    def _finish(self) -> None:
        global _V2_OWNER_TOKEN
        try:
            if self.lifecycle is not None:
                self.records["teardown"] = self.lifecycle.close().as_dict()
        finally:
            try:
                if self.watchdog is not None and self.watchdog._started:
                    self.records["watchdog"] = self.watchdog.stop()
            finally:
                if self.lock_fd is not None:
                    os.close(self.lock_fd)
                    self.lock_fd = None
                if _V2_OWNER_TOKEN == self.owner_token:
                    _V2_OWNER_TOKEN = None
        self.records["elapsedS"] = round(time.monotonic() - self.started, 3)

    def remaining(self) -> float:
        return max(0.0, self.deadline_s - (time.monotonic() - self.started))

    def check(self) -> None:
        if self.stop_reason:
            raise _V2Refusal(f"the budget watchdog stopped the job: "
                             f"{self.stop_reason}")
        if self.lifecycle is not None and self.lifecycle.interrupted:
            raise _V2Refusal("the job was interrupted by a signal")

    def _spawned(self, pid: int) -> None:
        with self._mutex:
            self._active.add(pid)
        self.lifecycle.register_process(pid)

    def _exited(self, pid: int) -> None:
        with self._mutex:
            self._active.discard(pid)

    def register(self, pid: int) -> None:
        """A process a step started outside `run` (the dashboard, tar)."""
        self._spawned(pid)

    def _on_stop(self, reason: str) -> None:
        self.stop_reason = reason
        grace = self.watchdog.params()["g"] if self.watchdog else 10

        def signal_all(sig):
            with self._mutex:
                pids = sorted(self._active)
            for pid in pids:
                # #937 F4: only a process whose start identity is still the
                # recorded one; an exited or reused pid is pruned, never
                # signalled.
                recorded = self.lifecycle.recorded_identity(pid)
                if recorded is None or \
                        self.lifecycle.start_identity(pid) != recorded:
                    with self._mutex:
                        self._active.discard(pid)
                    continue
                with contextlib.suppress(OSError):
                    os.killpg(pid, sig)
        signal_all(signal.SIGTERM)
        timer = threading.Timer(grace, signal_all, args=(signal.SIGKILL,))
        timer.daemon = True
        timer.start()

    def run(self, log_dir: pathlib.Path) -> "_MeasuredRun":
        """A `_MeasuredRun` whose children this job records."""
        return _MeasuredRun(log_dir=log_dir, on_spawn=self._spawned,
                            on_exit=self._exited)


def _refusal_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _stop_problems(job) -> "list[str]":
    """#937 F1: a watchdog stop invalidates the job's receipt whenever it
    fired, including during in-process work no `job.check()` followed (an
    equivalence pass, the replay attribution, a checkpoint), so `passed`
    never rests on `job.check()` having raised."""
    reason = getattr(job, "stop_reason", None) or (
        (getattr(job, "records", None) or {}).get("watchdog") or {}).get(
            "stopReason")
    return [f"the budget watchdog stopped the job: {reason}"] if reason else []


def _require_quiet_volume(job, receipt: dict, what: str) -> None:
    """Before a seal or a checkpoint (spec §5.2 teardown steps 2-3): reap
    this job's owned detached workers (#937 SD7), then refuse on any holder
    that is neither recorded nor owned, or on an owned worker that could not
    be reaped. Unknown holders are never signalled."""
    owned, problems = job.lifecycle.reap_owned_workers()
    receipt.setdefault("ownedWorkers", []).extend(owned)
    if problems:
        raise _V2Refusal(f"owned detached workers before {what}: "
                         + "; ".join(problems))
    unknown = [h for h in job.lifecycle.holders() if not h.get("recorded")]
    if unknown:
        raise _V2Refusal(f"holders other than this job before {what}: "
                         f"{[(h['pid'], h.get('command')) for h in unknown]}")


_V2_ERRORS = (RuntimeError, OSError, ValueError, sqlite3.Error,
              subprocess.SubprocessError)


def _product(checkout: pathlib.Path, *argv) -> list:
    return [sys.executable, str(pathlib.Path(checkout) / "bin" / "cctally"),
            *argv]


def _checked(done, what: str):
    if done.returncode != 0:
        raise _V2Refusal(f"{what} exited {done.returncode}: "
                         f"{(done.stderr or done.stdout or '')[-1500:]}")
    return done


def _resolve_commit(ref: str) -> str:
    done = subprocess.run(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
                          cwd=REPO, capture_output=True, text=True)
    if done.returncode != 0:
        raise ValueError(f"{ref} is not a commit in {REPO}")
    return done.stdout.strip()


def _new_output_problems(output, working_root: pathlib.Path) -> "list[str]":
    if output is None:
        return ["--output (a new file inside --root) is required"]
    output = pathlib.Path(output).expanduser().resolve()
    problems = []
    if working_root not in output.parents:
        problems.append(f"{output} is not inside --root {working_root}")
    if os.path.lexists(output):
        problems.append(f"{output} exists; a receipt is never overwritten")
    return problems


def _extract_stream(job: "_V2Job", step: "_V2Step", target: pathlib.Path,
                    log_dir: pathlib.Path, *, stdin=None) -> dict:
    """P0 step 2's extraction: `tar -x` of the pax stream on this process's
    stdin into `target`, a recorded child in its own session."""
    log_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with open(log_dir / "tar.stdout", "wb") as out, \
            open(log_dir / "tar.stderr", "wb") as err:
        proc = subprocess.Popen(
            ["tar", "-x", "--no-mac-metadata", "-f", "-", "-C", str(target)],
            stdin=sys.stdin.buffer if stdin is None else stdin, stdout=out,
            stderr=err, env=_v2_env(step), start_new_session=True)
    job.register(proc.pid)
    try:
        while proc.poll() is None:
            if job.stop_reason or job.remaining() <= 0:
                break
            time.sleep(0.5)
    finally:
        teardown = _terminate_family(proc, grace=FAMILY_TERM_GRACE_SECONDS,
                                     group_term=True)
        job._exited(proc.pid)
    job.check()
    if teardown["exitCode"] != 0:
        raise _V2Refusal(f"tar -x exited {teardown['exitCode']}: "
                         + (log_dir / "tar.stderr").read_text(
                             errors="replace")[-1500:])
    return {"exitCode": teardown["exitCode"],
            "durationS": round(time.monotonic() - started, 3),
            "group": teardown["group"]}


def _detach_and_seal(job: "_V2Job", attached, bundle: pathlib.Path,
                     receipt: dict, *, wal_key: str = "checkpoints") -> None:
    """Quiesce, require no holder, detach and seal (spec §5.3 step 8). The
    WAL checkpoint results go to `wal_key` (P0's `checkpoints` is its list
    of sealed stage checkpoints). A watchdog stop or a signal at any point
    before the seal refuses it (#937 F1)."""
    si = job.si
    job.check()
    # Quiet first (#937 SD7): a live owned worker could still be writing
    # C/data, so it is reaped before the WAL checkpoint and the inventory
    # record the state the seal then binds; re-checked after them.
    _require_quiet_volume(job, receipt, "the seal")
    receipt[wal_key] = _checkpoint_stores(job.canonical_root / "data")
    receipt["carriers"] = _journal_carriers(job.canonical_root / "data")
    receipt["sourceInventory"] = si.inventory_record(job.canonical_root)
    _require_quiet_volume(job, receipt, "the seal")
    teardown = job.lifecycle.detach(attached)
    receipt["detach"] = teardown.as_dict()
    if teardown.problems:
        raise _V2Refusal("detach before the seal: "
                         + "; ".join(teardown.problems))
    job.check()
    receipt["seal"] = si.bundle_seal(bundle, content=True)


def _p0_verify_extraction(job: "_V2Job", receipt: dict,
                          expected: dict) -> dict:
    """P0 step 2: census, fingerprint and the two-sided digest of the
    extracted volume, before anything is normalized. Returns the measured
    {"fingerprint", "digest"}; refuses unless all three verify."""
    si, canonical = job.si, job.canonical_root
    inventory = si.source_inventory(canonical)
    zst = sorted(rel for rel in inventory
                 if rel.startswith("codex-") and rel.endswith(".zst"))
    fingerprint = _image_fixture_fingerprint(canonical)
    digest = si._content_digest(canonical)
    receipt["census"] = {"regularFiles": len(inventory),
                         "expected": P0_SOURCE_FILES, "zst": zst,
                         "symlinks": 0}
    receipt["fingerprints"] = {
        "sourceHost": expected["fingerprint"], "image": fingerprint,
        "equal": fingerprint == expected["fingerprint"],
        "matches857": fingerprint.startswith(P0_857_FINGERPRINT_EDGES[0])
        and fingerprint.endswith(P0_857_FINGERPRINT_EDGES[1])}
    receipt["digests"] = {"sourceHost": expected["digest"], "image": digest,
                          "equal": digest["sha256"] == expected["digest"]}
    census = []
    if len(inventory) != P0_SOURCE_FILES:
        census.append(f"{len(inventory)} regular files, not "
                      f"{P0_SOURCE_FILES}")
    if zst:
        census.append(f"{len(zst)} *.zst file(s) under codex-*")
    if not receipt["fingerprints"]["equal"]:
        census.append("the image's fingerprint differs from the source "
                      "host's pre-pass")
    if not receipt["digests"]["equal"]:
        census.append("the image's content digest differs from the "
                      "source host's")
    if census:
        raise _V2Refusal("P0 extraction does not verify: "
                         + "; ".join(census))
    return {"fingerprint": fingerprint, "digest": digest}


def _p0_checkpoint(job: "_V2Job", attached, bundle: pathlib.Path,
                   receipt: dict, stage: str, stamp: str, *,
                   path: pathlib.Path, reattach: bool, facts: dict):
    """A sealed P0 checkpoint (#937 I4): with no unknown holder, detach the
    working bundle, clone it once to W/p0-<stage>-<stamp>.sparsebundle, seal
    the clone by metadata and write the checkpoint JSON at `path`; then
    reattach the working bundle (returned) when `reattach`. The checkpoint
    bundle itself is never attached: a resume works on a fresh clone."""
    si, canonical = job.si, job.canonical_root
    path = pathlib.Path(path)
    clone = job.working_root / f"p0-{stage}-{stamp}.sparsebundle"
    for target in (path, clone):
        if os.path.lexists(target):
            raise _V2Refusal(f"{target} exists; a checkpoint is never "
                             "overwritten")
    # Quiet first (#937 SD7): reap owned workers before the inventories
    # the checkpoint records, and re-check after them.
    _require_quiet_volume(job, receipt, f"the {stage} checkpoint")
    inventory = si.inventory_record(canonical)
    retained = canonical / ".p0-retained"
    retained_inventory = (si.source_inventory(retained)
                          if retained.is_dir() else None)
    _require_quiet_volume(job, receipt, f"the {stage} checkpoint")
    teardown = job.lifecycle.detach(attached)
    receipt.setdefault("checkpointDetaches", []).append(teardown.as_dict())
    if teardown.problems:
        raise _V2Refusal(f"detach before the {stage} checkpoint: "
                         + "; ".join(teardown.problems))
    si.clonefile_bundle(bundle, clone)
    seal = si.bundle_seal(clone, content=False)
    record = {"schemaVersion": 1, "kind": P0_CHECKPOINT_KIND, "passed": True,
              "stage": stage, "createdAt": _utc_now(), "bundle": str(clone),
              "workingBundle": str(bundle), "seal": seal,
              "sourceInventory": inventory,
              "retainedInventory": retained_inventory,
              "stDev": inventory["stDev"], "canonicalRoot": str(canonical),
              "imageDescriptor": dict(V2_IMAGE_DESCRIPTOR),
              "producerSha": P0_PRODUCER_SHA, **facts}
    _write_new_json(path, record)
    receipt["checkpoints"].append({
        "stage": stage, "path": str(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "seal": seal["sealSha256"]})
    if not reattach:
        return None
    attached = job.lifecycle.attach(bundle)
    receipt.setdefault("reattached", []).append(attached.as_dict())
    return attached


def _read_p0_checkpoint(path) -> "tuple[dict, str]":
    """A passing P0 checkpoint and the SHA-256 of its bytes; anything else
    raises ValueError."""
    raw = pathlib.Path(path).expanduser().read_bytes()
    checkpoint = _strict_json(raw)
    if (not isinstance(checkpoint, dict)
            or checkpoint.get("kind") != P0_CHECKPOINT_KIND
            or checkpoint.get("passed") is not True
            or checkpoint.get("stage") not in P0_CHECKPOINT_STAGES):
        raise ValueError(f"{path} is not a passing P0 checkpoint")
    if checkpoint.get("producerSha") != P0_PRODUCER_SHA:
        raise ValueError(f"{path} was taken for producer "
                         f"{checkpoint.get('producerSha')}, not "
                         f"{P0_PRODUCER_SHA}")
    pre = checkpoint.get("prePass") or {}
    for name in ("fingerprint", "digest"):
        if not isinstance(pre.get(name), str) or not _HEX64.fullmatch(
                pre[name]):
            raise ValueError(f"{path} records no pre-pass {name}")
    for key in ("extracted", "measured", "sourceInventory", "seal", "bundle"):
        if not checkpoint.get(key):
            raise ValueError(f"{path} records no {key}")
    if checkpoint["stage"] == "rebuilt" and not checkpoint.get(
            "normalization"):
        raise ValueError(f"{path} is a rebuilt checkpoint without its "
                         "normalization facts")
    return checkpoint, hashlib.sha256(raw).hexdigest()


def _p0_resume_verify(job: "_V2Job", checkpoint: dict, receipt: dict) -> None:
    """A resumed P0's attached clone against its checkpoint: the exact source
    inventory (relpath, st_ino, size, mtime_ns), the retained originals', and
    a re-run fingerprint and content digest equal to the checkpoint's, whose
    extraction equals the source host's pre-pass. Refuses otherwise."""
    si, canonical = job.si, job.canonical_root
    inventory = si.source_inventory(canonical)
    sealed = {rel: [int(v) for v in values[:3]] for rel, values in
              checkpoint["sourceInventory"]["files"].items()}
    differ = sorted(rel for rel in set(sealed) | set(inventory)
                    if sealed.get(rel) != inventory.get(rel))
    if differ:
        raise _V2Refusal(f"{len(differ)} file(s) differ from the checkpoint's "
                         f"source inventory; first {differ[:20]}")
    retained = canonical / ".p0-retained"
    now_retained = (si.source_inventory(retained)
                    if retained.is_dir() else None)
    recorded = checkpoint.get("retainedInventory")
    if recorded is not None:
        recorded = {rel: [int(v) for v in values[:3]]
                    for rel, values in recorded.items()}
    if recorded != now_retained:
        raise _V2Refusal("the retained originals differ from the "
                         "checkpoint's retained inventory")
    fingerprint = _image_fixture_fingerprint(canonical)
    digest = si._content_digest(canonical)
    measured, extracted = checkpoint["measured"], checkpoint["extracted"]
    pre = checkpoint["prePass"]
    receipt["resumeVerification"] = {
        "fingerprint": fingerprint, "digest": digest,
        "checkpointFingerprint": measured["fingerprint"],
        "checkpointDigest": measured["digest"]["sha256"]}
    problems = []
    if fingerprint != measured["fingerprint"]:
        problems.append("the clone's fingerprint differs from the "
                        "checkpoint's")
    if digest["sha256"] != measured["digest"]["sha256"]:
        problems.append("the clone's content digest differs from the "
                        "checkpoint's")
    if (extracted["fingerprint"] != pre["fingerprint"]
            or extracted["digest"]["sha256"] != pre["digest"]):
        problems.append("the checkpoint's extraction does not equal the "
                        "source host's pre-pass")
    receipt["resumeVerification"]["equal"] = not problems
    if problems:
        raise _V2Refusal("the resumed clone does not verify: "
                         + "; ".join(problems))


def _p0_saved_retention(checkpoint: dict, retained: pathlib.Path) -> dict:
    """What `_defer_retention` returned before a `rebuilt` checkpoint: the
    original config bytes from the retained copy (their digest must equal the
    checkpoint's) and the recorded original stamp."""
    facts = checkpoint["normalization"]
    original = (retained / "config.json").read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    if digest != facts.get("configSha256"):
        raise _V2Refusal("the retained config.json differs from the bytes the "
                         "rebuilt checkpoint recorded")
    return {"config": original, "stamp": facts.get("originalStamp"),
            "retentionDays": facts.get("retentionDays"),
            "configSha256": digest}


def prepare_fixture_image(args) -> dict:
    """P0 (spec §5.3, steps 1-8): the fixture image, once. The stdin forms
    read the pax tar stream; every form seals an `extracted` checkpoint once
    the stream verifies and a `rebuilt` one once the producer's rebuild
    succeeds (#937 I4). `--extract-only` stops at the first, whose JSON is
    `--output`; `--resume-from` continues from a checkpoint's verified clone.
    Otherwise writes `--output` (W/p0-receipt.json)."""
    si = _soak_image()
    working = pathlib.Path(args.root).expanduser().resolve()
    output = getattr(args, "output", None)
    extract_only = bool(getattr(args, "extract_only", False))
    resume_from = getattr(args, "resume_from", None)
    problems = _new_output_problems(output, working)
    checkpoint = checkpoint_sha = None
    if resume_from:
        if extract_only:
            problems.append("--extract-only and --resume-from are exclusive")
        try:
            checkpoint, checkpoint_sha = _read_p0_checkpoint(resume_from)
        except (OSError, ValueError) as exc:
            problems.append(f"--resume-from: {exc}")
        expected = dict((checkpoint or {}).get("prePass") or {})
    else:
        expected = {"fingerprint": getattr(args, "source_fingerprint", None),
                    "digest": getattr(args, "source_digest", None)}
        for name, value in expected.items():
            if not isinstance(value, str) or not _HEX64.fullmatch(value):
                problems.append(f"--source-{name} (the source host's "
                                "read-only pre-pass value, 64 hex) is "
                                "required")
    if problems:
        raise ValueError("; ".join(problems))
    output = pathlib.Path(output).expanduser().resolve()
    canonical = pathlib.Path(
        getattr(args, "canonical_root", None)
        or (checkpoint or {}).get("canonicalRoot")
        or si.CANONICAL_ROOT_DEFAULT)
    source_bundle = None
    if checkpoint is not None:
        source_bundle = pathlib.Path(checkpoint["bundle"])
        remedy = ("remedy: resume from an earlier checkpoint whose bundle "
                  "still matches its seal, or re-run the stdin form; a "
                  "checkpoint bundle is never repaired or attached")
        if not source_bundle.is_dir():
            raise ValueError(f"the checkpoint bundle {source_bundle} is "
                             f"missing, so it cannot match its seal; {remedy}")
        seal_problems = si.seal_metadata_problems(checkpoint["seal"],
                                                  source_bundle)
        if seal_problems:
            raise ValueError(f"the checkpoint bundle {source_bundle} does not "
                             "match its seal: " + "; ".join(seal_problems)
                             + f"; {remedy}")
    stamp = _utc_stamp()
    bundle = working / f"p0-{stamp}.sparsebundle"
    evidence = working / "evidence" / f"p0-{stamp}"
    receipt_path = (working / f"p0-extract-{stamp}-receipt.json"
                    if extract_only else output)

    def checkpoint_path(stage: str) -> pathlib.Path:
        if extract_only and stage == "extracted":
            return output
        return working / f"p0-checkpoint-{stage}-{stamp}.json"

    receipt = {"schemaVersion": 1, "kind": P0_RECEIPT_KIND,
               "startedAt": _utc_now(), "workingRoot": str(working),
               "canonicalRoot": str(canonical), "bundle": str(bundle),
               "evidenceRoot": str(evidence), "producerSha": P0_PRODUCER_SHA,
               "imageDescriptor": dict(V2_IMAGE_DESCRIPTOR),
               "backing": _storage_identity(working),
               "mode": ("resume" if checkpoint else "extract-only"
                        if extract_only else "one-shot"),
               "checkpoints": [],
               "command": [str(a) for a in sys.argv], "problems": []}
    if checkpoint is not None:
        receipt["resumedFrom"] = {
            "stage": checkpoint["stage"],
            "path": str(pathlib.Path(resume_from).expanduser().resolve()),
            "sha256": checkpoint_sha, "bundle": str(source_bundle),
            "seal": checkpoint["seal"]["sealSha256"]}
    evidence.mkdir(parents=True, exist_ok=False)
    data = canonical / "data"
    job = _V2Job(working_root=working, canonical_root=canonical, kind="full",
                 deadline_s=si.BudgetWatchdog.KINDS["full"]["seconds"],
                 ledger=working / "budget.json")
    runner = None
    try:
        with job:
            if checkpoint is None:
                job.lifecycle.create(bundle)
                attached = job.lifecycle.attach(bundle)
                receipt["image"] = attached.as_dict()
                receipt["extraction"] = _extract_stream(
                    job, _V2Step("p0-extract", working), canonical,
                    evidence / "logs")
                extracted = _p0_verify_extraction(job, receipt, expected)
                job.check()
                attached = _p0_checkpoint(
                    job, attached, bundle, receipt, "extracted", stamp,
                    path=checkpoint_path("extracted"),
                    reattach=not extract_only,
                    facts={"prePass": expected, "extracted": extracted,
                           "measured": extracted,
                           "census": receipt["census"],
                           "receipt": str(receipt_path)})
                stage = "extracted"
            else:
                # Never the checkpoint bundle itself: a fresh clone, verified.
                si.clonefile_bundle(source_bundle, bundle)
                attached = job.lifecycle.attach(bundle)
                receipt["image"] = attached.as_dict()
                _p0_resume_verify(job, checkpoint, receipt)
                extracted = checkpoint["extracted"]
                receipt["census"] = checkpoint.get("census")
                receipt["fingerprints"] = {
                    "sourceHost": expected["fingerprint"],
                    "image": extracted["fingerprint"],
                    "equal": extracted["fingerprint"]
                    == expected["fingerprint"],
                    "matches857": extracted["fingerprint"].startswith(
                        P0_857_FINGERPRINT_EDGES[0])
                    and extracted["fingerprint"].endswith(
                        P0_857_FINGERPRINT_EDGES[1])}
                receipt["digests"] = {
                    "sourceHost": expected["digest"],
                    "image": extracted["digest"],
                    "equal": extracted["digest"]["sha256"]
                    == expected["digest"]}
                stage = checkpoint["stage"]
            job.check()
            if not extract_only:
                retained = canonical / ".p0-retained"
                producer = materialize_checkout_ref(
                    P0_PRODUCER_SHA,
                    working / "checkouts"
                    / f"producer-{P0_PRODUCER_SHA[:12]}-{stamp}",
                    env=_v2_env(_V2Step("p0-git", working)))
                receipt["producer"] = {"sha": P0_PRODUCER_SHA,
                                       "checkout": str(producer)}
                version = _user_version(data / "stats.db")
                receipt["producer"]["statsUserVersion"] = version
                if version != P0_STATS_USER_VERSION:
                    raise _V2Refusal(f"stats user_version {version} is not "
                                     f"the producer's {P0_STATS_USER_VERSION}")
                runner = job.run(evidence / "logs")
                if stage == "extracted":
                    # Step 3: retain the originals beside the corpus.
                    retained.mkdir()
                    for name in (*si.STORE_FILES, "config.json"):
                        if (data / name).exists():
                            _clonefile(data / name, retained / name)
                    # Step 4: normalize with the producer, retention
                    # disabled.
                    env = _v2_env(_V2Step("p0-normalize", working, canonical))
                    saved = _defer_retention(data)
                    receipt["normalization"] = {
                        "retentionDays": saved["retentionDays"],
                        "configSha256": saved["configSha256"],
                        "originalStamp": saved["stamp"]}
                    _checked(runner(_product(producer, "cache-sync",
                                             "--rebuild", "--source", "all"),
                                    env=env, capture_output=True, text=True,
                                    timeout=job.remaining()),
                             "the producer's cache-sync --rebuild --source all")
                    job.check()
                    attached = _p0_checkpoint(
                        job, attached, bundle, receipt, "rebuilt", stamp,
                        path=checkpoint_path("rebuilt"), reattach=True,
                        facts={"prePass": expected, "extracted": extracted,
                               "measured": {
                                   "fingerprint": _image_fixture_fingerprint(
                                       canonical),
                                   "digest": si._content_digest(canonical)},
                               "census": receipt["census"],
                               "normalization": {
                                   **receipt["normalization"],
                                   "statsUserVersion": version},
                               "receipt": str(receipt_path)})
                    job.check()
                else:
                    saved = _p0_saved_retention(checkpoint, retained)
                    receipt["normalization"] = {
                        key: checkpoint["normalization"].get(key)
                        for key in ("retentionDays", "configSha256",
                                    "originalStamp")}
                # Spec §5.3 step 5 restores the FIXTURE's stamp, which the
                # pinned constant names; a corpus whose own stamp differs is
                # refused, never rewritten to the constant (#937 F6).
                if saved["stamp"] != P0_LAST_PRUNE_AT:
                    raise _V2Refusal(
                        f"the corpus's conversation_retention_last_prune_at "
                        f"{saved['stamp']!r} is not the pinned "
                        f"{P0_LAST_PRUNE_AT}; another corpus or another "
                        "prune state")
                # Step 5: the pinned prune, in the producer's own modules.
                (data / "config.json").write_bytes(saved["config"])
                prune = _pinned_retention_prune(
                    producer, _v2_env(_V2Step("p0-prune", working, canonical)),
                    now_utc=P0_PRUNE_NOW_UTC, retention_days=P0_RETENTION_DAYS,
                    run=runner)
                _set_meta(data / "conversations.db",
                          "conversation_retention_last_prune_at",
                          saved["stamp"])
                meta = _store_meta(data)
                receipt["pinnedPrune"] = {
                    **prune, "freelistPages": _freelist_pages(
                        data / "conversations.db"),
                    "cacheMeta": (meta.get("conversations.db") or {}).get(
                        "cacheMeta")}
                restored = _retention_days_of(data)
                receipt["retentionDays"] = restored
                meta_problems = []
                if restored != P0_RETENTION_DAYS:
                    meta_problems.append(f"the restored retention_days is "
                                         f"{restored}, not "
                                         f"{P0_RETENTION_DAYS}")
                if _meta_value(data / "conversations.db",
                               "conversation_retention_last_prune_at") \
                        != P0_LAST_PRUNE_AT:
                    meta_problems.append("conversation_retention_last_prune_at"
                                         " was not restored")
                # Step 7's omitted cache_meta, key by key against the
                # retained stores (#937 F6).
                receipt["metaComparison"] = _p0_meta_comparison(retained,
                                                                data)
                meta_problems.extend(receipt["metaComparison"]["problems"])
                job.check()
                # Steps 6-7: cursor evidence and equivalence, run even when
                # the meta check failed, so one run records every finding.
                file_key, key_error = _producer_file_key(producer)
                receipt["equivalenceFileKey"] = {
                    "source": "producer _lib_source_identity.codex_file_key",
                    "loaded": file_key is not None, "error": key_error}
                equivalence = si.StoreEquivalence(
                    canonical_root=canonical,
                    inventory=si.source_inventory(canonical),
                    file_key=file_key).compare(retained, data)
                receipt["equivalence"] = equivalence
                if meta_problems:
                    raise _V2Refusal("P0 meta restore refuses: "
                                     + "; ".join(meta_problems[:10]))
                if equivalence["problems"]:
                    raise _V2Refusal("P0 equivalence refuses: "
                                     + "; ".join(equivalence["problems"][:10]))
                # Step 8: quiesce, detach and seal.
                shutil.rmtree(retained)
                _detach_and_seal(job, attached, bundle, receipt,
                                 wal_key="walCheckpoints")
    except si.ImageInterrupted as exc:
        receipt["problems"].append(f"interrupted: {exc}")
    except (si.ImageRefusal, _V2Refusal, *_V2_ERRORS) as exc:
        receipt["problems"].append(_refusal_text(exc))
    receipt.update(job.records)
    receipt["problems"].extend(_stop_problems(job))
    teardown = receipt.get("teardown") or {}
    receipt["problems"].extend(f"teardown: {p}"
                               for p in teardown.get("problems") or [])
    receipt["processWrites"] = _process_writes(runner)
    receipt["finishedAt"] = _utc_now()
    if extract_only:
        receipt["passed"] = not receipt["problems"] and any(
            c["stage"] == "extracted" for c in receipt["checkpoints"])
    else:
        receipt["passed"] = not receipt["problems"] and "seal" in receipt
    _write_new_json(receipt_path, receipt)
    return receipt


def _process_writes(runner) -> list:
    """Each recorded child's own write counter (P0 and P1 alike, #937 F8)."""
    return [{key: record.get(key) for key in ("label", "writeBytes",
                                              "writeStatus", "durationS",
                                              "returncode")}
            for record in getattr(runner, "records", None) or []]


#: P0 step 5's cache_meta expectation (#937 F6), key by key. The classes
#: come from the producer's (4892abbec) own writers and the retained corpus's
#: keys: a pinned key equals its constant on both sides; a key the pinned
#: prune writes is recorded; a key the producer stamps with its own constant
#: must hold that constant; a contract or version key is present in both
#: stores and equal; a key the producer's `cache-sync --rebuild` regenerates
#: (clocks, mutation counters, generation ids, cursors, parse health,
#: completion markers) is recorded with both values, and one marked required
#: must survive the rebuild. Any other key, on either side, is a problem that
#: names it: an unclassified key (a pending flag, say) fails closed.
P0_META_PINNED = {"conversations.db": {
    "conversation_retention_last_prune_at": P0_LAST_PRUNE_AT}}
P0_META_WRITTEN = {"conversations.db": (
    "conversation_retention_reclaim_pending",)}
P0_META_EQUAL = {
    "conversations.db": ("codex_conversation_contract_version",
                         "codex_find_projection_complete_version",
                         "conversation_account_dimension",
                         "conversation_schema_version")}
#: Keys the producer stamps with its own constant on the rebuild: the
#: normalized value must be that constant, the retained one is recorded. The
#: rollup pricing fingerprint is the producer's PRICING_SNAPSHOT_DATE
#: (4892abbec:bin/_lib_pricing.py:71); the corpus was last priced by an
#: older binary (2026-09-05), so equality with the retained store refused a
#: correct P0 (full-size run, 2026-11-09).
P0_PRODUCER_PRICING_FP = "2026-09-23"
P0_META_PRODUCER = {
    "cache.db": {"conversation_sessions_pricing_fp": P0_PRODUCER_PRICING_FP},
    "conversations.db": {
        "conversation_sessions_pricing_fp": P0_PRODUCER_PRICING_FP}}
P0_META_REGENERATED = {
    "cache.db": ("claude_ingest_walk_complete",
                 "codex_accounting_mutation_seq",
                 "codex_attribution_rehydrated_hw",
                 "codex_physical_mutation_seq",
                 "codex_quota_projection_certificate",
                 "codex_window_attribution_cursor",
                 "conversation_render_revision",
                 "dashboard_codex_full_walk_complete",
                 "dashboard_frontier_generation_claude",
                 "dashboard_frontier_generation_codex",
                 "parse_health_claude", "parse_health_codex",
                 "session_entries_mutation_seq"),
    "conversations.db": ("claude_account_stamp_coverage_complete",
                         "codex_find_projection_generation",
                         "conversation_render_revision",
                         "dashboard_frontier_generation_claude",
                         "dashboard_frontier_generation_codex")}
#: Regenerated keys a clean rebuild must re-establish: the walk-complete
#: marker certifies that the rebuild's exhaustive walk ended cleanly.
P0_META_REQUIRED = {"cache.db": ("claude_ingest_walk_complete",)}


def _p0_meta_comparison(retained: pathlib.Path, data: pathlib.Path) -> dict:
    """Every cache_meta key of both stores, retained against normalized, key
    by key against P0's expectation (spec §5.3 step 7's omitted family
    "compared key by key against the recorded expectation in step 5"): a
    contract key missing, extra or changed, a required regenerated key
    missing, a pinned key off its constant, or any unclassified key is a
    problem that names it; regenerated and prune-written keys are recorded
    with both values."""
    before, after = _store_meta(retained), _store_meta(data)
    out = {"stores": {}, "problems": []}
    for store in ("cache.db", "conversations.db"):
        a = (before.get(store) or {}).get("cacheMeta") or {}
        b = (after.get(store) or {}).get("cacheMeta") or {}
        pinned = P0_META_PINNED.get(store, {})
        written = P0_META_WRITTEN.get(store, ())
        equal_keys = P0_META_EQUAL.get(store, ())
        regenerated = P0_META_REGENERATED.get(store, ())
        required = P0_META_REQUIRED.get(store, ())
        producer = P0_META_PRODUCER.get(store, {})
        entry = {"retainedKeys": len(a), "normalizedKeys": len(b),
                 "equal": 0, "missing": [], "extra": [], "changed": [],
                 "unclassified": [], "pinned": {}, "written": {},
                 "regenerated": {}, "producer": {}}
        for key in sorted(set(a) | set(b)):
            if key in pinned:
                ok = a.get(key) == pinned[key] == b.get(key)
                entry["pinned"][key] = {"retained": a.get(key),
                                        "normalized": b.get(key),
                                        "expected": pinned[key], "equal": ok}
                if not ok:
                    out["problems"].append(
                        f"{store} cache_meta {key}: retained {a.get(key)!r}, "
                        f"normalized {b.get(key)!r}, pinned {pinned[key]!r}")
            elif key in written:
                entry["written"][key] = {"retained": a.get(key),
                                         "normalized": b.get(key)}
            elif key in producer:
                ok = b.get(key) == producer[key]
                entry["producer"][key] = {"retained": a.get(key),
                                          "normalized": b.get(key),
                                          "expected": producer[key],
                                          "equal": ok}
                if not ok:
                    out["problems"].append(
                        f"{store} cache_meta {key}: normalized "
                        f"{b.get(key)!r}, the producer's {producer[key]!r}")
            elif key in regenerated:
                entry["regenerated"][key] = {
                    "retained": None if key not in a else str(a[key])[:200],
                    "normalized": None if key not in b else str(b[key])[:200]}
                if key in required and key in a and key not in b:
                    entry["missing"].append(key)
            elif key not in equal_keys:
                entry["unclassified"].append(key)
            elif key not in b:
                entry["missing"].append(key)
            elif key not in a:
                entry["extra"].append(key)
            elif a[key] != b[key]:
                entry["changed"].append(key)
            else:
                entry["equal"] += 1
        for kind, label in (("missing", "missing from the normalized store"),
                            ("extra", "extra in the normalized store"),
                            ("changed", "changed"),
                            ("unclassified", "outside P0's expectation")):
            if entry[kind]:
                out["problems"].append(
                    f"{store} cache_meta: {len(entry[kind])} key(s) {label}: "
                    f"{entry[kind][:20]}")
        entry["changedValues"] = {
            key: [str(a.get(key))[:200], str(b.get(key))[:200]]
            for key in entry["changed"][:20]}
        out["stores"][store] = entry
    return out


def _producer_file_key(producer: pathlib.Path):
    """(codex_file_key, error): the producer's own stdlib-only
    `_lib_source_identity.codex_file_key`, so P0's equivalence names the path
    of every advanced Codex incarnation (#937 F7). Evidence only: a module
    that cannot be loaded leaves the paths unnamed and says why."""
    path = pathlib.Path(producer) / "bin" / "_lib_source_identity.py"
    try:
        loader = importlib.machinery.SourceFileLoader(
            "p0_producer_source_identity", str(path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module.codex_file_key, None
    except (OSError, ImportError, AttributeError, SyntaxError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _freelist_pages(db: pathlib.Path) -> "int | None":
    try:
        with contextlib.closing(_ro_db(db)) as conn:
            return int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    except sqlite3.Error:
        return None


_MIGRATE_BODY = r'''
c = _tree()
cache = c._load_sibling("_cctally_cache")
cache.open_cache_db().close()
cache.open_conversations_db().close()
db = c._load_sibling("_cctally_db")
frontier = c._load_sibling("_lib_ingest_frontier")
keys = set()
for module, name in ((frontier, "_PENDING_META_KEYS"),
                     (frontier, "_CONVERSATION_PENDING_META_KEYS"),
                     (cache, "_TARGETED_DECLINE_FLAGS")):
    keys.update(getattr(module, name, ()) or ())
_emit({"opened": ["cache.db", "conversations.db"],
       "registries": {
           "maintenanceKeys": sorted(keys),
           "migrations": {
               "cache.db": [m.name for m in db._CACHE_MIGRATIONS],
               "conversations.db": [m.name
                                    for m in db._CONVERSATIONS_MIGRATIONS]}}})
'''

_QUOTA_INDEX_PROBE_BODY = r'''
c = _tree()
journal = c._load_sibling("_cctally_journal")
out = {"defined": hasattr(journal, "quota_index_valid")}
if out["defined"]:
    out["valid"] = bool(journal.quota_index_valid())
_emit(out)
'''

_QUOTA_INDEX_BODY = r'''
c = _tree()
journal = c._load_sibling("_cctally_journal")
out = {"defined": hasattr(journal, "quota_index_valid")}
if out["defined"]:
    out["validBefore"] = bool(journal.quota_index_valid())
    if not out["validBefore"]:
        journal.ensure_quota_index(budgeted=False)
        out["ensured"] = True
    out["valid"] = bool(journal.quota_index_valid())
_emit(out)
'''


def _read_receipt(path, kind: str) -> "tuple[dict, bytes]":
    raw = pathlib.Path(path).expanduser().read_bytes()
    receipt = _strict_json(raw)
    if receipt.get("kind") != kind or receipt.get("passed") is not True:
        raise ValueError(f"{path} is not a passing {kind} receipt")
    return receipt, raw


def prepare_tree_image(args) -> dict:
    """P1 (spec §5.4, steps 1-8): one tree image, in the tree's settled
    state on the device it seals. Writes `--output`
    (W/p1-<sha>-receipt.json)."""
    si = _soak_image()
    working = pathlib.Path(args.root).expanduser().resolve()
    problems = _new_output_problems(getattr(args, "output", None), working)
    if problems:
        raise ValueError("; ".join(problems))
    p0, p0_raw = _read_receipt(args.p0_receipt, P0_RECEIPT_KIND)
    tree_sha = _resolve_commit(args.tree)
    canonical = pathlib.Path(getattr(args, "canonical_root", None)
                             or p0["canonicalRoot"])
    output = pathlib.Path(args.output).expanduser().resolve()
    p0_bundle = pathlib.Path(p0["bundle"])
    stamp = _utc_stamp()
    bundle = working / f"p1-{tree_sha[:12]}-{stamp}.sparsebundle"
    evidence = working / "evidence" / f"p1-{tree_sha[:12]}-{stamp}"
    receipt = {"schemaVersion": 1, "kind": P1_RECEIPT_KIND,
               "startedAt": _utc_now(), "treeSha": tree_sha,
               "workingRoot": str(working), "canonicalRoot": str(canonical),
               "bundle": str(bundle), "evidenceRoot": str(evidence),
               "p0": {"path": str(pathlib.Path(args.p0_receipt).resolve()),
                      "sha256": hashlib.sha256(p0_raw).hexdigest(),
                      "seal": p0["seal"]["sealSha256"],
                      "bundle": str(p0_bundle),
                      "retentionDays": p0.get("retentionDays"),
                      "canonicalRoot": p0["canonicalRoot"],
                      "imageDescriptor": p0.get("imageDescriptor")},
               "deadlineSeconds": P1_DEADLINE_SECONDS,
               "command": [str(a) for a in sys.argv], "problems": []}
    seal_problems = si.seal_metadata_problems(p0["seal"], p0_bundle)
    if seal_problems:
        raise ValueError("the P0 bundle does not match its seal: "
                         + "; ".join(seal_problems))
    evidence.mkdir(parents=True, exist_ok=False)
    data = canonical / "data"
    job = _V2Job(working_root=working, canonical_root=canonical, kind="full",
                 deadline_s=P1_DEADLINE_SECONDS, ledger=working / "budget.json")
    runner = None
    try:
        with job:
            # Step 1: clone and attach; the P0 inventory, exactly.
            si.clonefile_bundle(p0_bundle, bundle)
            attached = job.lifecycle.attach(bundle)
            receipt["image"] = attached.as_dict()
            receipt["deviceEqualsP0"] = (attached.st_dev
                                         == p0["sourceInventory"]["stDev"])
            inventory = si.source_inventory(canonical)
            sealed = {rel: [int(v) for v in values[:3]] for rel, values in
                      p0["sourceInventory"]["files"].items()}
            differ = sorted(rel for rel in set(sealed) | set(inventory)
                            if sealed.get(rel) != inventory.get(rel))
            if differ:
                raise _V2Refusal(f"{len(differ)} file(s) differ from the P0 "
                                 f"inventory; first {differ[:20]}")
            checkout = materialize_checkout_ref(
                tree_sha, working / "checkouts" / f"tree-{tree_sha[:12]}-{stamp}",
                env=_v2_env(_V2Step("p1-git", working)))
            receipt["checkout"] = str(checkout)
            env = _v2_env(_V2Step(f"p1-{tree_sha[:12]}", working, canonical))
            runner = job.run(evidence / "logs")
            # Step 2: defer retention.
            saved = _defer_retention(data)
            receipt["retention"] = {"retentionDays": saved["retentionDays"],
                                    "configSha256": saved["configSha256"],
                                    "stamp": saved["stamp"]}
            before_state = _catchup_module().retained_state(data)
            # Step 3: the tree's ordinary migrating openers, nothing ingested.
            meta_before = _store_meta(data)
            receipt["migrate"] = _tree_child(
                checkout, _MIGRATE_BODY, [], env, run=runner,
                timeout=job.remaining())
            meta_after = _store_meta(data)
            receipt["migrations"] = {
                "before": {s: e["migrations"] for s, e in meta_before.items()},
                **_pending_set_by(meta_before, meta_after)}
            registries = receipt["migrate"].get("registries") or {}
            receipt["migrations"]["registries"] = registries
            pending = _pending_keys_by_family(
                receipt["migrations"]["pendingKeys"],
                registries.get("maintenanceKeys"))
            receipt["migrations"]["byFamily"] = pending
            job.check()
            # Step 4: the stats rebuild and the summary identity check.
            rebuilds = []

            def rebuild():
                done = _checked(runner(
                    _product(checkout, "db", "rebuild", "--db", "stats",
                             "--json"),
                    env=env, capture_output=True, text=True,
                    timeout=min(P1_STATS_REBUILD_SECONDS, job.remaining())),
                    "db rebuild --db stats")
                try:
                    rebuilds.append(json.loads(done.stdout))
                except ValueError:
                    rebuilds.append({"stdout": done.stdout[-2000:]})
                job.check()
            rebuild()
            receipt["segmentSummaries"] = _settle_segment_summaries(
                checkout, data / "journal", rebuild, env=env, run=runner)
            receipt["statsRebuilds"] = rebuilds
            # Step 5: the ordinary sync of the pending work.
            _checked(runner(_product(checkout, "cache-sync", "--source", "all"),
                            env=env, capture_output=True, text=True,
                            timeout=job.remaining()),
                     "cache-sync --source all")
            job.check()
            # R1's bearing: the quota index's state before the drain, read
            # only (never ensured here).
            quota_before = _tree_child(checkout, _QUOTA_INDEX_PROBE_BODY, [],
                                       env, run=runner,
                                       timeout=job.remaining())
            # Step 6: the default-mode drain to the settled judgement.
            drained, problem = _drain_before_admission(
                checkout, env, evidence, run=runner,
                deadline_s=job.remaining())
            receipt["drain"] = {"admitted": drained.get("admitted"),
                                "problems": drained.get("problems"),
                                "elapsedS": drained.get("elapsedS"),
                                "pendingState": drained.get("pendingState")}
            if problem:
                raise _V2Refusal(f"P1's drain did not settle: {problem}")
            quota = _tree_child(checkout, _QUOTA_INDEX_BODY, [], env,
                                run=runner, timeout=job.remaining())
            quota.update(_quota_index_bearing(quota_before, quota))
            receipt["quotaIndex"] = quota
            if quota.get("defined") and not quota.get("valid"):
                raise _V2Refusal("the tree's quota index is not valid after "
                                 "one ensure_quota_index(budgeted=False)")
            # Step 7: attribute every replay to a pending key.
            receipt["replayAttribution"] = _p1_replay_attribution(
                before_state, _catchup_module().retained_state(data), pending)
            receipt["statsEpoch"] = (drained.get("pendingState") or {}).get(
                "stats")
            # Step 8: restore, quiesce, detach and seal.
            _restore_retention(data, saved)
            _detach_and_seal(job, attached, bundle, receipt)
            receipt["deviceAtSeal"] = receipt["sourceInventory"]["stDev"]
    except si.ImageInterrupted as exc:
        receipt["problems"].append(f"interrupted: {exc}")
    except (si.ImageRefusal, _V2Refusal, *_V2_ERRORS) as exc:
        receipt["problems"].append(_refusal_text(exc))
    receipt.update(job.records)
    receipt["problems"].extend(_stop_problems(job))
    teardown = receipt.get("teardown") or {}
    receipt["problems"].extend(f"teardown: {p}"
                               for p in teardown.get("problems") or [])
    receipt["processWrites"] = _process_writes(runner)
    receipt["finishedAt"] = _utc_now()
    receipt["passed"] = not receipt["problems"] and "seal" in receipt
    _write_new_json(output, receipt)
    return receipt


def _quota_index_bearing(before: dict, after: dict) -> dict:
    """P1's quota-index state for review follow-up R1: valid before and after
    the drain, and whether it was rebuilt (by the drain itself, or by the one
    `ensure_quota_index(budgeted=False)`). A tree without
    `quota_index_valid` (56e66f07a) records null with the reason."""
    if not (before or {}).get("defined") or not (after or {}).get("defined"):
        return {"validBeforeDrain": None, "validAfterDrain": None,
                "rebuilt": None, "rebuiltBy": None,
                "reason": "the tree defines no _cctally_journal."
                          "quota_index_valid"}
    valid_before = bool(before.get("valid"))
    valid_after = bool(after.get("validBefore"))
    by = ("ensure" if after.get("ensured") else
          "drain" if not valid_before and valid_after else None)
    return {"validBeforeDrain": valid_before, "validAfterDrain": valid_after,
            "rebuilt": by is not None, "rebuiltBy": by, "reason": None}



# -- the two-tree relocation oracle (spec §6.2; off the merge path, lan) ----

#: Cursor families and the derived families each one feeds, with the
#: column that carries a derived row's source offset.
_ORACLE_CURSORS = (
    ("cache.db", "session_files"),
    ("conversations.db", "conversation_source_files"),
    ("cache.db", "codex_session_files"),
    ("conversations.db", "codex_conversation_source_files"),
)
_ORACLE_DERIVED = (
    ("cache.db", "session_entries", "line_offset", "session_files"),
    ("conversations.db", "conversation_messages", "byte_offset",
     "conversation_source_files"),
    ("cache.db", "codex_session_entries", "line_offset",
     "codex_session_files"),
    ("conversations.db", "codex_conversation_events", "line_offset",
     "codex_conversation_source_files"),
    ("conversations.db", "codex_conversation_messages", "line_offset",
     "codex_conversation_source_files"),
)
#: Cursor columns the evidence records (and GREEN compares with Control):
#: catchup's retained columns plus the logical identities.
_ORACLE_CURSOR_COLUMNS = (
    "last_byte_offset", "size_bytes", "inode", "device_id",
    "source_incarnation_id", "committed_prefix_sha256", "source_root_key",
    "account_key", "conversation_key", "last_conversation_key")
#: Derived-row columns that are not content: the surrogate id (judged on its
#: own), the source spelling (relocated in RED) and ingest clocks.
_ORACLE_NON_CONTENT = frozenset({"id", "source_path", "ingested_at",
                                 "created_at", "updated_at"})
ORACLE_SEED = 937
ORACLE_CASES = ("control", "red-v1", "green-v2", "clean-verification",
                "replacement-codex", "replacement-claude", "append-discovery")
ORACLE_KIND = "relocationOracle"


def _ro_rows(db: pathlib.Path, table: str, wanted=None):
    """(columns, rows) of `table`, read-only; ([], []) when absent."""
    if not db.exists():
        return [], []
    with contextlib.closing(_ro_db(db)) as conn:
        have = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        if not have:
            return [], []
        columns = have if wanted is None else [c for c in wanted if c in have]
        rows = conn.execute(
            f"SELECT {', '.join(columns)} FROM {table}").fetchall()
    return columns, rows


def _store_replay_evidence(before: pathlib.Path, after: pathlib.Path, *,
                           relocate=None) -> dict:
    """Store-based replay evidence between two snapshots of a data dir (spec
    §6.2): every cursor row before and after; replays (a new incarnation, an
    inode or root-key change, an offset below the pre-drain cursor, a
    vanished cursor, a derived row below the pre-drain cursor whose
    surrogate id or content changed, a deleted or newly inserted derived row
    below it); and the consumed input, the derived rows added at offsets in
    [pre-drain cursor, post-drain cursor). `relocate` maps a before-path to
    its after spelling (RED's v1 copy under another root)."""
    move = relocate or (lambda path: path)
    before, after = pathlib.Path(before), pathlib.Path(after)
    cursors, replays, floors = {}, [], {}

    def replay(kind, table, path, **detail):
        replays.append({"kind": kind, "table": table, "path": path, **detail})

    for store, table in _ORACLE_CURSORS:
        cols_a, rows_a = _ro_rows(before / store, table,
                                  ("path", *_ORACLE_CURSOR_COLUMNS))
        cols_b, rows_b = _ro_rows(after / store, table,
                                  ("path", *_ORACLE_CURSOR_COLUMNS))
        a = {move(r[0]): dict(zip(cols_a[1:], r[1:])) for r in rows_a}
        b = {r[0]: dict(zip(cols_b[1:], r[1:])) for r in rows_b}
        family = cursors[table] = {}
        floors[table] = {path: int(row.get("last_byte_offset") or 0)
                         for path, row in a.items()}
        for path in sorted(set(a) | set(b)):
            old, new = a.get(path), b.get(path)
            family[path] = {"before": old, "after": new}
            if new is None:
                replay("vanished cursor", table, path)
                continue
            if old is None:
                continue
            if int(new.get("last_byte_offset") or 0) < \
                    int(old.get("last_byte_offset") or 0):
                replay("reset", table, path,
                       offsets=[old.get("last_byte_offset"),
                                new.get("last_byte_offset")])
            for column in ("inode", "source_incarnation_id"):
                if column in old and old.get(column) != new.get(column):
                    replay("new incarnation", table, path, column=column,
                           values=[old.get(column), new.get(column)])
            if "source_root_key" in old and \
                    old.get("source_root_key") != new.get("source_root_key"):
                replay("root-key change", table, path)
    incarnations = {}
    for side, root in (("before", before), ("after", after)):
        _cols, rows = _ro_rows(root / "cache.db", "codex_file_incarnations",
                               ("file_identity", "incarnation"))
        incarnations[side] = {str(k): v for k, v in rows}
    for identity in sorted(set(incarnations["before"])
                           & set(incarnations["after"])):
        if incarnations["after"][identity] != incarnations["before"][identity]:
            replay("codex file incarnation advanced", "codex_file_incarnations",
                   identity, values=[incarnations["before"][identity],
                                     incarnations["after"][identity]])
    derived, consumed = {}, {}
    for store, table, offset_column, cursor_table in _ORACLE_DERIVED:
        def keyed(root, mover):
            columns, rows = _ro_rows(root / store, table)
            if not columns:
                return {}
            out = {}
            for row in rows:
                values = dict(zip(columns, row))
                content = {k: v for k, v in values.items()
                           if k not in _ORACLE_NON_CONTENT}
                out[(mover(values["source_path"]), int(values[offset_column]))] = (
                    values.get("id"), hashlib.sha256(json.dumps(
                        content, sort_keys=True, default=str).encode()
                    ).hexdigest())
            return out
        a, b = keyed(before, move), keyed(after, lambda path: path)
        floor = floors.get(cursor_table) or {}
        added = consumed[table] = {}
        stats = {"before": len(a), "after": len(b), "rewritten": 0,
                 "deleted": 0, "consumed": 0, "reinsertedBelowCursor": 0}
        for key in sorted(set(a) | set(b)):
            path, offset = key
            below = offset < floor.get(path, 0)
            old, new = a.get(key), b.get(key)
            if old is not None and new is not None:
                if old != new and below:
                    stats["rewritten"] += 1
                    replay("surrogate id changed" if old[0] != new[0]
                           else "content changed", table, path, offset=offset,
                           ids=[old[0], new[0]])
            elif old is not None:
                if below:
                    stats["deleted"] += 1
                    replay("deleted row", table, path, offset=offset)
            elif below:
                stats["reinsertedBelowCursor"] += 1
                replay("inserted below the cursor", table, path,
                       offset=offset, id=new[0])
            else:
                stats["consumed"] += 1
                added.setdefault(path, []).append(offset)
        stats["sha256"] = {side: hashlib.sha256(json.dumps(
            sorted([list(k), list(v)] for k, v in rows.items()),
            default=str).encode()).hexdigest()
            for side, rows in (("before", a), ("after", b))}
        derived[table] = stats
    kinds = {}
    for item in replays:
        kinds[item["kind"]] = kinds.get(item["kind"], 0) + 1
    return {"replayed": bool(replays), "replayKinds": kinds,
            "replays": replays[:500], "replayCount": len(replays),
            "cursors": cursors, "consumed": consumed, "derived": derived,
            "incarnations": incarnations}


def _snapshot_stores(data_dir: pathlib.Path, dest: pathlib.Path) -> dict:
    """A consistent copy (SQLite online backup) of the two cursor stores."""
    dest.mkdir(parents=True, exist_ok=False)
    out = {}
    for store in ("cache.db", "conversations.db"):
        source = data_dir / store
        if not source.exists():
            continue
        with contextlib.closing(sqlite3.connect(
                f"file:{urllib.parse.quote(str(source))}?mode=ro",
                uri=True)) as src, \
                contextlib.closing(sqlite3.connect(dest / store)) as dst:
            src.backup(dst)
        out[store] = (dest / store).stat().st_size
    return out


def _derived_content(snapshot: pathlib.Path) -> dict:
    """{table: {(path, offset): content digest}} of a snapshot's derived
    families, ids excluded (GREEN's post-drain store against Control's)."""
    out = {}
    for store, table, offset_column, _cursor in _ORACLE_DERIVED:
        columns, rows = _ro_rows(snapshot / store, table)
        entries = {}
        for row in rows:
            values = dict(zip(columns, row))
            content = {k: v for k, v in values.items()
                       if k not in _ORACLE_NON_CONTENT}
            entries[f"{values['source_path']}\t{values[offset_column]}"] = \
                hashlib.sha256(json.dumps(content, sort_keys=True,
                                          default=str).encode()).hexdigest()
        out[table] = entries
    return out


def _provider_event_row(root: pathlib.Path, provider: str, marker: str, *,
                        target: "pathlib.Path | None" = None):
    """(target, row): one complete provider record and the file it goes to,
    as `_append_provider_event` writes it (shared with the oracle's owed
    input, which names its own `target`)."""
    now = _utc_now()
    if provider == "claude":
        if target is None:
            paths = sorted((root / "claude" / "projects").rglob("*.jsonl"))
            if not paths:
                raise RuntimeError("production clone has no Claude source")
            target = paths[0]
        row = {
            "type": "assistant", "uuid": marker, "parentUuid": None,
            "sessionId": f"soak-{marker}", "timestamp": now,
            "cwd": "/bench/dashboard-soak", "gitBranch": "main",
            "requestId": f"request-{marker}",
            "message": {
                "id": f"message-{marker}", "role": "assistant",
                "model": "claude-sonnet-4-5-20250929", "content": marker,
                "usage": {"input_tokens": 100, "output_tokens": 50,
                          "cache_read_input_tokens": 0,
                          "cache_creation_input_tokens": 0},
            },
        }
        return target, row
    if provider != "codex":
        raise ValueError(f"unknown provider {provider}")
    paths = sorted(root.glob("codex-*/sessions/**/*.jsonl"))
    if not paths:
        raise RuntimeError("production clone has no Codex source")
    # The event must qualify as live Codex activity. A rollout whose
    # cursor names no conversation (one written before `session_meta`)
    # turns it into an incomplete accounting row, and the dashboard then
    # rebuilds the whole Codex source on every tick (#857 Task B).
    with contextlib.closing(sqlite3.connect(root / "data" / "cache.db")) as conn:
        cursors = {
            str(path): int(total or 0)
            for path, total in conn.execute(
                "SELECT path, last_total_tokens FROM codex_session_files "
                "WHERE last_conversation_key IS NOT NULL")
        }
    if target is None:
        target = next((path for path in paths if str(path) in cursors), None)
    if target is None or str(target) not in cursors:
        raise RuntimeError(
            "production clone has no Codex source with a conversation identity")
    prior_total = cursors[str(target)]
    row = {
        "timestamp": now, "type": "event_msg",
        "payload": {"type": "token_count", "info": {
            "last_token_usage": {
                "input_tokens": 200, "cached_input_tokens": 25,
                "output_tokens": 100, "reasoning_output_tokens": 25,
                "total_tokens": 300},
            "total_token_usage": {"total_tokens": prior_total + 300},
            "marker": marker,
        }},
    }
    return target, row


def _codex_identity_paths(canonical: pathlib.Path) -> "list[pathlib.Path]":
    """Codex rollouts whose accounting cursor names a conversation."""
    with contextlib.closing(_ro_db(canonical / "data" / "cache.db")) as conn:
        named = {row[0] for row in conn.execute(
            "SELECT path FROM codex_session_files "
            "WHERE last_conversation_key IS NOT NULL")}
    return [path for path in sorted(canonical.glob("codex-*/sessions/**/*.jsonl"))
            if str(path) in named]


def _oracle_targets(canonical: pathlib.Path) -> dict:
    """Disjoint files for each stimulus: the append case's own first files
    (as `_append_provider_event` picks them) stay out of every other role."""
    claude = sorted((canonical / "claude" / "projects").rglob("*.jsonl"))
    codex = _codex_identity_paths(canonical)
    if len(claude) < 5 or len(codex) < 4:
        raise _V2Refusal(f"the oracle corpus is too small ({len(claude)} "
                         f"Claude, {len(codex)} named Codex files)")
    return {"owedClaude": claude[1:3], "owedCodex": codex[1:3],
            "replaceClaudeLarger": claude[3], "replaceClaudeSameSize": claude[4],
            "replaceCodex": codex[3]}


def _append_owed_input(canonical: pathlib.Path, targets: dict) -> list:
    """O1's owed input: one complete record on each of two Claude
    transcripts and two Codex rollouts, and an incomplete trailing record
    (no newline) after it on the second of each."""
    owed = []
    for provider, paths in (("claude", targets["owedClaude"]),
                            ("codex", targets["owedCodex"])):
        for index, path in enumerate(paths):
            _target, row = _provider_event_row(
                canonical, provider, f"owed-{provider}-{index}", target=path)
            complete = (json.dumps(row, separators=(",", ":")) + "\n").encode()
            size = path.stat().st_size
            tail = b""
            if index == 1:
                _t, partial = _provider_event_row(
                    canonical, provider, f"partial-{provider}", target=path)
                text = json.dumps(partial, separators=(",", ":")).encode()
                tail = text[: len(text) // 2]
            with path.open("ab") as handle:
                handle.write(complete + tail)
            owed.append({"provider": provider, "path": str(path),
                         "beforeSize": size, "completeEnd": size + len(complete),
                         "incompleteBytes": len(tail)})
    return owed


_ORACLE_PROVIDER_FAMILIES = {
    "claude": (("session_files", "session_entries"),
               ("conversation_source_files", "conversation_messages")),
    "codex": (("codex_session_files", "codex_session_entries"),
              ("codex_conversation_source_files", None)),
}


def _consumption_problems(evidence: dict, owed: list) -> "list[str]":
    """Control's and GREEN's consumption rule: each owed target's cursors end
    at its last complete record (never past the incomplete tail), its
    accounting family committed rows only inside the owed complete suffix,
    and no other file consumed anything."""
    problems = []
    targets = {item["path"]: item for item in owed}
    for item in owed:
        for cursor_table, derived_table in _ORACLE_PROVIDER_FAMILIES[
                item["provider"]]:
            row = (evidence["cursors"].get(cursor_table) or {}).get(
                item["path"]) or {}
            after = (row.get("after") or {}).get("last_byte_offset")
            if after != item["completeEnd"]:
                problems.append(
                    f"{cursor_table} {item['path']}: cursor {after}, owed "
                    f"complete end {item['completeEnd']}")
            if derived_table is None:
                continue
            offsets = (evidence["consumed"].get(derived_table) or {}).get(
                item["path"]) or []
            if not offsets:
                problems.append(f"{derived_table} {item['path']}: the owed "
                                "complete record was not consumed")
            outside = [o for o in offsets if not
                       item["beforeSize"] <= o < item["completeEnd"]]
            if outside:
                problems.append(f"{derived_table} {item['path']}: rows "
                                f"outside the owed suffix at {outside[:5]}")
    for table, paths in evidence["consumed"].items():
        foreign = sorted(set(paths) - set(targets))
        if foreign:
            problems.append(f"{table}: consumed rows on files with no owed "
                            f"input, first {foreign[:3]}")
    return problems


def _replace_file(path: pathlib.Path, *, grow: bool) -> dict:
    """A replacement with a new inode and different content: the lines after
    the first reversed (the same size), plus one more complete record when
    `grow` (a size change)."""
    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    if len(lines) < 3 or not raw.endswith(b"\n"):
        raise _V2Refusal(f"{path} is too short to replace")
    body = lines[0] + b"".join(reversed(lines[1:]))
    if grow:
        body += lines[-1]
    if body == raw:
        raise _V2Refusal(f"replacing {path} would not change its content")
    before = os.stat(path)
    staged = path.with_name(path.name + ".oracle-replacement")
    staged.write_bytes(body)
    os.utime(staged, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(staged, path)
    after = os.stat(path)
    return {"path": str(path), "sizes": [before.st_size, after.st_size],
            "inodes": [before.st_ino, after.st_ino]}


def _new_rollout(canonical: pathlib.Path, template: pathlib.Path) -> dict:
    """Discovery: one new rollout file, a copy of `template` under a new
    session id, beside it."""
    first = json.loads(template.read_bytes().splitlines()[0])
    payload = first.get("payload") or {}
    old = payload.get("id") or payload.get("session_id")
    if not old:
        raise _V2Refusal(f"{template} has no session id in its session_meta")
    new = "-".join(secrets.token_hex(n) for n in (4, 2, 2, 2, 6))
    name = template.name.replace(old, new) if old in template.name else \
        f"rollout-oracle-{new}.jsonl"
    target = template.with_name(name)
    target.write_bytes(template.read_bytes().replace(old.encode(), new.encode()))
    return {"path": str(target), "template": str(template), "sessionId": new,
            "size": target.stat().st_size}


def _oracle_catchup(checkout, env, root: pathlib.Path, runner, job, *,
                    manifest=None) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    receipt, problem = _drain_before_admission(
        checkout, env, root, run=runner,
        deadline_s=min(WRITE_BUDGET_ADMISSION_SECONDS, job.remaining()),
        image_manifest=manifest)
    stability = receipt.get("stability") or {}
    rounds = stability.get("receipts") or [] if isinstance(stability,
                                                             dict) else []
    last = rounds[-1] if rounds and isinstance(rounds[-1], dict) else {}
    return {"inputMode": receipt.get("inputMode"),
            "admitted": receipt.get("admitted"),
            "problems": receipt.get("problems") or [],
            "invalid": problem, "elapsedS": receipt.get("elapsedS"),
            # The final round's unconsumed frontier entries, so a case can
            # tell an expected not-drained cause from any other (#937).
            "unconsumed": [{key: entry.get(key) for key in
                            ("logical", "provider", "reason", "cursor",
                             "completeEnd", "generation")}
                           for entry in last.get("unconsumed") or ()
                           if isinstance(entry, dict)]}


#: The drain verdict a not-drained backlog carries (`catchup.py` D6).
_NOT_DRAINED_PREFIX = "the fixture's backlog was not drained"
_UNCONSUMED_PROBLEM = re.compile(r"^round \d+: \d+ unconsumed frontier entr")


def _same_path(a, b) -> bool:
    if a is None or b is None:
        return False
    return str(a) == str(b) or os.path.realpath(str(a)) == os.path.realpath(
        str(b))


def _expected_not_drained(catchup: dict, same_size_path) -> "tuple":
    """(record or None, problems) for one oracle case's catch-up (#937).

    The same-size Claude replacement stimulus is observed only (spec §6.2):
    neither tree detects it, so its file stays "not consumed" and catch-up
    reports the backlog not drained. Exactly that cause, the one unconsumed
    entry being that file with reason "not consumed", is `expectedNotDrained`
    with its evidence. Any other not-drained cause, another file, the same
    file with another reason, or any other catch-up problem, is a failure,
    so a different not-drained cause cannot hide behind the stimulus."""
    invalid = catchup.get("invalid")
    if not invalid:
        return None, []
    entries = catchup.get("unconsumed") or []
    expected = (str(invalid).startswith(_NOT_DRAINED_PREFIX)
                and len(entries) == 1
                and _same_path(entries[0].get("logical"), same_size_path)
                and entries[0].get("reason") == "not consumed"
                and all(_UNCONSUMED_PROBLEM.match(str(p))
                        for p in catchup.get("problems") or ()))
    if not expected:
        return None, [f"catchup: {invalid}"]
    return {"path": str(same_size_path), "reason": "not consumed",
            "cause": "the same-size Claude replacement stimulus, observed "
                     "only (spec §6.2)",
            "invalid": invalid, "evidence": entries[0]}, []


def _image_admission(si, attached, canonical: pathlib.Path, sealed: dict,
                     directory: pathlib.Path) -> "tuple[dict, pathlib.Path]":
    equality = si.identity_equality(attached, si.source_inventory(canonical),
                                    {"sourceInventory": sealed})
    manifest = si.write_admission_inputs(directory, equality)
    return ({key: equality[key] for key in ("passed", "problems",
                                            "deviceMismatch",
                                            "manifestSha256")}, manifest)


def _control_identity(si, attached, canonical: pathlib.Path, sealed: dict,
                      directory: pathlib.Path) -> dict:
    """The oracle control's P2 identity equality (#937 F11): the same
    `identity_equality` the image cases run, recorded as measured. A failed
    or unrunnable check is the control's problem, never a skipped check."""
    try:
        identity, _manifest = _image_admission(si, attached, canonical,
                                               sealed, directory)
    except (OSError, RuntimeError, ValueError) as exc:
        return {"passed": False, "problems": [
            f"identity equality could not run: {exc}"],
            "deviceMismatch": None, "manifestSha256": None}
    identity = dict(identity)
    identity["problems"] = list(identity.get("problems") or [])
    if not identity.get("passed") and not identity["problems"]:
        identity["problems"].append("identity equality did not pass")
    return identity


def _cursor_identities(evidence: dict) -> dict:
    return {table: {path: (row.get("after") or {}) for path, row in
                    rows.items()}
            for table, rows in evidence["cursors"].items()}


def run_relocation_oracle(args) -> dict:
    """Spec §6.2 for one tree: build the small corpus in an image at the
    oracle's own canonical root, normalized by the tree, append the owed
    input, seal O1, then run Control, RED (v1), GREEN (v2), Clean
    verification, Replacement (Codex, Claude) and Append and discovery,
    each writing `W/oracle/<tree>/<case>.json` with store-based evidence.
    RED must show a replay (v1 fails) and every other case must pass."""
    si = _soak_image()
    working = pathlib.Path(args.root).expanduser().resolve()
    tree_sha = _resolve_commit(args.tree)
    stamp = _utc_stamp()
    canonical = pathlib.Path(getattr(args, "canonical_root", None) or (
        si.CANONICAL_ROOT_DEFAULT.parent / f"cctally-937-oracle-{stamp}"))
    out = working / "oracle" / tree_sha
    if os.path.lexists(out):
        raise ValueError(f"{out} exists; the oracle never overwrites a tree's "
                         "evidence")
    out.mkdir(parents=True)
    summary = {"schemaVersion": 1, "kind": ORACLE_KIND, "treeSha": tree_sha,
               "startedAt": _utc_now(), "workingRoot": str(working),
               "canonicalRoot": str(canonical), "cases": {}, "problems": [],
               "command": [str(a) for a in sys.argv]}
    cases = summary["cases"]

    def write_case(name: str, case: dict) -> None:
        case["case"] = name
        cases[name] = {"passed": case.get("passed"),
                       "expected": case.get("expected"),
                       "problems": case.get("problems") or []}
        _write_new_json(out / f"{name}.json", case)

    job = _V2Job(working_root=working, canonical_root=canonical, kind="oracle",
                 deadline_s=si.BudgetWatchdog.KINDS["oracle"]["seconds"],
                 ledger=out / "budget.json")
    o1 = working / f"oracle-{tree_sha[:12]}-o1-{stamp}.sparsebundle"
    try:
        with job:
            lifecycle = job.lifecycle
            checkout = materialize_checkout_ref(
                tree_sha, working / "checkouts" / f"oracle-{tree_sha[:12]}-{stamp}",
                env=_v2_env(_V2Step("oracle-git", working)))
            runner = job.run(out / "logs")
            # O1: the small corpus, normalized by the tree, owed input.
            staging = out / "staging"
            _build_fixture(staging, "small", ORACLE_SEED,
                           env=_v2_env(_V2Step("oracle-build", working)))
            lifecycle.create(o1)
            attached = lifecycle.attach(o1)
            build = summary["o1"] = {"bundle": str(o1),
                                     "image": attached.as_dict()}

            def ignore(parent, names):
                relative = pathlib.Path(parent).relative_to(staging)
                if relative == pathlib.Path("home/.claude"):
                    return {"settings.json"} & set(names)
                if relative.parent == pathlib.Path(".") and \
                        relative.name.startswith("codex-"):
                    return {"hooks.json", "config.toml"} & set(names)
                return set()
            for entry in sorted(staging.iterdir()):
                if entry.is_dir() and (entry.name in ("claude", "home")
                                       or entry.name.startswith("codex-")):
                    shutil.copytree(entry, canonical / entry.name,
                                    ignore=ignore)
            (canonical / "data").mkdir()
            shutil.copy2(staging / "data" / "config.json",
                         canonical / "data" / "config.json")
            env = _v2_env(_V2Step("oracle-normalize", working, canonical))
            _checked(runner(_product(checkout, "config", "set",
                                     "update.check.enabled", "false"),
                            env=env, capture_output=True, text=True,
                            timeout=job.remaining()), "config set")
            _checked(runner(_product(checkout, "db", "rebuild", "--db",
                                     "stats", "--json"),
                            env=env, capture_output=True, text=True,
                            timeout=job.remaining()), "db rebuild --db stats")
            _checked(runner(_product(checkout, "cache-sync", "--rebuild",
                                     "--source", "all"),
                            env=env, capture_output=True, text=True,
                            timeout=job.remaining()),
                     "cache-sync --rebuild --source all")
            build["settle"] = _oracle_catchup(checkout, env, out / "o1-settle",
                                              runner, job)
            if build["settle"]["invalid"]:
                raise _V2Refusal(f"O1's settling drain: "
                                 f"{build['settle']['invalid']}")
            targets = _oracle_targets(canonical)
            build["owed"] = owed = _append_owed_input(canonical, targets)
            build["checkpoints"] = _checkpoint_stores(canonical / "data")
            sealed = si.inventory_record(canonical)
            teardown = lifecycle.detach(attached)
            build["detach"] = teardown.as_dict()
            if teardown.problems:
                raise _V2Refusal("O1 detach: " + "; ".join(teardown.problems))
            build["seal"] = si.bundle_seal(o1, content=False)
            job.check()

            def clone(label: str):
                bundle = working / f"oracle-{tree_sha[:12]}-{label}-{stamp}.sparsebundle"
                si.clonefile_bundle(o1, bundle)
                return bundle, lifecycle.attach(bundle)

            def release(bundle, attached_record, record):
                """Detach a case's clone; remove its bundle once clean."""
                td = lifecycle.detach(attached_record)
                record["detach"] = td.as_dict()
                record.setdefault("problems", []).extend(
                    f"detach: {p}" for p in td.problems)
                if not td.problems:
                    shutil.rmtree(bundle)

            # Control: P2 rules, default-mode admission drain.
            case = {"expected": "no replay; the owed complete records "
                                "consumed exactly", "problems": []}
            bundle, attached = clone("control")
            try:
                work = out / "control"
                # #937 F11: the control clone is held to the same P2
                # identity equality the image cases use, and the measured
                # result is recorded; it still drains in default mode.
                case["identity"] = _control_identity(
                    si, attached, canonical, sealed, work / "admission")
                summary["controlIdentity"] = case["identity"]
                case["problems"].extend(
                    f"identity: {p}" for p in case["identity"]["problems"])
                _snapshot_stores(canonical / "data", work / "before")
                case["catchup"] = _oracle_catchup(checkout, env, work, runner,
                                                  job)
                _snapshot_stores(canonical / "data", work / "after")
            finally:
                release(bundle, attached, case)
            control = _store_replay_evidence(work / "before", work / "after")
            case["evidence"] = control
            if control["replayed"]:
                case["problems"].append(f"replay: {control['replayKinds']}")
            case["problems"].extend(_consumption_problems(control, owed))
            if case["catchup"]["invalid"]:
                case["problems"].append(f"catchup: {case['catchup']['invalid']}")
            case["passed"] = not case["problems"]
            write_case("control", case)
            job.check()

            # RED (v1): `_clone_tree` of the canonical tree to another root,
            # the v1 environment, the admission drain.
            case = {"expected": "an observed replay, or catchup INVALID for "
                                "reset, replay or prune (v1 fails)",
                    "problems": []}
            bundle, attached = clone("red")
            arm_root = out / "write-budget-arm"
            try:
                # v1's `_clone_tree`, entry by entry: the volume's own
                # housekeeping is not part of the fixture.
                arm_root.mkdir()
                for entry in sorted(canonical.iterdir()):
                    if entry.name not in si.HOUSEKEEPING:
                        _clone_tree(entry, arm_root / entry.name)
            finally:
                release(bundle, attached, case)
            work = out / "red-v1"
            _snapshot_stores(arm_root / "data", work / "before")
            red_env = _write_budget_env(arm_root)
            red_env["PYTHONDONTWRITEBYTECODE"] = "1"
            case["catchup"] = _oracle_catchup(checkout, red_env, work, runner,
                                              job)
            _snapshot_stores(arm_root / "data", work / "after")
            prefix = str(canonical) + "/"
            red = _store_replay_evidence(
                work / "before", work / "after",
                relocate=lambda p: (str(arm_root) + "/" + p[len(prefix):])
                if p.startswith(prefix) else p)
            case["evidence"] = red
            catchup_problems = " ".join(case["catchup"]["problems"]).lower()
            judged = any(word in catchup_problems
                         for word in ("reset", "replay", "prune"))
            case["observed"] = {"replay": red["replayed"],
                                "catchupJudgedInvalid": judged,
                                "timedOut": "deadline" in str(
                                    case["catchup"]["invalid"] or "")}
            case["v1Failed"] = red["replayed"] or judged
            if not case["v1Failed"]:
                case["problems"].append("v1 showed no replay and catchup did "
                                        "not judge it INVALID")
            case["passed"] = case["v1Failed"]
            write_case("red-v1", case)
            shutil.rmtree(arm_root)
            job.check()

            # GREEN (v2) and the cases that follow it on the same clone.
            case = {"expected": "equals Control, no replay", "problems": []}
            bundle, attached = clone("green")
            green_teardown = {}
            try:
                work = out / "green-v2"
                case["identity"], manifest = _image_admission(
                    si, attached, canonical, sealed, work / "admission")
                if not case["identity"]["passed"]:
                    raise _V2Refusal("GREEN identity equality: " + "; ".join(
                        case["identity"]["problems"][:5]))
                _snapshot_stores(canonical / "data", work / "before")
                case["catchup"] = _oracle_catchup(checkout, env, work, runner,
                                                  job, manifest=manifest)
                _snapshot_stores(canonical / "data", work / "after")
                green = _store_replay_evidence(work / "before", work / "after")
                case["evidence"] = green
                if green["replayed"]:
                    case["problems"].append(f"replay: {green['replayKinds']}")
                if case["catchup"]["invalid"]:
                    case["problems"].append(
                        f"catchup: {case['catchup']['invalid']}")
                if case["catchup"]["inputMode"] != "image":
                    case["problems"].append(
                        f"catchup ran in {case['catchup']['inputMode']} mode")
                if green["consumed"] != control["consumed"]:
                    case["problems"].append("GREEN consumed other rows than "
                                            "Control")
                if _derived_content(out / "control" / "after") != \
                        _derived_content(work / "after"):
                    case["problems"].append("GREEN's post-drain derived rows "
                                            "differ from Control's")
                if _cursor_identities(green) != _cursor_identities(control):
                    case["problems"].append("GREEN's cursors or logical "
                                            "identities differ from Control's")
                case["passed"] = not case["problems"]
                write_case("green-v2", case)
                job.check()

                # Clean verification: a second image-mode drain is empty.
                clean = {
                    "expected": "no cursor or derived-row change",
                    "problems": []}
                work = out / "clean-verification"
                clean["identity"], manifest = _image_admission(
                    si, attached, canonical, si.inventory_record(canonical),
                    work / "admission")
                _snapshot_stores(canonical / "data", work / "before")
                clean["catchup"] = _oracle_catchup(
                    checkout, env, work, runner, job, manifest=manifest)
                _snapshot_stores(canonical / "data", work / "after")
                evidence = clean["evidence"] = _store_replay_evidence(
                    work / "before", work / "after")
                changed = [t for t, rows in evidence["cursors"].items()
                           for row in rows.values()
                           if row["before"] != row["after"]]
                if evidence["replayed"] or changed or any(
                        evidence["consumed"].values()):
                    clean["problems"].append(
                        f"the second drain changed the stores (replays "
                        f"{evidence['replayKinds']}, cursor tables {changed})")
                if clean["catchup"]["invalid"]:
                    clean["problems"].append(
                        f"catchup: {clean['catchup']['invalid']}")
                clean["passed"] = not clean["problems"]
                write_case("clean-verification", clean)
                job.check()

                # Replacement (Codex same size; Claude larger, judged; Claude
                # same size, observed only).
                work = out / "replacements"
                _snapshot_stores(canonical / "data", work / "before")
                stimuli = {
                    "codex": _replace_file(targets["replaceCodex"], grow=False),
                    "claudeLarger": _replace_file(
                        targets["replaceClaudeLarger"], grow=True),
                    "claudeSameSize": _replace_file(
                        targets["replaceClaudeSameSize"], grow=False)}
                catchup = _oracle_catchup(checkout, env, work, runner, job)
                _snapshot_stores(canonical / "data", work / "after")
                evidence = _store_replay_evidence(work / "before",
                                                  work / "after")

                def reset_problems(path, families):
                    problems = []
                    for table in families:
                        row = evidence["cursors"].get(table, {}).get(path) or {}
                        old, new = row.get("before") or {}, row.get("after") or {}
                        fresh = any(k in old and old.get(k) != new.get(k)
                                    for k in ("inode", "source_incarnation_id"))
                        if not fresh:
                            problems.append(f"{table}: no new incarnation "
                                            f"for {path}")
                        if new.get("last_byte_offset") != os.stat(path).st_size:
                            problems.append(f"{table}: {path} not re-read to "
                                            f"its end ({new.get('last_byte_offset')})")
                    return problems
                codex_case = {
                    "expected": "codex_session_files and "
                                "codex_conversation_source_files reset the "
                                "path: a new incarnation, re-read from 0",
                    "stimulus": stimuli["codex"], "catchup": catchup,
                    "problems": reset_problems(
                        stimuli["codex"]["path"],
                        ("codex_session_files",
                         "codex_conversation_source_files"))}
                codex_case["evidence"] = evidence
                same = stimuli["claudeSameSize"]["path"]
                expected_nd, nd_problems = _expected_not_drained(catchup, same)
                codex_case["expectedNotDrained"] = expected_nd
                codex_case["problems"].extend(nd_problems)
                codex_case["passed"] = not codex_case["problems"]
                write_case("replacement-codex", codex_case)
                claude_case = {
                    "expected": "conversation_source_files mints a new "
                                "source_incarnation_id and re-reads from 0",
                    "stimulus": stimuli["claudeLarger"],
                    "problems": reset_problems(
                        stimuli["claudeLarger"]["path"],
                        ("conversation_source_files",)),
                    "sameSizeObservedOnly": {
                        "stimulus": stimuli["claudeSameSize"],
                        "cursors": {t: evidence["cursors"].get(t, {}).get(same)
                                    for t in ("session_files",
                                              "conversation_source_files")},
                        "note": "neither tree detects a same-size Claude "
                                "replacement (spec §6.2); recorded, not "
                                "judged"},
                    "catchup": catchup, "evidence": evidence,
                    "expectedNotDrained": expected_nd}
                claude_case["problems"].extend(nd_problems)
                claude_case["passed"] = not claude_case["problems"]
                write_case("replacement-claude", claude_case)
                job.check()

                # Append and discovery through the real arm path.
                append = {"expected": "both appends ingested into every "
                                      "relevant family; the new rollout gets "
                                      "fresh cursors", "problems": []}
                work = out / "append-discovery"
                _snapshot_stores(canonical / "data", work / "before")
                appended = {
                    provider: str(_append_provider_event(
                        canonical, provider, f"oracle-{provider}"))
                    for provider in ("claude", "codex")}
                discovered = _new_rollout(canonical,
                                          _codex_identity_paths(canonical)[0])
                append["stimulus"] = {"appended": appended,
                                      "newRollout": discovered}
                append["catchup"] = _oracle_catchup(checkout, env, work,
                                                    runner, job)
                _snapshot_stores(canonical / "data", work / "after")
                evidence = append["evidence"] = _store_replay_evidence(
                    work / "before", work / "after")
                for provider, path in appended.items():
                    for cursor_table, derived_table in \
                            _ORACLE_PROVIDER_FAMILIES[provider]:
                        row = evidence["cursors"].get(cursor_table, {}).get(
                            path) or {}
                        if (row.get("after") or {}).get("last_byte_offset") \
                                != os.stat(path).st_size:
                            append["problems"].append(
                                f"{cursor_table}: the {provider} append to "
                                f"{path} was not ingested")
                        if derived_table and not evidence["consumed"].get(
                                derived_table, {}).get(path):
                            append["problems"].append(
                                f"{derived_table}: no row for the {provider} "
                                "append")
                for table in ("codex_session_files",
                              "codex_conversation_source_files"):
                    row = evidence["cursors"].get(table, {}).get(
                        discovered["path"]) or {}
                    if row.get("before") is not None or (
                            row.get("after") or {}).get("last_byte_offset") \
                            != discovered["size"]:
                        append["problems"].append(
                            f"{table}: the new rollout has no fresh, complete "
                            "cursor")
                expected_nd, nd_problems = _expected_not_drained(
                    append["catchup"], same)
                append["expectedNotDrained"] = expected_nd
                append["problems"].extend(nd_problems)
                append["passed"] = not append["problems"]
                write_case("append-discovery", append)
            finally:
                # The GREEN clone serves every case after it; its teardown
                # is recorded on the summary.
                release(bundle, attached, green_teardown)
                summary["greenTeardown"] = green_teardown
                summary["problems"].extend(green_teardown["problems"])
    except si.ImageInterrupted as exc:
        summary["problems"].append(f"interrupted: {exc}")
    except (si.ImageRefusal, _V2Refusal, *_V2_ERRORS) as exc:
        summary["problems"].append(_refusal_text(exc))
    summary.update(job.records)
    teardown = summary.get("teardown") or {}
    summary["problems"].extend(f"teardown: {p}"
                               for p in teardown.get("problems") or [])
    summary["problems"].extend(_stop_problems(job))
    missing = [name for name in ORACLE_CASES if name not in cases]
    summary["problems"].extend(f"{name}: not run" for name in missing)
    summary["problems"].extend(
        f"{name}: " + "; ".join(case["problems"][:3])
        for name, case in cases.items() if not case.get("passed"))
    if not summary["problems"] and o1.is_dir():
        shutil.rmtree(o1)
        summary["o1Removed"] = True
    summary["finishedAt"] = _utc_now()
    summary["redFailed"] = bool((cases.get("red-v1") or {}).get("passed"))
    summary["passed"] = not summary["problems"]
    _write_new_json(out / "oracle.json", summary)
    return summary


# -- #888 S1 §4.6, §4.9: the paired preflight, strict reuse and verdicts ------

def _resolve_commit(ref) -> str:
    """The full commit id `ref` names in this repository, or "" when it
    names none."""
    if not isinstance(ref, str) or not ref:
        return ""
    try:
        return subprocess.run(
            ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
            cwd=REPO, capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        return ""


def _work_root_of(args, fixture_receipt: dict) -> pathlib.Path:
    """The work root whose `jobs/` holds the evidence's job records:
    `--work-root`, else the F44 receipt's own job binding."""
    root = getattr(args, "work_root", None) or (
        (fixture_receipt.get("job") or {}).get("workRoot")
        if isinstance(fixture_receipt.get("job"), dict) else None)
    if not root:
        raise ValueError("no work root names the evidence's job records "
                         "(--work-root), so eligibility cannot be shown")
    return pathlib.Path(root).expanduser().resolve()


def _paired_preflight(args, candidate_sha: str) -> dict:
    """#888 S1 §4.9's preflight, before any arm runs: the F44 receipt
    (recomputed fingerprint and content digest, eligibility), the producer
    record (§4.6 steps 1-4), and the manifest with every raw artifact it
    digests, all against the candidate SHA, `fullSizeCertification`
    (unless --rehearsal), F44's fingerprint and this host. Returns the
    binding the arms and the final evaluation use; any problem raises."""
    rehearsal = bool(getattr(args, "rehearsal", False))
    f44, f44_sha = _load_fixture_receipt(args.fixture_receipt,
                                         args.fixture_copy, rehearsal=rehearsal)
    work_root = _work_root_of(args, f44)
    producer = _load_producer_record(
        args.producer_record, manifest_path=args.evidence,
        fixture_receipt_sha256=f44_sha, candidate_sha=candidate_sha,
        work_root=work_root, rehearsal=rehearsal)
    p0 = _strict_json(pathlib.Path(
        producer["record"]["p0"]["path"]).read_bytes())
    r0 = f44.get("r0")
    for label, reference in (("the F44 receipt's R0", r0),
                             ("the producer's P0", p0)):
        if not isinstance(reference, dict) or not isinstance(
                reference.get("providers"), dict):
            raise ValueError(f"{label} is missing or malformed")
    fingerprint = (f44.get("fixture") or {}).get("fingerprint")
    manifest = _merge_gate_evidence(
        {"fixtureSourceFingerprint": fingerprint,
         "measurementHost": socket.gethostname()},
        _strict_json(pathlib.Path(args.evidence).read_bytes()), candidate_sha,
        pathlib.Path(args.evidence).expanduser().resolve().parent)
    if manifest.get("pipelineMode") != "fullSizeCertification" and not rehearsal:
        raise ValueError(f"the manifest is a {manifest.get('pipelineMode')} "
                         "manifest; only a --rehearsal run accepts it")
    return {
        "fixtureReceipt": {"path": str(pathlib.Path(
            args.fixture_receipt).expanduser().resolve()), "sha256": f44_sha},
        "producerRecord": {"path": producer["path"],
                           "sha256": producer["sha256"]},
        "workRoot": str(work_root), "fingerprint": fingerprint,
        "r0": r0, "p0": p0,
    }


def _final_binding_problems(args, binding: dict, candidate_sha: str) -> "list[str]":
    """§4.6 step 5 and §4.9: the preflight's validation again at final
    evaluation, against the digests the preflight bound. INVALID problems."""
    problems = []
    rehearsal = bool(getattr(args, "rehearsal", False))
    try:
        _f44, f44_sha = _load_fixture_receipt(
            args.fixture_receipt, args.fixture_copy, rehearsal=rehearsal)
        if f44_sha != binding["fixtureReceipt"]["sha256"]:
            problems.append("the F44 receipt changed since the preflight")
    except (OSError, ValueError) as exc:
        problems.append(f"final evaluation: the F44 receipt: {exc}")
    try:
        _load_producer_record(
            args.producer_record, manifest_path=args.evidence,
            fixture_receipt_sha256=binding["fixtureReceipt"]["sha256"],
            candidate_sha=candidate_sha, work_root=binding["workRoot"],
            rehearsal=rehearsal,
            expect_sha256=binding["producerRecord"]["sha256"])
    except (OSError, ValueError) as exc:
        problems.append(f"final evaluation: {exc}")
    return problems


#: The persisted settings a strict `--compare` matches (§4.9).
_COMPARE_SETTINGS = (("durationSeconds", "duration_seconds"),
                     ("syncInterval", "sync_interval"),
                     ("quietSeconds", "quiet_seconds"),
                     ("sampleSeconds", "sample_seconds"))


def _load_compare_receipt(path: pathlib.Path, args) -> dict:
    """#888 S1 §4.9's strict `--compare`: the before receipt at `path`,
    loaded with `_strict_json`, must be the pre-epic baseline's paired before
    arm with this run's persisted settings, complete raw samples, this
    fixture and host, its `armCpu` and (on a production copy) its
    `pairedQuiet` recomputed, never trusted. With `--fixture-receipt`
    (`args.fixture_receipt_binding`) it must also bind the same F44 receipt,
    match R0 and be eligible under its job record. Returns
    `{"path", "sha256", "receipt"}`; any problem raises ValueError."""
    path = pathlib.Path(path).expanduser().resolve()
    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    try:
        receipt = _strict_json(raw)
    except ValueError as exc:
        raise ValueError(f"--compare receipt {path} is not strict JSON: "
                         f"{exc}") from None
    problems = []
    if _resolve_commit(receipt.get("checkoutRef")) != PRE_EPIC_BASELINE:
        problems.append(f"its checkoutRef {receipt.get('checkoutRef')!r} is "
                        f"not the pre-epic baseline {PRE_EPIC_BASELINE}")
    if receipt.get("role") != "pairedBefore":
        problems.append(f"it is a {receipt.get('role')!r} receipt, not a "
                        "paired before arm")
    # §4.1: like a non-certifying F44 receipt, only a --rehearsal run accepts
    # a before receipt that is not `certifying: true` (an absent key included).
    if receipt.get("certifying") is not True and not getattr(
            args, "rehearsal", False):
        problems.append("it is a non-certifying (rehearsal) before receipt; "
                        "only a --rehearsal run accepts it")
    for key, attr in _COMPARE_SETTINGS:
        value, want = receipt.get(key), getattr(args, attr, None)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or want is None or float(value) != float(want)):
            problems.append(f"its {key} {value!r} is not this run's {want!r}")
    samples = receipt.get("samples")
    if not isinstance(samples, list) or len(samples) < 4 or not all(
            isinstance(row, dict) and all(
                not isinstance(row.get(field), bool)
                and _finite_nonnegative(row.get(field))
                for field in ("elapsedSeconds", "rssBytes", "cpuPercent"))
            for row in samples):
        problems.append("its raw samples are incomplete")
    problems.extend(_arm_cpu_problems(receipt, "--compare baseline arm"))
    if receipt.get("measurementHost") != socket.gethostname():
        problems.append(f"it was measured on {receipt.get('measurementHost')!r}, "
                        "not this host")
    copy = getattr(args, "fixture_copy", None)
    if copy is not None and receipt.get("fixtureSourceFingerprint") != \
            _fixture_source_fingerprint(copy):
        problems.append("its fixture fingerprint is not --fixture-copy's")
    binding = getattr(args, "fixture_receipt_binding", None)
    if binding is not None or receipt.get("fixtureSourceFingerprint"):
        problems.extend(_paired_quiet_problems(
            receipt, None if binding is None else binding["r0"]))
        problems.extend(_stats_rebuild_problems(receipt.get("statsRebuild")))
    if binding is not None:
        if receipt.get("fixtureReceiptSha256") != \
                binding["fixtureReceipt"]["sha256"]:
            problems.append("it binds a different F44 receipt")
        job_id = receipt.get("jobId")
        if not isinstance(job_id, str):
            problems.append("it names no job record, so its eligibility "
                            "cannot be shown")
        else:
            problems.extend(_eligibility_problems(
                binding["workRoot"], job_id=job_id, artifact_sha256=sha))
    if problems:
        raise ValueError(f"--compare receipt {path} refused: "
                         + "; ".join(problems))
    return {"path": str(path), "sha256": sha, "receipt": receipt}


def _run_certifies(args) -> bool:
    """#888 S1 §4.1: a run given `--rehearsal` marks its outputs
    non-certifying."""
    return not getattr(args, "rehearsal", False)


def _paired_output_paths(args) -> "tuple[pathlib.Path | None, pathlib.Path | None]":
    """The final receipt and, on the `--baseline-ref` route, the before
    receipt `<output stem>.before.json` (§4.9)."""
    if args.output is None:
        return None, None
    output = pathlib.Path(args.output).expanduser().absolute()
    before = (output.with_name(output.stem + ".before.json")
              if args.baseline_ref else None)
    return output, before


def _write_receipt(args, job, path: "pathlib.Path | None", document: dict,
                   rendered: str) -> "str | None":
    """Create a receipt exclusively (§4.10) and bind it into the job."""
    if path is None:
        return None
    sha = _create_exclusive(path, rendered.encode())
    if job is not None:
        job.record_output(path, sha)
    return sha


def _finish_receipt(args, job, receipt: dict, *, fail, invalid,
                    output: "pathlib.Path | None",
                    non_certifying=()) -> "tuple[int, str | None]":
    """Record the verdict (§4.14), write the receipt exclusively and print
    it; the verdict's exit code and the receipt's sha256. A `--rehearsal`
    run's receipt is `certifying: false` (§4.1), and the problems that only
    certification would make `invalid` are recorded, ungraded, as
    `nonCertifyingProblems`."""
    verdict, code = _receipt_verdict(fail=fail, invalid=invalid)
    receipt["certifying"] = _run_certifies(args)
    receipt["failProblems"] = list(fail)
    receipt["invalidProblems"] = list(invalid)
    receipt["nonCertifyingProblems"] = list(non_certifying)
    receipt["verdict"] = verdict
    rendered = json.dumps(
        _summary(receipt) if args.summary_only and "samples" not in receipt
        else receipt, indent=2, sort_keys=True) + "\n"
    sha = _write_receipt(args, job, output, receipt, rendered)
    if args.summary_only:
        print(json.dumps(_summary(receipt), indent=2, sort_keys=True))
    else:
        print(rendered, end="")
    return code, sha


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",
                        help="new isolated measurement root (never a live store)")
    checkout = parser.add_mutually_exclusive_group()
    checkout.add_argument(
        "--checkout", help="checkout whose bin/cctally the harness launches")
    checkout.add_argument(
        "--checkout-ref",
        help="committed git ref to materialize as a read-only baseline checkout")
    parser.add_argument(
        "--baseline-ref",
        help="run this committed ref first, then gate the current checkout against it")
    parser.add_argument(
        "--candidate-sha",
        help="full commit ID of the materialized candidate tree")
    parser.add_argument("--scale", choices=("small", "large"))
    parser.add_argument(
        "--fixture-copy", type=pathlib.Path,
        help="operator-prepared isolated production-shaped root to clone per arm")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--duration-seconds", type=float, default=600)
    parser.add_argument("--quiet-seconds", type=float, default=180)
    parser.add_argument("--sample-seconds", type=float, default=5)
    parser.add_argument("--sync-interval", type=float, default=5)
    parser.add_argument(
        "--fixture-image", type=pathlib.Path,
        help="#937 preparation v2: the tree's sealed P1 bundle "
             "(--write-budget-leg, --capture-baseline-reference)")
    parser.add_argument(
        "--image-receipt", type=pathlib.Path,
        help="#937 preparation v2: the P1 receipt of --fixture-image")
    parser.add_argument(
        "--canonical-root", type=pathlib.Path,
        help="#937 preparation v2: where images attach (default: the fixture "
             "marker's root for P0, the receipt's root thereafter)")
    parser.add_argument("--output", type=pathlib.Path)
    parser.add_argument("--compare", type=pathlib.Path)
    parser.add_argument(
        "--fixture-receipt", type=pathlib.Path,
        help="#888 S1: the F44 receipt the paired and --compare arms bind")
    parser.add_argument(
        "--producer-record", type=pathlib.Path,
        help="#888 S1 §4.6: the producer record binding --evidence and P0")
    parser.add_argument(
        "--evidence", type=pathlib.Path,
        help="same-SHA adversarial regime, upgrade and frontier evidence JSON")
    parser.add_argument(
        "--produce-evidence", action="store_true",
        help="execute and emit the required raw evidence bundle")
    parser.add_argument(
        "--small-pipeline", action="store_true",
        help="exercise both evidence tiers on small fixtures; never certifies full size")
    parser.add_argument(
        "--execute-regime", choices=REQUIRED_REGIMES,
        help=argparse.SUPPRESS)
    parser.add_argument(
        "--reuse-prepared-root", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--diagnostic-output", type=pathlib.Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--measurement-output", type=pathlib.Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--regime-tier", choices=("full", "small"),
        help="#888 S1 §4.9: the tier of the prepared clone an "
             "--execute-regime child measures (set by the producer)")
    parser.add_argument("--summary-only", action="store_true")
    parser.add_argument(
        "--protocol-proof", choices=PROTOCOL_PROOFS,
        help="#862 §9.1: prove one protocol on a new small fixture under "
             "--root (writes --root/proof.json); exit 0 verified, 1 rejected")
    parser.add_argument(
        "--early-viewer-diagnostic", action="store_true",
        help="#862 review F9 diagnostic: open the Claude conversation viewer "
             "before its transcript exists on a new small fixture under --root "
             "and report what it displays (writes --root/early-viewer.json)")
    parser.add_argument(
        "--diagnostic-seconds", type=float, default=90.0,
        help="with --early-viewer-diagnostic: the append window")
    parser.add_argument(
        "--tui-leg", metavar="CORPUS_ROOT",
        help="#862 §9.1: run the real-TUI protocol on a clone (under --root) "
             "of an existing corpus root such as the #786 current-size corpus; "
             "writes --root/tui-leg.json; exit 0 verified, 1 rejected")
    parser.add_argument(
        "--tui-settle-seconds", type=float, default=TUI_SETTLE_SECONDS,
        help="with --tui-leg: how long each step may take to show its cells "
             "(setup, not a measured bound; a full-size cold start needs more)")
    parser.add_argument(
        "--unfinished-control", action="store_true",
        help="with --protocol-proof: run the deliberately unfinished control, "
             "which the validator must reject")
    parser.add_argument(
        "--write-budget-leg", action="store_true",
        help="#901 §6.4: run the full-size write-budget leg on --fixture-copy")
    parser.add_argument(
        "--write-budget-arms", default=",".join(WRITE_BUDGET_ARMS),
        help="comma-separated subset of idle,append,backlog (all by default)")
    parser.add_argument(
        "--baseline-reference", type=pathlib.Path,
        help="#901 Q18: the qualified 56e66f07a reference the leg's append "
             "and backlog full builds are gated against (<= 1.2 x)")
    parser.add_argument(
        "--capture-baseline-reference", action="store_true",
        help="#901 Q18: with --write-budget-leg, measure the 56e66f07a "
             "append and backlog reference once on this host and fixture "
             "and write it to --output, a new file inside --root")
    parser.add_argument("--gate", action="store_true")
    parser.add_argument(
        "--prepare-fixture-image", action="store_true",
        help="#937 P0: extract the fixture's pax tar stream (stdin) into an "
             "image at the canonical root, normalize, compare and seal, "
             "sealing checkpoints after the extraction and the rebuild; "
             "writes --output (W/p0-receipt.json)")
    parser.add_argument(
        "--source-fingerprint",
        help="#937 P0: the source host's read-only metadata fingerprint")
    parser.add_argument(
        "--source-digest",
        help="#937 P0: the source host's two-sided content digest "
             "(soak_image.py digest)")
    parser.add_argument(
        "--extract-only", action="store_true",
        help="#937 P0: stop after the sealed `extracted` checkpoint; --output "
             "names the checkpoint JSON")
    parser.add_argument(
        "--resume-from", type=pathlib.Path,
        help="#937 P0: continue from this checkpoint JSON's verified clone "
             "instead of stdin (the pre-pass values come from it)")
    parser.add_argument(
        "--prepare-tree-image", action="store_true",
        help="#937 P1: one tree's settled image from --p0-receipt; writes "
             "--output (W/p1-<sha>-receipt.json)")
    parser.add_argument("--p0-receipt", type=pathlib.Path,
                        help="#937 P1: the P0 receipt")
    parser.add_argument("--tree", help="#937 P1 and the oracle: the tree")
    parser.add_argument(
        "--relocation-oracle", action="store_true",
        help="#937 §6.2: the two-tree relocation oracle for --tree")
    parser.add_argument(
        "--warm-retention", action="store_true",
        help="#1136 §13.13: run the candidate dashboard on a clone of "
             "--fixture-copy with retention due and funded for "
             "--duration-seconds after warm admission; writes "
             "--warm-retention-out")
    parser.add_argument(
        "--warm-retention-out", type=pathlib.Path,
        help="with --warm-retention: the receipt "
             f"({WARM_RETENTION_SCHEMA}), a new file")
    parser.add_argument(
        "--in-place", action="store_true",
        help="with --warm-retention: run on --fixture-copy itself, a "
             "disposable store whose normalization marker names exactly its "
             "own path (the image attached at the canonical root), after "
             "the candidate's foreground stats rebuild; --root holds only "
             "the arm's evidence and must not lie inside the fixture")
    parser.add_argument(
        "--prepare-pre-epic-fixture", action="store_true",
        help="#888 S1 §4.1: build the pre-epic-headed fixture F44 at --output "
             "from --fixture-copy and write its receipt at --receipt")
    parser.add_argument(
        "--source-checkpoint", type=pathlib.Path,
        help="#888 S1: #937's P0 extracted checkpoint of --fixture-copy's "
             "bundle")
    parser.add_argument(
        "--receipt", type=pathlib.Path,
        help="#888 S1: the F44 provenance receipt, a new file")
    parser.add_argument(
        "--expect-projection", type=_parse_expect_projection,
        help="#888 S1: the exact removed-value histogram, e.g. 0=134,1=1")
    parser.add_argument(
        "--rehearsal", action="store_true",
        help="#888 S1: a non-certifying run (synthetic source allowed, no "
             "production size minimum)")
    parser.add_argument(
        "--job-deadline", type=_parse_job_deadline,
        help="#888 S1 §4.11: UTC ISO time by which the job's teardown ends")
    parser.add_argument(
        "--job-min-seconds", type=float,
        help="#888 S1 §4.11: the step estimate plus the 600 s teardown "
             "allowance; the job refuses a shorter window")
    parser.add_argument(
        "--work-root", type=pathlib.Path,
        help="#888 S1: the work root W holding W/jobs/ and W/tmp/<step>/; "
             "a job's outputs lie under it")
    args = parser.parse_args(argv)
    if (args.job_deadline is None) != (args.work_root is None) and not (
            args.prepare_pre_epic_fixture and args.job_deadline is None):
        parser.error("--job-deadline and --work-root go together")
    if args.job_min_seconds is not None and args.job_deadline is None:
        parser.error("--job-min-seconds needs --job-deadline")
    if args.prepare_pre_epic_fixture:
        given = [flag for flag, value in (
            ("--root", args.root), ("--baseline-ref", args.baseline_ref),
            ("--scale", args.scale)) if value is not None]
        if given:
            parser.error("--prepare-pre-epic-fixture refuses "
                         + ", ".join(given))
        missing = [flag for flag, value in (
            ("--fixture-copy", args.fixture_copy), ("--output", args.output),
            ("--receipt", args.receipt), ("--work-root", args.work_root),
            ("--expect-projection", args.expect_projection)) if value is None]
        if missing:
            parser.error("--prepare-pre-epic-fixture needs "
                         + ", ".join(missing))
        try:
            receipt_path = _prepare_pre_epic_fixture(args)
        except (OSError, RuntimeError, ValueError, sqlite3.Error,
                subprocess.SubprocessError) as exc:
            print(json.dumps({"kind": PRE_EPIC_FIXTURE_KIND,
                              "status": "failed", "error": str(exc)},
                             sort_keys=True))
            return 2
        print(json.dumps({"kind": PRE_EPIC_FIXTURE_KIND, "status": "ok",
                          "output": str(args.output),
                          "receipt": str(receipt_path)},
                         indent=2, sort_keys=True))
        return 0
    for flag, value in (("--source-checkpoint", args.source_checkpoint),
                        ("--receipt", args.receipt),
                        ("--expect-projection", args.expect_projection)):
        if value is not None:
            parser.error(f"{flag} applies only to --prepare-pre-epic-fixture")
    if args.root is None:
        parser.error("the following arguments are required: --root")
    if args.scale is None:
        args.scale = "large"
    if args.in_place and not args.warm_retention:
        parser.error("--in-place applies only to --warm-retention")
    if args.warm_retention or args.warm_retention_out:
        if not (args.warm_retention and args.warm_retention_out
                and args.fixture_copy):
            parser.error("--warm-retention needs --warm-retention-out and "
                         "--fixture-copy")
        if args.duration_seconds < 20:
            parser.error("duration must be >=20 seconds")
        try:
            report = run_warm_retention_arm(args)
        except (OSError, RuntimeError, ValueError, sqlite3.Error,
                subprocess.SubprocessError) as exc:
            print(json.dumps({"schema": WARM_RETENTION_SCHEMA,
                              "status": "failed", "error": str(exc)},
                             sort_keys=True))
            return 2
        _write_new_json(args.warm_retention_out, report)
        print(json.dumps({"schema": WARM_RETENTION_SCHEMA,
                          "output": str(args.warm_retention_out),
                          **report["summary"],
                          "exclusionEvictions": report["exclusionEvictions"],
                          "receiptsComplete": report["receipts"]["complete"]},
                         indent=2, sort_keys=True, default=str))
        return 0
    v2_modes = [flag for flag, on in (
        ("--prepare-fixture-image", args.prepare_fixture_image),
        ("--prepare-tree-image", args.prepare_tree_image),
        ("--relocation-oracle", args.relocation_oracle)) if on]
    if (args.extract_only or args.resume_from) and \
            not args.prepare_fixture_image:
        parser.error("--extract-only and --resume-from apply only to "
                     "--prepare-fixture-image")
    if v2_modes:
        if len(v2_modes) > 1 or args.write_budget_leg:
            parser.error("choose one of --prepare-fixture-image, "
                         "--prepare-tree-image, --relocation-oracle and "
                         "--write-budget-leg")
        if args.fixture_copy:
            parser.error(f"{v2_modes[0]} is preparation v2 and refuses "
                         "--fixture-copy; the fixture arrives as P0's stdin "
                         "stream and each tree's P1 image")
        p0_inputs = ("output",) if args.resume_from else (
            "output", "source_fingerprint", "source_digest")
        need = {"--prepare-fixture-image": p0_inputs,
                "--prepare-tree-image": ("output", "p0_receipt", "tree"),
                "--relocation-oracle": ("tree",)}[v2_modes[0]]
        if args.resume_from and (args.extract_only or args.source_fingerprint
                                 or args.source_digest):
            parser.error("--resume-from continues from a checkpoint and takes "
                         "the pre-pass values from it; drop --extract-only, "
                         "--source-fingerprint and --source-digest")
        missing = ["--" + name.replace("_", "-") for name in need
                   if not getattr(args, name)]
        if missing:
            parser.error(f"{v2_modes[0]} requires {', '.join(missing)}")
        flow = {"--prepare-fixture-image": prepare_fixture_image,
                "--prepare-tree-image": prepare_tree_image,
                "--relocation-oracle": run_relocation_oracle}[v2_modes[0]]
        try:
            result = flow(args)
        except (OSError, RuntimeError, ValueError, sqlite3.Error,
                subprocess.SubprocessError) as exc:
            print(json.dumps({"schemaVersion": 1, "status": "failed",
                              "mode": v2_modes[0], "error": str(exc)},
                             sort_keys=True))
            return 2
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0 if result.get("passed") else 2
    if args.unfinished_control and not args.protocol_proof:
        parser.error("--unfinished-control applies only to --protocol-proof")
    if args.early_viewer_diagnostic:
        try:
            result = run_early_viewer_diagnostic(args)
        except (OSError, RuntimeError, ValueError, sqlite3.Error,
                subprocess.SubprocessError) as exc:
            print(json.dumps({"schemaVersion": 1, "kind": "earlyViewerDiagnostic",
                              "status": "failed", "error": str(exc)},
                             sort_keys=True))
            return 2
        summary = {key: result[key] for key in (
            "checkout", "providers", "reproduced", "viewerOpened",
            "valid", "passed", "problems", "gate", "references")}
        summary["viewers"] = {name: {
            "outcome": viewer.get("outcome"),
            "finalMessages": len(viewer.get("finalMessages") or ()),
            "finalMissing": viewer.get("finalMissing"),
            "readerArrivals": len(viewer.get("readerArrivals") or ()),
            "walkRepair": viewer.get("walkRepair"),
            "documentStable": viewer.get("documentStable"),
            "routeChanges": viewer.get("routeChanges"),
            "screenshot": viewer.get("screenshot")}
            for name, viewer in (result.get("viewers") or {}).items()}
        print(json.dumps(summary, indent=2, sort_keys=True, default=str))
        return 0
    if args.tui_leg:
        try:
            result = run_tui_leg(args)
        except (OSError, RuntimeError, ValueError, sqlite3.Error,
                subprocess.SubprocessError) as exc:
            print(json.dumps({"schemaVersion": 1, "kind": "tuiLeg",
                              "status": "failed", "error": str(exc)},
                             sort_keys=True))
            return 2
        print(json.dumps({key: result[key] for key in (
            "verified", "problems", "durationSeconds", "cloneRoot")},
            indent=2, sort_keys=True, default=str))
        return 0 if result["verified"] else 1
    if args.protocol_proof:
        try:
            result = run_protocol_proof(args)
        except (OSError, RuntimeError, ValueError, sqlite3.Error,
                subprocess.SubprocessError) as exc:
            print(json.dumps({"schemaVersion": 1, "kind": "protocolProof",
                              "protocol": args.protocol_proof,
                              "status": "failed", "error": str(exc)},
                             sort_keys=True))
            return 2
        summary = {key: result[key] for key in (
            "protocol", "unfinishedControl", "verified", "problems",
            "durationSeconds")}
        receipt = result["receipt"]
        summary["summary"] = receipt.get("summary") if isinstance(receipt, dict) else None
        print(json.dumps(summary, indent=2, sort_keys=True, default=str))
        return 0 if result["verified"] else 1
    if args.small_pipeline and not args.produce_evidence:
        parser.error("--small-pipeline requires --produce-evidence")
    if args.duration_seconds < 20 or args.sample_seconds <= 0:
        parser.error("duration must be >=20 seconds and sample interval >0")
    if args.capture_baseline_reference and not args.write_budget_leg:
        parser.error("--capture-baseline-reference requires --write-budget-leg")
    if args.write_budget_leg:
        if args.fixture_copy:
            parser.error("--write-budget-leg uses preparation v2 and refuses "
                         "--fixture-copy; pass --fixture-image <the tree's P1 "
                         "bundle> --image-receipt <its P1 receipt>")
        if not (args.fixture_image and args.image_receipt):
            parser.error("--write-budget-leg requires --fixture-image and "
                         "--image-receipt (preparation v2)")
        if args.capture_baseline_reference:
            if not args.output:
                parser.error("--capture-baseline-reference requires --output "
                             "(the reference file, inside --root)")
            if args.checkout or args.checkout_ref or args.baseline_reference:
                parser.error("--capture-baseline-reference always measures "
                             f"{WRITE_BUDGET_BASELINE_SHA}; drop --checkout, "
                             "--checkout-ref and --baseline-reference")
        sha = args.candidate_sha or subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True,
            text=True, check=True).stdout.strip()
        if args.capture_baseline_reference:
            try:
                reference, code = capture_write_budget_reference(args, sha)
            except (OSError, RuntimeError, ValueError, sqlite3.Error,
                    subprocess.SubprocessError) as exc:
                print(json.dumps({"schemaVersion": 1,
                                  "kind": WRITE_BUDGET_REFERENCE_KIND,
                                  "status": "failed", "error": str(exc)},
                                 sort_keys=True))
                return 2
            print(json.dumps({
                "schemaVersion": 1, "kind": WRITE_BUDGET_REFERENCE_KIND,
                "status": reference.get("status") or (
                    "complete" if reference.get("valid") else "invalid"),
                "output": str(args.output), "problems": reference["problems"],
                "arms": {name: {key: (arm.get("fullBuild") or {}).get(key)
                                for key in ("n", "p50Ms", "p95Ms")}
                         for name, arm in (reference.get("arms") or {}).items()},
            }, indent=2, sort_keys=True))
            return code
        try:
            leg = run_write_budget_leg(args, sha)
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            print(json.dumps({"schemaVersion": 1, "kind": "writeBudgetLeg",
                              "status": "failed", "error": str(exc)},
                             sort_keys=True))
            return 2
        rendered = json.dumps(leg, indent=2, sort_keys=True, default=str) + "\n"
        if args.output:
            args.output.write_text(rendered)
        print(rendered, end="")
        if leg["invalid"]:
            return 2
        return 1 if args.gate and leg["problems"] else 0
    if args.execute_regime:
        try:
            metrics = _execute_regime(args, args.execute_regime)
        except RegimeRejected as exc:
            print(json.dumps({"error": str(exc)}, sort_keys=True), file=sys.stderr)
            print(json.dumps({"schemaVersion": 1, "rejected": True,
                              "error": str(exc), "metrics": exc.metrics},
                             sort_keys=True, allow_nan=False))
            return 2
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            print(json.dumps({"error": str(exc)}, sort_keys=True), file=sys.stderr)
            return 2
        rendered = json.dumps(metrics, sort_keys=True, allow_nan=False)
        if args.measurement_output is not None:
            # #888 S1 §4.9: the parent reads this file, never the stdout
            # tail its execution receipt truncates.
            try:
                _create_exclusive(args.measurement_output,
                                  (rendered + "\n").encode())
            except OSError as exc:
                print(json.dumps({"error": str(exc)}, sort_keys=True),
                      file=sys.stderr)
                return 2
        print(rendered)
        return 0

    # #888 S1 §4.9: one route per run, and the binding inputs' modes.
    if args.baseline_ref and args.compare:
        parser.error("--baseline-ref and --compare are mutually exclusive")
    # The producer names `--baseline-ref` too (its upgrade probes'
    # baseline); it is not a paired invocation.
    paired = (bool(args.baseline_ref or args.compare)
              and not args.produce_evidence)
    if args.producer_record is not None and not paired:
        parser.error("--producer-record applies only to the paired and "
                     "--compare paths")
    if args.fixture_receipt is not None and not (
            paired or args.produce_evidence):
        parser.error("--fixture-receipt applies only to the paired, --compare "
                     "and --produce-evidence paths")
    if paired and args.fixture_copy is not None and args.fixture_receipt is None:
        # §4.6: every receipt S1 writes binds the F44 receipt; without it the
        # binding preflight would never run.
        parser.error("--fixture-copy on a paired or --compare path needs "
                     "--fixture-receipt (the F44 receipt it binds)")
    if args.fixture_receipt is not None and paired:
        missing = [flag for flag, value in (
            ("--fixture-copy", args.fixture_copy),
            ("--producer-record", args.producer_record),
            ("--evidence", args.evidence), ("--output", args.output))
            if value is None]
        if missing:
            parser.error("--fixture-receipt on a paired path needs "
                         + ", ".join(missing))
    baseline_ref = args.baseline_ref
    compare_problem = None
    if args.compare:
        try:
            baseline_ref = _strict_json(
                args.compare.read_bytes()).get("checkoutRef")
        except (OSError, ValueError) as exc:
            compare_problem = f"--compare receipt is unreadable: {exc}"
    candidate_sha = args.candidate_sha or subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True,
        text=True, check=True,
    ).stdout.strip()
    if args.produce_evidence:
        problems = []
        if args.checkout_ref or (
            args.checkout and pathlib.Path(args.checkout).resolve() != REPO
        ):
            problems.append("candidate checkout is not the committed current tree")
        if not args.candidate_sha:
            problems.append("--candidate-sha is required for exact-tree evidence")
        else:
            identity_problem = _candidate_tree_identity_problem(
                REPO, candidate_sha)
            if identity_problem:
                problems.append(identity_problem)
        if _resolve_commit(args.baseline_ref) != PRE_EPIC_BASELINE:
            problems.append(
                f"baseline {args.baseline_ref} is not true pre-epic "
                f"{PRE_EPIC_BASELINE}")
        if problems:
            print(json.dumps({
                "schemaVersion": 1, "status": "refused",
                "candidateSha": candidate_sha, "problems": problems,
            }, indent=2, sort_keys=True))
            return 2
        try:
            # #888 S1 §4.11: a producer with --job-deadline runs inside its
            # job; `_produce_evidence` binds its outputs into the job record.
            with _job_context(args, step="producer",
                              work_root=args.work_root,
                              preflight=_job_preflight(
                                  browser=True, candidate_sha=candidate_sha,
                                  fixture=args.fixture_copy)):
                manifest = _produce_evidence(args, candidate_sha)
        except (OSError, RuntimeError, ValueError) as exc:
            print(json.dumps({
                "schemaVersion": 1, "status": "failed",
                "candidateSha": candidate_sha, "error": str(exc),
            }, indent=2, sort_keys=True))
            return 2
        print(json.dumps({
            "schemaVersion": 1, "status": "complete",
            "candidateSha": candidate_sha, "manifest": str(manifest),
        }, indent=2, sort_keys=True))
        return 0
    output, before_path = _paired_output_paths(args)
    refusal = {"schemaVersion": 1, "candidateSha": candidate_sha,
               "baselineRef": baseline_ref}
    if compare_problem is not None:
        return _finish_receipt(args, None, {**refusal, "problems": [
            compare_problem]}, fail=[], invalid=[compare_problem],
            output=None)[0]
    for path in (output, before_path):
        if path is not None and os.path.lexists(path):
            problem = (f"output {path} exists; an output is never "
                       "overwritten (§4.10)")
            return _finish_receipt(args, None, {**refusal, "problems": [
                problem]}, fail=[], invalid=[problem], output=None)[0]
    if args.gate:
        identity_problems = []
        if args.checkout_ref or (
            args.checkout and pathlib.Path(args.checkout).resolve() != REPO
        ):
            identity_problems.append(
                "candidate checkout is not the committed current tree")
        if args.candidate_sha:
            identity_problem = _candidate_tree_identity_problem(
                REPO, candidate_sha)
            if identity_problem:
                identity_problems.append(identity_problem)
        else:
            dirty = subprocess.run(
                ["git", "status", "--porcelain", "--untracked-files=normal"],
                cwd=REPO, capture_output=True, text=True, check=True,
            ).stdout.strip()
            if dirty:
                identity_problems.append("candidate tree differs from its committed SHA")
            if args.evidence:
                identity_problems.append(
                    "--candidate-sha is required for exact-tree evidence")
        if not baseline_ref:
            identity_problems.append("exact pre-epic baseline is missing")
        elif _resolve_commit(baseline_ref) != PRE_EPIC_BASELINE:
            identity_problems.append(
                f"baseline {baseline_ref} is not true pre-epic "
                f"{PRE_EPIC_BASELINE}")
        if identity_problems:
            # §4.14: a refusal before measuring is `invalid`, exit 2.
            return _finish_receipt(args, None, {
                **refusal, "problems": identity_problems},
                fail=[], invalid=identity_problems, output=output)[0]
    step = "pair" if args.baseline_ref else "compare"
    deadline_problem = None
    with contextlib.ExitStack() as stack:
        try:
            # §4.11: a paired or --compare run is one job when
            # --job-deadline is given.
            job = stack.enter_context(
                _job_context(args, step=step, work_root=args.work_root,
                             preflight=_job_preflight(
                                 browser=True, candidate_sha=candidate_sha,
                                 fixture=args.fixture_copy))
                if paired else contextlib.nullcontext(None))
        except (OSError, ValueError) as exc:
            problem = f"the job could not start: {exc}"
            return _finish_receipt(args, None, {**refusal, "problems": [
                problem]}, fail=[], invalid=[problem], output=None)[0]
        try:
            return _run_measurement(
                args, job, candidate_sha=candidate_sha,
                baseline_ref=baseline_ref, output=output,
                before_path=before_path, paired=paired)
        except JobDeadline as exc:
            deadline_problem = str(exc)
    # The job's teardown has ended; its record says how (§4.11).
    print(json.dumps({"schemaVersion": 1, "status": "failed",
                      "verdict": "invalid", "error": deadline_problem},
                     sort_keys=True))
    return 2


#: What a malformed input raises while it is parsed and validated (a JSON
#: shape the validator indexes into): `invalid`, exit 2, never a traceback.
_EVIDENCE_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError)

#: The arm failures a paired run records as an `invalid` receipt; a job's
#: deadline stop is not one of them (its teardown decides).
_ARM_FAILURES = (OSError, RuntimeError, ValueError, sqlite3.Error,
                 subprocess.SubprocessError)


def _run_measurement(args, job, *, candidate_sha: str, baseline_ref,
                     output, before_path, paired: bool) -> int:
    """The measured arms of `main`: the #888 S1 preflight (§4.9), the before
    receipt created exclusively as soon as its arm ends, the after or
    `--compare` arm, the paired comparison, the quiet, CPU and elision
    checks, the final binding check and the graded verdict (§4.14)."""
    refusal = {"schemaVersion": 1, "candidateSha": candidate_sha,
               "baselineRef": baseline_ref,
               "jobId": None if job is None else job.job_id}
    binding = None
    args.fixture_receipt_binding = None
    if args.fixture_receipt is not None:
        try:
            root = pathlib.Path(args.root).expanduser().absolute()
            inputs = [args.fixture_copy, args.fixture_receipt,
                      args.producer_record, args.evidence]
            if args.compare:
                inputs.append(args.compare)
            # §4.10, §4.12: the arms root and the evidence directory are
            # siblings; neither may contain the other or an input.
            _require_disjoint_paths(
                inputs=inputs,
                outputs=[path for path in (output, before_path) if path],
                output_dirs=[root, output.parent])
            binding = _paired_preflight(args, candidate_sha)
            if job is None and not args.rehearsal:
                raise ValueError("a certifying paired run runs inside a job "
                                 "(--job-deadline, --work-root), so its "
                                 "receipts bind a job record")
        except (*_EVIDENCE_ERRORS, sqlite3.Error) as exc:
            problem = f"preflight refused: {exc}"
            return _finish_receipt(args, job, {**refusal, "problems": [problem]},
                                   fail=[], invalid=[problem], output=output)[0]
        args.fixture_receipt_binding = binding
        refusal["fixtureReceiptSha256"] = binding["fixtureReceipt"]["sha256"]
        refusal["producerRecordSha256"] = binding["producerRecord"]["sha256"]
    compare = None
    if args.compare:
        try:
            compare = _load_compare_receipt(args.compare, args)
        except _EVIDENCE_ERRORS as exc:
            problem = str(exc)
            return _finish_receipt(args, job, {**refusal, "problems": [problem]},
                                   fail=[], invalid=[problem], output=output)[0]

    def bind(receipt: dict) -> dict:
        receipt["jobId"] = refusal["jobId"]
        receipt["fixtureReceiptSha256"] = refusal.get("fixtureReceiptSha256")
        receipt["producerRecordSha256"] = refusal.get("producerRecordSha256")
        return receipt

    def arm_failed(what: str, exc: BaseException, before_ref) -> int:
        problem = f"the {what} arm failed: {exc}"
        document = {**refusal, "beforeReceipt": before_ref,
                    "problems": [problem]}
        code, sha = _finish_receipt(args, job, document, fail=[],
                                    invalid=[problem], output=output)
        if job is not None and sha is not None:
            # §4.10: only the failed arm is ineligible; the before receipt
            # whose own arm completed stays eligible.
            _append_invalidation(job.work_root, reason="armFailure",
                                 job_id=None, artifact_sha256=sha,
                                 note=problem[:500])
        return code

    if job is not None:
        outside = [str(path) for path in (output, before_path)
                   if path is not None and job.work_root not in
                   path.resolve().parents]
        if outside:
            problem = (f"outputs {', '.join(outside)} are not under the work "
                       f"root {job.work_root}, so the job cannot bind them")
            return _finish_receipt(args, None, {**refusal, "problems": [problem]},
                                   fail=[], invalid=[problem], output=None)[0]
    r0 = None if binding is None else binding["r0"]
    p0 = None if binding is None else binding["p0"]
    before = None
    before_ref = None
    with contextlib.ExitStack() as stack:
        if args.checkout_ref:
            args.checkout_label = args.checkout_ref
            scratch = pathlib.Path(stack.enter_context(
                tempfile.TemporaryDirectory(prefix="cctally-dashboard-soak-ref-")))
            args.checkout = str(materialize_checkout_ref(
                args.checkout_ref, scratch / "checkout"))
        if args.baseline_ref:
            baseline_scratch = pathlib.Path(stack.enter_context(
                tempfile.TemporaryDirectory(
                    prefix="cctally-dashboard-soak-baseline-")))
            baseline_args = argparse.Namespace(**vars(args))
            baseline_args.checkout = str(materialize_checkout_ref(
                args.baseline_ref, baseline_scratch / "checkout"))
            baseline_args.checkout_label = args.baseline_ref
            baseline_args.root = str(pathlib.Path(args.root) / "before")
            try:
                before = bind(run_soak(baseline_args, role="pairedBefore",
                                       population_reference=r0))
            except JobDeadline:
                raise
            except _ARM_FAILURES as exc:
                return arm_failed("before", exc, None)
            before["certifying"] = _run_certifies(args)
            if before_path is not None:
                rendered = json.dumps(before, indent=2, sort_keys=True) + "\n"
                before_ref = {
                    "path": str(before_path),
                    "sha256": _write_receipt(args, job, before_path, before,
                                             rendered)}
            args.root = str(pathlib.Path(args.root) / "after")
            role = "pairedAfter"
        else:
            role = "compareCandidate" if compare is not None else "synthetic"
        try:
            if role == "synthetic":
                receipt = run_soak(args)
            else:
                receipt = run_soak(args, role=role, population_reference=p0)
        except JobDeadline:
            raise
        except _ARM_FAILURES as exc:
            if not paired:
                raise
            return arm_failed("candidate", exc, before_ref)
    bind(receipt)
    fail: list[str] = []
    invalid: list[str] = []
    if compare is not None:
        before = compare["receipt"]
        before_ref = {"path": compare["path"], "sha256": compare["sha256"]}
    comparison_fail: list[str] = []
    comparison_invalid: list[str] = []
    if before is not None:
        receipt["comparison"] = _comparison(before, receipt)
        comparison_fail, comparison_invalid = _comparison_problem_classes(
            receipt["comparison"])
        if args.gate:
            comparison_invalid.extend(_fixture_identity_problems(before, receipt))
        # §4.7: both arms' CPU recomputed and recorded; only the candidate is
        # gated (evaluate_receipt), and the baseline's samples must be complete.
        comparison_invalid.extend(_arm_cpu_problems(before, "baseline arm"))
        comparison_invalid.extend(_arm_cpu_problems(receipt, "candidate arm"))
        for label, arm, reference in (("baseline arm", before, r0),
                                      ("candidate arm", receipt, p0)):
            if binding is not None or arm.get("fixtureSourceFingerprint"):
                comparison_invalid.extend(
                    f"{label}: {problem}"
                    for problem in _paired_quiet_problems(arm, reference))
                comparison_invalid.extend(
                    f"{label}: {problem}" for problem in
                    _stats_rebuild_problems(arm.get("statsRebuild")))
        receipt["armCpu"] = {"before": _arm_cpu_statistics(before.get("samples")),
                             "after": _arm_cpu_statistics(receipt.get("samples"))}
        receipt["beforeReceipt"] = before_ref
        if binding is not None:
            receipt["parserDelta"] = _parser_delta(r0, p0)
    receipt["baselineRef"] = baseline_ref
    receipt["candidateSha"] = candidate_sha
    evidence_problems: list[str] = []
    if args.evidence:
        try:
            receipt = _merge_gate_evidence(
                receipt, _strict_json(args.evidence.read_bytes()), candidate_sha,
                args.evidence.parent)
        except _EVIDENCE_ERRORS as exc:
            evidence_problems.append(
                f"supplemental evidence invalid: {type(exc).__name__}: {exc}")
    if binding is not None:
        evidence_problems.extend(
            _final_binding_problems(args, binding, candidate_sha))
    # Re-evaluate after supplemental evidence; otherwise stale "missing regime"
    # problems from the direct soak remain even when the exact-SHA matrix is
    # present. Comparison and evidence errors are independent and retained.
    receipt_fail, receipt_invalid, non_certifying = _receipt_problem_classes(
        receipt, certifying=_run_certifies(args))
    fail = receipt_fail + comparison_fail
    invalid = receipt_invalid + comparison_invalid + evidence_problems
    receipt["problems"] = (evaluate_receipt(receipt) + comparison_fail
                           + comparison_invalid + evidence_problems)
    code, _sha = _finish_receipt(args, job, receipt, fail=fail,
                                 invalid=invalid, output=output,
                                 non_certifying=non_certifying)
    # §4.14: a paired or gated receipt exits with its verdict's code.
    return code if (args.gate or paired) else 0

if __name__ == "__main__":
    raise SystemExit(main())
