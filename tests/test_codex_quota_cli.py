"""End-to-end contracts for the canonical nested Codex quota CLI."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import load_script, redirect_paths


UTC = dt.timezone.utc
REPO = Path(__file__).resolve().parents[1]
BIN = REPO / "bin" / "cctally"
RESET = "2026-07-15T15:00:00Z"


def _iso(hour: int, minute: int = 0) -> str:
    return dt.datetime(2026, 7, 15, hour, minute, tzinfo=UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _seed_quota(conn: sqlite3.Connection, *, root_key: str, source_path: str,
                captures: list[tuple[str, int, float]],
                limit_key: str = "limit-primary", slot: str = "primary",
                window_minutes: int = 330, reset_at: str = RESET) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO codex_source_roots
           (source_root_key, canonical_root_path, first_seen_utc, last_seen_utc)
           VALUES (?, ?, ?, ?)""",
        (root_key, f"/codex/{root_key}", _iso(9), _iso(12)),
    )
    conn.executemany(
        """INSERT INTO quota_window_snapshots
           (source, source_root_key, source_path, line_offset,
            captured_at_utc, observed_slot, logical_limit_key, limit_id,
            limit_name, window_minutes, used_percent, resets_at_utc,
            plan_type, individual_limit_json, reached_type)
           VALUES ('codex', ?, ?, ?, ?, ?, ?, 'native-primary', 'Primary',
                   ?, ?, ?, 'pro', NULL, NULL)""",
        [
            (root_key, source_path, offset, captured, slot, limit_key,
             window_minutes, used_percent, reset_at)
            for captured, offset, used_percent in captures
        ],
    )


@pytest.fixture
def quota_home(tmp_path, monkeypatch):
    """Seed two same-looking roots plus current/future physical captures."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    cache = ns["open_cache_db"]()
    try:
        _seed_quota(
            cache, root_key="root-a", source_path="/codex/root-a/rollout.jsonl",
            captures=[(_iso(9), 10, 10.0), (_iso(10), 20, 12.4), (_iso(11), 30, 16.1)],
        )
        _seed_quota(
            cache, root_key="root-b", source_path="/codex/root-b/rollout.jsonl",
            captures=[(_iso(9), 10, 10.0), (_iso(10), 20, 12.4)],
        )
        # A second logical window makes exact (not prefix) selector behavior
        # observable without ever combining independent percentages.
        _seed_quota(
            cache, root_key="root-a", source_path="/codex/root-a/rollout.jsonl",
            captures=[(_iso(9), 40, 40.0), (_iso(10), 50, 41.0)],
            limit_key="limit-secondary", slot="secondary", window_minutes=60,
        )
        cache.executemany(
            """INSERT INTO codex_session_entries
               (source_path, line_offset, timestamp_utc, session_id, model,
                input_tokens, cached_input_tokens, output_tokens,
                reasoning_output_tokens, total_tokens, source_root_key)
               VALUES (?, ?, ?, 'session', 'gpt-5', ?, ?, ?, ?, ?, ?)""",
            [
                ("/codex/root-a/rollout.jsonl", 20, _iso(10), 1000, 0, 100, 0, 1100, "root-a"),
                ("/codex/root-a/rollout.jsonl", 30, _iso(11), 2000, 0, 200, 0, 2200, "root-a"),
            ],
        )
        cache.commit()
    finally:
        cache.close()
    config = tmp_path / ".local" / "share" / "cctally" / "config.json"
    config.write_text(json.dumps({"display": {"tz": "America/New_York"}}))
    return tmp_path


def _run(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(home),
        "TZ": "Etc/UTC",
        "PATH": "/usr/bin:/bin",
        "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        "CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF": "1",
        "CCTALLY_DISABLE_UPDATE_CHECK": "1",
        "CCTALLY_DISABLE_TELEMETRY": "1",
    }
    return subprocess.run(
        [sys.executable, str(BIN), "codex", "quota", *args],
        text=True, capture_output=True, env=env,
    )


def _json(home: Path, *args: str) -> dict:
    result = _run(home, *args, "--json")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _run_percent_breakdown(
    home: Path, source: str, *args: str,
) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(BIN)]
    if source == "codex":
        command.extend(("codex", "percent-breakdown"))
    else:
        command.append("percent-breakdown")
    env = {
        "HOME": str(home),
        "TZ": "Etc/UTC",
        "PATH": "/usr/bin:/bin",
        "NO_COLOR": "1",
        "CCTALLY_AS_OF": _iso(12),
        "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        "CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF": "1",
        "CCTALLY_DISABLE_UPDATE_CHECK": "1",
        "CCTALLY_DISABLE_TELEMETRY": "1",
    }
    return subprocess.run(command + list(args), text=True, capture_output=True, env=env)


@pytest.fixture
def percent_breakdown_home(tmp_path, monkeypatch):
    """Seed one native 7-day cycle plus its correlated five-hour evidence."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    cache = ns["open_cache_db"]()
    try:
        _seed_quota(
            cache,
            root_key="root-weekly",
            source_path="/codex/root-weekly/weekly.jsonl",
            captures=[(_iso(9), 10, 10.0), (_iso(10), 20, 12.4), (_iso(11), 30, 16.1)],
            limit_key="limit-weekly",
            slot="primary",
            window_minutes=10_080,
        )
        # The provider's reset timestamp can jitter by seconds across captures
        # of one physical cycle.  The current-cycle convenience command must
        # follow the latest fresh baseline (as the dashboard hero does), not
        # treat every still-future jitter block as a separate active cycle.
        _seed_quota(
            cache,
            root_key="root-weekly",
            source_path="/codex/root-weekly/weekly-jitter.jsonl",
            captures=[(_iso(8), 5, 9.0), (_iso(9, 30), 15, 10.0)],
            limit_key="limit-weekly",
            slot="primary",
            window_minutes=10_080,
            reset_at="2026-07-15T15:00:01Z",
        )
        _seed_quota(
            cache,
            root_key="root-weekly",
            source_path="/codex/root-weekly/five-hour.jsonl",
            captures=[(_iso(9), 110, 20.0), (_iso(10), 120, 25.0), (_iso(11), 130, 30.0)],
            limit_key="limit-five-hour",
            slot="primary",
            window_minutes=300,
        )
        _seed_quota(
            cache,
            root_key="root-inactive",
            source_path="/codex/root-inactive/weekly.jsonl",
            captures=[(_iso(9), 10, 5.0), (_iso(10), 20, 6.0)],
            limit_key="limit-inactive",
            slot="primary",
            window_minutes=10_080,
            reset_at=_iso(11, 30),
        )
        cache.executemany(
            """INSERT INTO codex_session_entries
               (source_path, line_offset, timestamp_utc, session_id, model,
                input_tokens, cached_input_tokens, output_tokens,
                reasoning_output_tokens, total_tokens, source_root_key)
               VALUES (?, ?, ?, 'session', 'gpt-5', ?, ?, ?, ?, ?, ?)""",
            [
                ("/codex/root-weekly/weekly.jsonl", 20, _iso(10),
                 1000, 0, 100, 0, 1100, "root-weekly"),
                ("/codex/root-weekly/weekly.jsonl", 30, _iso(11),
                 2000, 0, 200, 0, 2200, "root-weekly"),
            ],
        )
        cache.commit()
    finally:
        cache.close()
    ns["reconcile_codex_quota_projection"](
        now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC),
    )
    config = tmp_path / ".local" / "share" / "cctally" / "config.json"
    config.write_text(json.dumps({"display": {"tz": "utc"}}))
    return tmp_path


def test_codex_percent_breakdown_matches_claude_visual_design_byte_for_byte(
    percent_breakdown_home,
):
    """The two providers render the same milestones with the same bytes.

    The Claude rows below are seeded with one `usage_snapshot_id` PER
    CROSSING, which is what the Codex rows they mirror are: each Codex
    crossing is its own observation. They previously all carried
    `usage_snapshot_id = 1`, and four of them share a `capturedAt`, so under
    #750 S3's observation-gap classifier the Claude side correctly reported a
    back-filled run that the Codex data cannot have. That divergence is real
    and intended — a Claude week with a genuine gap states it and Codex has
    no snapshot identity to state one from — so the parity this test asserts
    is over milestones that are not back-filled on either side.
    """
    flags = (
        "--root-key", "root-weekly", "--limit-key", "limit-weekly",
        "--speed", "standard", "--tz", "utc",
    )
    codex_json = _run_percent_breakdown(
        percent_breakdown_home, "codex", *flags, "--json",
    )
    assert codex_json.returncode == 0, codex_json.stderr
    payload = json.loads(codex_json.stdout)
    assert list(payload)[0] == "schemaVersion"
    assert payload["source"] == "codex"
    assert [row["percentThreshold"] for row in payload["milestones"]] == list(range(11, 17))
    assert {row["fiveHourPercentAtCrossing"] for row in payload["milestones"]} == {25.0, 30.0}

    ns = load_script()
    stats = ns["open_db"]()
    try:
        stats.execute(
            """INSERT INTO weekly_usage_snapshots
               (captured_at_utc, week_start_date, week_end_date,
                week_start_at, week_end_at, weekly_percent,
                page_url, source, payload_json)
               VALUES (?, ?, ?, ?, ?, ?, NULL, 'fixture', '{}')""",
            (
                _iso(12), payload["weekStartDate"], payload["weekEndDate"],
                payload["weekStartAt"], payload["weekEndAt"], 16.1,
            ),
        )
        stats.executemany(
            """INSERT INTO percent_milestones
               (captured_at_utc, week_start_date, week_end_date,
                week_start_at, week_end_at, percent_threshold,
                cumulative_cost_usd, marginal_cost_usd,
                usage_snapshot_id, cost_snapshot_id,
                five_hour_percent_at_crossing, reset_event_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0)""",
            [
                (
                    row["capturedAt"], payload["weekStartDate"], payload["weekEndDate"],
                    payload["weekStartAt"], payload["weekEndAt"],
                    row["percentThreshold"], row["cumulativeCostUSD"],
                    row["marginalCostUSD"], snapshot_id,
                    row["fiveHourPercentAtCrossing"],
                )
                for snapshot_id, row in enumerate(payload["milestones"], start=1)
            ],
        )
        stats.commit()
    finally:
        stats.close()

    claude = _run_percent_breakdown(
        percent_breakdown_home, "claude",
        "--week-start", payload["weekStartDate"], "--tz", "utc",
    )
    codex = _run_percent_breakdown(percent_breakdown_home, "codex", *flags)
    assert claude.returncode == 0, claude.stderr
    assert codex.returncode == 0, codex.stderr
    assert codex.stdout == claude.stdout


def test_codex_percent_breakdown_auto_selects_the_only_active_weekly_identity(
    percent_breakdown_home,
):
    result = _run_percent_breakdown(
        percent_breakdown_home, "codex", "--speed", "standard", "--json",
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["identity"]["sourceRootKey"] == "root-weekly"
    assert payload["identity"]["logicalLimitKey"] == "limit-weekly"


def test_all_five_canonical_nested_leaves_parse_and_stamp_json(quota_home):
    commands = {
        "history": ("--no-sync", "--since", "2026-07-15"),
        "statusline": ("--no-sync", "--as-of", _iso(12)),
        "forecast": ("--no-sync", "--as-of", _iso(12)),
        "blocks": ("--no-sync", "--since", "2026-07-15"),
        "breakdown": (
            "--no-sync", "--root-key", "root-a", "--limit-key", "limit-primary",
            "--reset-at", "2026-07-15T15:00:00+00:00", "--speed", "standard",
        ),
    }
    for command, flags in commands.items():
        payload = _json(quota_home, command, *flags)
        assert list(payload)[0] == "schemaVersion"
        assert payload["schemaVersion"] == (2 if command == "breakdown" else 1)
        assert payload["source"] == "codex"
        assert payload["freshnessSource"] == "local-rollout"


def test_history_uses_exact_selectors_and_display_timezone_date_range(quota_home):
    payload = _json(
        quota_home, "history", "--no-sync", "--root-key", "root-a",
        "--limit-key", "limit-primary", "--since", "2026-07-15",
        "--until", "2026-07-16",
    )
    assert len(payload["windows"]) == 1
    window = payload["windows"][0]
    assert window["identity"]["sourceRootKey"] == "root-a"
    assert window["identity"]["logicalLimitKey"] == "limit-primary"
    assert window["identity"]["windowMinutes"] == 330
    assert window["observations"][-1]["sourcePathKey"] != "/codex/root-a/rollout.jsonl"

    missing = _run(
        quota_home, "history", "--no-sync", "--root-key", "root",
        "--limit-key", "limit-primary",
    )
    assert missing.returncode == 2
    assert "root-a" in missing.stderr and "limit-primary" in missing.stderr


def test_statusline_and_forecast_keep_future_capture_and_null_baseline_rules(quota_home):
    status = _json(quota_home, "statusline", "--no-sync", "--as-of", _iso(8))
    assert {row["status"] for row in status["windows"]} == {"future"}
    assert all(row["current"] is None for row in status["windows"])

    forecast = _json(quota_home, "forecast", "--no-sync", "--as-of", _iso(8))
    assert {row["status"] for row in forecast["forecasts"]} == {"future"}
    assert all(row["currentPercent"] is None for row in forecast["forecasts"])
    assert all(row["sampleCount"] == 0 for row in forecast["forecasts"])


def test_statusline_future_semantics_distinguish_prior_and_clock_skew(quota_home):
    cache_path = quota_home / ".local" / "share" / "cctally" / "cache.db"
    with sqlite3.connect(cache_path) as cache:
        _seed_quota(
            cache, root_key="prior-future", source_path="/codex/prior-future/rollout.jsonl",
            captures=[(_iso(11), 10, 20.0), (_iso(12, 10), 20, 25.0)],
        )
        _seed_quota(
            cache, root_key="skew-only", source_path="/codex/skew-only/rollout.jsonl",
            captures=[(_iso(12, 5), 10, 30.0)],
        )
        cache.commit()

    prior = _json(
        quota_home, "statusline", "--no-sync", "--root-key", "prior-future",
        "--as-of", _iso(12),
    )["windows"][0]
    assert prior["freshness"]["state"] == "future"
    assert prior["status"] == "future"
    assert prior["current"]["usedPercent"] == 20.0
    prior_text = _run(
        quota_home, "statusline", "--no-sync", "--root-key", "prior-future",
        "--as-of", _iso(12),
    )
    assert "20.0%" in prior_text.stdout and "FUTURE DATA" in prior_text.stdout

    skew = _json(
        quota_home, "statusline", "--no-sync", "--root-key", "skew-only",
        "--as-of", _iso(12),
    )["windows"][0]
    assert skew["freshness"]["state"] == "fresh"
    assert skew["status"] == "unavailable"
    assert skew["current"] is None
    skew_text = _run(
        quota_home, "statusline", "--no-sync", "--root-key", "skew-only",
        "--as-of", _iso(12),
    )
    assert "unavailable" in skew_text.stdout
    assert "FUTURE DATA" not in skew_text.stdout


def test_timezone_ranges_are_non_vacuous_and_until_is_exclusive(quota_home):
    cache_path = quota_home / ".local" / "share" / "cctally" / "cache.db"
    with sqlite3.connect(cache_path) as cache:
        _seed_quota(
            cache, root_key="boundary-root", source_path="/codex/boundary/rollout.jsonl",
            limit_key="limit-boundary", captures=[
                ("2026-07-15T03:59:00Z", 10, 1.0),
                ("2026-07-15T04:00:00Z", 20, 2.0),
                ("2026-07-16T03:59:00Z", 30, 3.0),
                ("2026-07-16T04:00:00Z", 40, 4.0),
            ],
        )
        cache.commit()

    flags = (
        "history", "--no-sync", "--root-key", "boundary-root",
        "--limit-key", "limit-boundary", "--since", "2026-07-15",
        "--until", "2026-07-16",
    )
    ny = _json(quota_home, *flags)["windows"][0]["observations"]
    assert [row["capturedAt"] for row in ny] == [
        "2026-07-15T04:00:00Z", "2026-07-16T03:59:00Z",
    ]

    config = quota_home / ".local" / "share" / "cctally" / "config.json"
    config.write_text(json.dumps({"display": {"tz": "utc"}}))
    utc = _json(quota_home, *flags)["windows"][0]["observations"]
    assert [row["capturedAt"] for row in utc] == [
        "2026-07-15T03:59:00Z", "2026-07-15T04:00:00Z",
    ]


def test_timestamp_normalization_and_usage_errors_are_exact(quota_home):
    naive = _json(
        quota_home, "statusline", "--no-sync", "--root-key", "root-a",
        "--limit-key", "limit-primary", "--as-of", "2026-07-15T12:00:00",
    )
    explicit_z = _json(
        quota_home, "statusline", "--no-sync", "--root-key", "root-a",
        "--limit-key", "limit-primary", "--as-of", "2026-07-15T12:00:00Z",
    )
    assert naive == explicit_z

    reset_payloads = [
        _json(
            quota_home, "breakdown", "--no-sync", "--root-key", "root-a",
            "--limit-key", "limit-primary", "--reset-at", reset,
        )
        for reset in (
            "2026-07-15T15:00:00",
            "2026-07-15T15:00:00Z",
            "2026-07-15T18:00:00+03:00",
        )
    ]
    for payload in reset_payloads:
        payload.pop("generatedAt")
    assert reset_payloads[0] == reset_payloads[1] == reset_payloads[2]

    for reset, message in (
        ("2026-07-15", "date-only"),
        ("definitely-not-a-timestamp", "invalid --reset-at"),
    ):
        result = _run(
            quota_home, "breakdown", "--no-sync", "--root-key", "root-a",
            "--limit-key", "limit-primary", "--reset-at", reset,
        )
        assert result.returncode == 2
        assert message in result.stderr.lower()


def test_fixture_harness_asserts_expected_exit_statuses():
    harness = (REPO / "bin" / "cctally-codex-quota-test").read_text()
    assert "expected_exit" in harness
    assert "actual_exit" in harness
    assert "golden-$leaf-$mode.exit" in harness


def test_blocks_and_breakdown_normalize_reset_offset_and_keep_speed_contract(quota_home):
    blocks = _json(quota_home, "blocks", "--no-sync", "--since", "2026-07-15")
    assert any(block["identity"]["sourceRootKey"] == "root-b" for block in blocks["blocks"])

    selected = _json(
        quota_home, "breakdown", "--no-sync", "--root-key", "root-a",
        "--limit-key", "limit-primary", "--reset-at", "2026-07-15T18:00:00+03:00",
        "--speed", "fast",
    )
    assert selected["speed"] == "fast"
    cache_path = quota_home / ".local" / "share" / "cctally" / "cache.db"
    with sqlite3.connect(cache_path) as cache:
        cache.execute("UPDATE codex_session_entries SET service_tier='fast' WHERE line_offset=20")
    auto = _json(quota_home, "breakdown", "--no-sync", "--root-key", "root-a",
                 "--limit-key", "limit-primary", "--reset-at", RESET)
    assert auto["speed"] == "auto"
    assert auto["milestones"][-1]["costUSD"] == pytest.approx(0.009)
    assert selected["identity"]["sourceRootKey"] == "root-a"
    assert [row["percent"] for row in selected["milestones"]] == list(range(11, 17))

    date_only = _run(
        quota_home, "breakdown", "--no-sync", "--root-key", "root-a",
        "--limit-key", "limit-primary", "--reset-at", "2026-07-15",
    )
    assert date_only.returncode == 2
    assert "date-only" in date_only.stderr.lower()


# ── #1108 T9: quota presentation while a relocated root's debt is pending ──

RELOCATED_AS_OF = "2026-07-14T12:30:00Z"
RETIRED_ONLY_RESET = "2026-07-14T06:00:00Z"


def _relocated_quota_store(tmp_path, monkeypatch):
    """The #1108 relocation store, with the corpus's long window made weekly."""
    from test_source_aware_cli import CODEX_CORPUS, _relocated_codex_store

    corpus = (CODEX_CORPUS / "modern-full.jsonl").read_text(encoding="utf-8")
    assert '"window_minutes":10020' in corpus
    return _relocated_codex_store(
        tmp_path, monkeypatch, as_of=RELOCATED_AS_OF,
        corpus=corpus.replace('"window_minutes":10020', '"window_minutes":10080'),
    )


def _main_out(ns, capsys, *argv: str) -> tuple[int, str]:
    code = ns["main"](list(argv))
    return code, capsys.readouterr().out


def _window_roots(payload: dict) -> set[str]:
    return {window["identity"]["sourceRootKey"] for window in payload["windows"]}


def _seed_retired_only_weekly_cycle(ns, root_key: str) -> None:
    """Copy one retired-root weekly capture into an older cycle only it holds."""
    conn = ns["open_cache_db"]()
    try:
        columns = [row[1] for row in conn.execute(
            "PRAGMA table_info(quota_window_snapshots)") if row[1] != "id"]
        row = conn.execute(
            f"SELECT {', '.join(columns)} FROM quota_window_snapshots "
            "WHERE source_root_key = ? AND window_minutes = 10080 LIMIT 1",
            (root_key,)).fetchone()
        assert row is not None, "non-vacuity: the retired root holds no weekly window"
        values = dict(zip(columns, row))
        values.update(
            captured_at_utc="2026-07-13T10:00:00Z",
            resets_at_utc=RETIRED_ONLY_RESET,
            line_offset=values["line_offset"] + 1_000_000,
        )
        if "canonical_resets_at_utc" in values:
            values["canonical_resets_at_utc"] = RETIRED_ONLY_RESET
        conn.execute(
            f"INSERT INTO quota_window_snapshots ({', '.join(values)}) "
            f"VALUES ({', '.join('?' for _ in values)})", tuple(values.values()))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("argv", [
    ("codex", "quota", "history", "--json"),
    ("codex", "percent-breakdown", "--speed", "standard", "--json"),
])
def test_relocated_codex_root_counts_once_in_quota_presentation(
    tmp_path, monkeypatch, capsys, argv,
):
    """#1108 T9 (D4): quota presentation reads the configured roots first.

    Failure it detects: while a relocated root's identities wait for the
    prune drain, `codex quota history` listed every quota window twice (once
    per root key) and the default `codex percent-breakdown` found two fresh
    weekly cycles and exited 2 as ambiguous, until the drain ran.
    """
    ns, old_key, new_key, drain = _relocated_quota_store(tmp_path, monkeypatch)

    pending_code, pending = _main_out(ns, capsys, *argv)
    drain()
    drained_code, drained = _main_out(ns, capsys, *argv)

    assert drained_code == 0
    assert new_key in drained and old_key not in drained, (
        f"non-vacuity: the drained oracle does not name the current root: {drained!r}")
    assert (pending_code, pending) == (drained_code, drained)


def test_explicit_retired_root_and_retired_only_cycle_keep_retained_history(
    tmp_path, monkeypatch, capsys,
):
    """#1108 T9: retained-history navigation resolves as before the scope.

    Failure it detects: the current-root view hiding history the user names.
    An explicit `--root-key` of the retired root must still select its
    complete history, and `--reset-at` on a cycle only the retired root holds
    must fall back to the complete retained set rather than exit 2.
    """
    ns, old_key, new_key, _drain = _relocated_quota_store(tmp_path, monkeypatch)
    _seed_retired_only_weekly_cycle(ns, old_key)

    code, retired = _main_out(
        ns, capsys, "codex", "quota", "history", "--root-key", old_key, "--json")
    assert code == 0
    code, current = _main_out(
        ns, capsys, "codex", "quota", "history", "--root-key", new_key, "--json")
    assert code == 0
    retired, current = json.loads(retired), json.loads(current)
    assert _window_roots(retired) == {old_key}
    assert _window_roots(current) == {new_key}
    # The relocation re-read the same rollouts, so the retired root holds
    # every current window plus the seeded retired-only cycle.
    assert len(retired["windows"]) == len(current["windows"])

    code, out = _main_out(
        ns, capsys, "codex", "percent-breakdown", "--reset-at", RETIRED_ONLY_RESET,
        "--speed", "standard", "--json")
    assert code == 0, out
    payload = json.loads(out)
    assert payload["identity"]["sourceRootKey"] == old_key
    assert payload["weekEndAt"] == RETIRED_ONLY_RESET


def test_unregistered_configured_quota_root_stays_visible_and_physical_reads_keep_every_root(
    tmp_path, monkeypatch, capsys,
):
    """#1108 T9: the scope tests the loaded population, never the registry.

    Failure it detects: (1) a registry allowlist dropping a configured,
    recognizable root whose quota observations have no `codex_source_roots`
    row (it must stay visible while the retired root is withheld); (2) the
    presentation scope leaking into the physical readers, so the projection
    reconcile (and the alert arming it drives) stopped reading the retired
    root's observations before the drain removed them.
    """
    ns, old_key, new_key, _drain = _relocated_quota_store(tmp_path, monkeypatch)
    conn = ns["open_cache_db"]()
    try:
        conn.execute("DELETE FROM codex_source_roots WHERE source_root_key = ?", (new_key,))
        conn.commit()
    finally:
        conn.close()
    _seed_retired_only_weekly_cycle(ns, old_key)  # dirties the retired root's group
    quota = sys.modules["_cctally_quota"]
    real_load = quota.load_codex_quota_observations
    root_sets: list[object] = []

    def spy(*args, **kwargs):
        root_sets.append(kwargs.get("source_root_keys"))
        return real_load(*args, **kwargs)

    monkeypatch.setattr(quota, "load_codex_quota_observations", spy)
    code, out = _main_out(ns, capsys, "codex", "quota", "history", "--no-sync", "--json")

    assert code == 0, out
    assert _window_roots(json.loads(out)) == {new_key}
    assert any(
        keys is not None and old_key in keys for keys in root_sets
    ), f"the reconcile did not read the retired root: {root_sets!r}"


def _seed_codex_root_accounts(ns, *, old_key: str, new_key: str) -> dict[str, str]:
    """Two real Codex accounts, each owning one root's quota windows."""
    import _cctally_journal as jr
    import _lib_accounts
    import _lib_journal as lj

    keys = {}
    for label, root in (("carol", old_key), ("dave", new_key)):
        natural = f"acct-{label}\x00{label}@x.com"
        keys[label] = _lib_accounts.account_key("codex", natural)
        jr.append_record(lj.make_account_observe(
            at="2026-07-01T00:00:00Z", account_key=keys[label], provider="codex",
            natural_id=natural, email=f"{label}@x.com", plan_type="plus",
            label=label, label_source="auto"))
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    conn = ns["open_cache_db"]()
    try:
        for label, root in (("carol", old_key), ("dave", new_key)):
            conn.execute(
                "UPDATE quota_window_snapshots SET account_key = ? "
                "WHERE source_root_key = ?", (keys[label], root))
        conn.commit()
    finally:
        conn.close()
    ns["reconcile_codex_quota_projection"](
        now=dt.datetime.fromisoformat(RELOCATED_AS_OF.replace("Z", "+00:00")))
    return keys


@pytest.mark.parametrize("label", ["carol", "dave"])
def test_percent_breakdown_account_selects_that_account_s_cycle(
    tmp_path, monkeypatch, capsys, label,
):
    """#1108 F4: `codex percent-breakdown --account` scopes the cycle.

    Failure it detects: the flag was parsed and ignored, so current-root-first
    narrowing rendered the CURRENT root's cycle (dave's) for `--account carol`,
    whose only cycle is on the retired root. The account filter applies before
    the default narrowing, keeps the current-first-then-retained fallback, and
    decorates the payload exactly as the other `--account` quota commands do.
    """
    ns, old_key, new_key, _drain = _relocated_quota_store(tmp_path, monkeypatch)
    keys = _seed_codex_root_accounts(ns, old_key=old_key, new_key=new_key)
    code, out = _main_out(
        ns, capsys, "codex", "percent-breakdown", "--account", label,
        "--speed", "standard", "--json")
    assert code == 0, out
    payload = json.loads(out)
    assert payload["identity"]["sourceRootKey"] == (
        old_key if label == "carol" else new_key)
    assert payload["accountKey"] == keys[label]
    assert payload["accountLabel"] == label
    code, out = _main_out(
        ns, capsys, "codex", "percent-breakdown", "--speed", "standard", "--json")
    assert code == 0 and "accountKey" not in json.loads(out), (
        "R8: no decoration without an explicit --account")


def test_percent_breakdown_unknown_account_exits_2(tmp_path, monkeypatch, capsys):
    """#1108 F4: an unresolvable `--account` reference is refused (exit 2)
    instead of silently rendering some other account's cycle."""
    ns, old_key, new_key, _drain = _relocated_quota_store(tmp_path, monkeypatch)
    _seed_codex_root_accounts(ns, old_key=old_key, new_key=new_key)
    code = ns["main"]([
        "codex", "percent-breakdown", "--account", "nobody-xyz",
        "--speed", "standard", "--json"])
    captured = capsys.readouterr()
    assert code == 2, captured.out
    assert captured.out == ""


def _seed_shared_root_accounts(tmp_path, monkeypatch):
    """One root and one weekly reset held by two real accounts, carol and
    dave, with distinct spending and distinct five-hour percents. Dave's
    five-hour captures are the newer ones before each of carol's crossings,
    and dave spends far more on the same root."""
    import _cctally_journal as jr
    import _lib_accounts
    import _lib_journal as lj

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("CCTALLY_AS_OF", _iso(12))
    keys = {}
    for label in ("carol", "dave"):
        natural = f"acct-{label}\x00{label}@x.com"
        keys[label] = _lib_accounts.account_key("codex", natural)
        jr.append_record(lj.make_account_observe(
            at="2026-07-01T00:00:00Z", account_key=keys[label], provider="codex",
            natural_id=natural, email=f"{label}@x.com", plan_type="plus",
            label=label, label_source="auto"))
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    captures = {
        # (weekly captures, five-hour captures, accounting rows)
        "carol": ([(_iso(9), 10, 10.0), (_iso(10), 20, 12.4), (_iso(11), 30, 16.1)],
                  [(_iso(8), 110, 25.0), (_iso(9), 120, 30.0)],
                  [(20, _iso(10), 1000, 100), (30, _iso(11), 2000, 200)]),
        "dave": ([(_iso(9), 10, 40.0), (_iso(10), 20, 42.5), (_iso(11), 30, 45.2)],
                 [(_iso(9, 30), 110, 70.0), (_iso(10, 30), 120, 80.0)],
                 [(20, _iso(10), 50_000, 9_000), (30, _iso(11), 90_000, 9_000)]),
    }
    cache = ns["open_cache_db"]()
    try:
        cache.execute(
            "INSERT INTO codex_source_roots (source_root_key, canonical_root_path,"
            " first_seen_utc, last_seen_utc) VALUES ('root-shared',"
            " '/codex/root-shared', ?, ?)", (_iso(8), _iso(12)))
        for label, (weekly, five_hour, accounting) in captures.items():
            for path, limit_key, window, reset, rows in (
                (f"/codex/root-shared/{label}-weekly.jsonl", "limit-weekly",
                 10_080, RESET, weekly),
                (f"/codex/root-shared/{label}-five-hour.jsonl", "limit-five-hour",
                 300, "2026-07-15T13:00:00Z", five_hour),
            ):
                cache.executemany(
                    """INSERT INTO quota_window_snapshots
                       (source, source_root_key, source_path, line_offset,
                        captured_at_utc, observed_slot, logical_limit_key,
                        limit_id, limit_name, window_minutes, used_percent,
                        resets_at_utc, plan_type, individual_limit_json,
                        reached_type, account_key)
                       VALUES ('codex', 'root-shared', ?, ?, ?, 'primary', ?,
                               'native-primary', 'Primary', ?, ?, ?, 'pro',
                               NULL, NULL, ?)""",
                    [(path, offset, captured, limit_key, window, used, reset,
                      keys[label]) for captured, offset, used in rows])
            cache.executemany(
                """INSERT INTO codex_session_entries
                   (source_path, line_offset, timestamp_utc, session_id, model,
                    input_tokens, cached_input_tokens, output_tokens,
                    reasoning_output_tokens, total_tokens, source_root_key,
                    account_key)
                   VALUES (?, ?, ?, ?, 'gpt-5', ?, 0, ?, 0, ?, 'root-shared', ?)""",
                [(f"/codex/root-shared/{label}-weekly.jsonl", offset, stamp,
                  f"session-{label}", tokens_in, tokens_out,
                  tokens_in + tokens_out, keys[label])
                 for offset, stamp, tokens_in, tokens_out in accounting])
        cache.commit()
    finally:
        cache.close()
    ns["reconcile_codex_quota_projection"](
        now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC))
    return ns, keys


def test_percent_breakdown_account_scopes_its_cost_and_five_hour_reads(
    tmp_path, monkeypatch, capsys,
):
    """#1108 V2: `codex percent-breakdown --account` on a root and reset two
    accounts share. Failure it detects: the cycle was carol's but the
    accounting read and the five-hour correlation stayed merged, so carol's
    ladder priced dave's spend and showed dave's newer five-hour percent."""
    ns, keys = _seed_shared_root_accounts(tmp_path, monkeypatch)
    argv = ("codex", "percent-breakdown", "--account", "carol",
            "--reset-at", RESET, "--speed", "standard", "--json")
    code, out = _main_out(ns, capsys, *argv)
    assert code == 0, out
    payload = json.loads(out)
    assert payload["accountKey"] == keys["carol"]
    milestones = payload["milestones"]
    assert [row["percentThreshold"] for row in milestones] == list(range(11, 17)), (
        "non-vacuity: carol's ladder")
    # Carol's own cost: the same ladder once dave's spend is gone.
    conn = ns["open_cache_db"]()
    try:
        removed = conn.execute(
            "DELETE FROM codex_session_entries WHERE account_key = ?",
            (keys["dave"],)).rowcount
        conn.commit()
    finally:
        conn.close()
    assert removed == 2, "non-vacuity: dave's spend was not seeded"
    code, out = _main_out(ns, capsys, *argv)
    assert code == 0, out
    alone = json.loads(out)["milestones"]
    assert [row["cumulativeCostUSD"] for row in milestones] == [
        row["cumulativeCostUSD"] for row in alone], (
        "carol's ladder priced another account's spend")
    assert {row["fiveHourPercentAtCrossing"] for row in milestones} == {30.0}, (
        "carol's crossings show another account's five-hour percent")


def test_quota_breakdown_account_scopes_its_cost(tmp_path, monkeypatch, capsys):
    """#1108, the twin of V2: `codex quota breakdown --account` on a root and
    reset two accounts share. Failure it detects: the identity was carol's
    but the accounting read stayed merged, so carol's milestones priced
    dave's spend."""
    ns, keys = _seed_shared_root_accounts(tmp_path, monkeypatch)
    argv = ("codex", "quota", "breakdown", "--account", "carol",
            "--limit-key", "limit-weekly", "--reset-at", RESET,
            "--speed", "standard", "--json")
    code, out = _main_out(ns, capsys, *argv)
    assert code == 0, out
    payload = json.loads(out)
    assert payload["accountKey"] == keys["carol"]
    milestones = payload["milestones"]
    assert milestones, "non-vacuity: carol's milestones"
    conn = ns["open_cache_db"]()
    try:
        removed = conn.execute(
            "DELETE FROM codex_session_entries WHERE account_key = ?",
            (keys["dave"],)).rowcount
        conn.commit()
    finally:
        conn.close()
    assert removed == 2, "non-vacuity: dave's spend was not seeded"
    code, out = _main_out(ns, capsys, *argv)
    assert code == 0, out
    alone = json.loads(out)["milestones"]
    assert [row["costUSD"] for row in milestones] == [
        row["costUSD"] for row in alone], (
        "carol's milestones priced another account's spend")


@pytest.mark.parametrize("leaf", ["history", "blocks"])
def test_retired_only_historical_range_falls_back_to_retained_history(
    tmp_path, monkeypatch, capsys, leaf,
):
    """#1108 F5: range eligibility is part of the current-root-first
    selection. Failure it detects: `--since/--until` were applied after the
    current population was chosen, so a historical range only the retired
    root covers rendered empty, where `main` returns the retained rows."""
    ns, old_key, _new_key, _drain = _relocated_quota_store(tmp_path, monkeypatch)
    _seed_retired_only_weekly_cycle(ns, old_key)
    code, out = _main_out(
        ns, capsys, "codex", "quota", leaf, "--no-sync",
        "--since", "2026-07-13T09:00:00Z", "--until", "2026-07-13T11:00:00Z",
        "--json")
    assert code == 0, out
    payload = json.loads(out)
    rows = payload["windows" if leaf == "history" else "blocks"]
    assert rows, f"the retired-only range rendered empty: {payload!r}"
    assert {row["identity"]["sourceRootKey"] for row in rows} == {old_key}
    if leaf == "blocks":
        assert {row["resetAt"] for row in rows} == {RETIRED_ONLY_RESET}


# ── codex weekly --current-window T7: percent-breakdown stays byte-identical ──

#: Captured from the pre-change code (HEAD c7b463075, before the
#: baseline-to-block matcher was extracted), so the shared matcher is held to
#: the old inline match rather than to itself.
def _t7_payload() -> dict:
    def row(at, cumulative, five_hour, marginal, percent):
        return {"capturedAt": at, "cumulativeCostUSD": cumulative,
                "fiveHourPercentAtCrossing": five_hour,
                "marginalCostUSD": marginal, "percentThreshold": percent}
    return {
        "schemaVersion": 1, "source": "codex",
        "identity": {"limitId": "native-primary", "limitName": "Primary",
                     "logicalLimitKey": "limit-weekly", "observedSlot": "primary",
                     "source": "codex", "sourceRootKey": "root-weekly",
                     "windowMinutes": 10080},
        "weekStartDate": "2026-07-08", "weekEndDate": "2026-07-15",
        "weekStartAt": "2026-07-08T15:00:00Z", "weekEndAt": "2026-07-15T15:00:00Z",
        "milestones": [
            row("2026-07-15T10:00:00Z", 0.00225, 25.0, 0.00225, 11),
            row("2026-07-15T10:00:00Z", 0.00225, 25.0, 0, 12),
            row("2026-07-15T11:00:00Z", 0.00675, 30.0, 0.0045, 13),
            row("2026-07-15T11:00:00Z", 0.00675, 30.0, 0, 14),
            row("2026-07-15T11:00:00Z", 0.00675, 30.0, 0, 15),
            row("2026-07-15T11:00:00Z", 0.00675, 30.0, 0, 16),
        ],
        "generatedAt": "2026-07-15T12:00:00Z",
    }


_T7_EXPECTED = {"default": _t7_payload(), "reset-at": _t7_payload()}


def test_percent_breakdown_canonical_raw_mismatch_is_unchanged_by_the_shared_matcher(
    percent_breakdown_home,
):
    """T7. Failure it detects: extracting the baseline-to-block matcher that
    `codex weekly --current-window` shares changed which block
    `codex percent-breakdown` renders when the winning reading's raw reset
    differs from its canonical anchor (jitter), for the default path and for
    `--reset-at`."""
    cache_path = percent_breakdown_home / ".local" / "share" / "cctally" / "cache.db"
    with contextlib.closing(sqlite3.connect(cache_path)) as cache:
        # The jitter captures belong to the 15:00:00 window: canonical anchor
        # set, raw reset kept. The newest capture is jittered too, so the
        # winning baseline's raw reset differs from its canonical one.
        cache.execute(
            "UPDATE quota_window_snapshots SET canonical_resets_at_utc = ?"
            " WHERE source_path = '/codex/root-weekly/weekly-jitter.jsonl'",
            (RESET,))
        cache.execute(
            """INSERT INTO quota_window_snapshots
               (source, source_root_key, source_path, line_offset,
                captured_at_utc, observed_slot, logical_limit_key, limit_id,
                limit_name, window_minutes, used_percent, resets_at_utc,
                plan_type, individual_limit_json, reached_type,
                canonical_resets_at_utc)
               VALUES ('codex', 'root-weekly',
                       '/codex/root-weekly/weekly-jitter.jsonl', 25, ?,
                       'primary', 'limit-weekly', 'native-primary', 'Primary',
                       10080, 18.0, '2026-07-15T15:00:01Z', 'pro', NULL, NULL,
                       ?)""",
            (_iso(11, 30), RESET))
        cache.commit()
    payloads = {}
    for name, extra in (("default", ()), ("reset-at", ("--reset-at", RESET))):
        result = _run_percent_breakdown(
            percent_breakdown_home, "codex", "--speed", "standard", *extra, "--json")
        assert result.returncode == 0, result.stderr
        payloads[name] = json.loads(result.stdout)
    assert payloads == _T7_EXPECTED


# ── codex weekly --current-window (spec 2026-12-04, T1–T6) ──────────────────
#
# Real path: synthetic rollouts under a real CODEX_HOME, ingested by the real
# sync, then the command through the parsed dispatch (`main`), whose own sync
# pins and certifies the snapshot it reads.

CW_AS_OF = "2026-07-15T12:00:00.250Z"
CW_RESET = "2026-07-20T09:00:00Z"          # nominal start 2026-07-13T09:00Z
CW_U6 = ("No active Codex 7-day quota window. Codex records one with each "
         "request, so use Codex once and run this again.")
CW_W1 = ("cctally codex weekly: --current-window reports the whole current "
         "quota window, so it can't be combined with --since or --until.")
CW_W2 = ("cctally codex weekly: more than one Codex 7-day quota window is "
         "active. Choose one with --account, --root-key or --limit-key:")
CW_SELECTORS = ("cctally codex weekly: --root-key, --limit-key and --account "
                "work only with --current-window.")


def _cw_epoch(iso: str) -> int:
    return int(dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


class _CwRollout:
    """One synthetic Codex rollout: usage lines carry a rising cumulative
    total (duplicates are deduplicated), quota lines carry rate limits only."""

    def __init__(self, session: str, *, at: str = "2026-07-01T00:00:00Z",
                 model: str = "gpt-5") -> None:
        self.lines = [
            {"timestamp": at, "type": "session_meta",
             "payload": {"id": session, "cwd": "/w", "source": "cli"}},
        ]
        self.total = 0
        self.model(at, model)

    def model(self, at: str, model: str) -> "_CwRollout":
        self.lines.append({"timestamp": at, "type": "turn_context",
                           "payload": {"model": model, "turn_id": f"t{len(self.lines)}"}})
        return self

    def usage(self, at: str, input_tokens: int) -> "_CwRollout":
        self.total += input_tokens
        self.lines.append({"timestamp": at, "type": "event_msg", "payload": {
            "type": "token_count", "info": {
                "last_token_usage": {
                    "input_tokens": input_tokens, "cached_input_tokens": 0,
                    "output_tokens": 0, "reasoning_output_tokens": 0,
                    "total_tokens": input_tokens},
                "total_token_usage": {"total_tokens": self.total}}}})
        return self

    def quota(self, at: str, reset: str, used: float, *, slot: str = "secondary",
              limit_id: str = "codex", limit_name: "str | None" = None,
              extra_slot: "str | None" = None) -> "_CwRollout":
        window = {"resets_at": _cw_epoch(reset), "used_percent": used,
                  "window_minutes": 10_080}
        limits = {"limit_id": limit_id, "limit_name": limit_name, slot: window}
        if extra_slot is not None:
            limits[extra_slot] = dict(window)
        self.lines.append({"timestamp": at, "type": "event_msg",
                           "payload": {"rate_limits": limits}})
        return self

    def text(self) -> str:
        return "".join(json.dumps(line) + "\n" for line in self.lines)


def _cw_home(tmp_path, monkeypatch, homes: "dict[str, list[_CwRollout]]", *,
             as_of: str = CW_AS_OF):
    """Write each home's rollouts, point CODEX_HOME at all of them, and run
    one real sync. Returns ``(ns, {home name: source root key})``."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    update = sys.modules["_cctally_update"]
    monkeypatch.setattr(update, "_spawn_detached", lambda command: True)
    monkeypatch.setattr(update, "_spawn_detached_with_pid",
                        lambda command, **_kw: os.getpid())
    paths = []
    for name, rollouts in homes.items():
        home = tmp_path / name
        for index, rollout in enumerate(rollouts):
            target = home / "sessions" / "2026" / "07" / "14" / f"rollout-{index}.jsonl"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rollout.text(), encoding="utf-8")
        paths.append(str(home))
    monkeypatch.setenv("CODEX_HOME", ",".join(paths))
    monkeypatch.setenv("CCTALLY_AS_OF", as_of)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn, maintenance="caller")
        roots = {
            name: key
            for key, path in conn.execute(
                "SELECT source_root_key, canonical_root_path FROM codex_source_roots")
            for name in homes if path.endswith("/" + name)
        }
    finally:
        conn.close()
    assert set(roots) == set(homes), roots
    return ns, roots


def _cw_run(ns, capsys, *argv: str) -> "tuple[int, str, str]":
    capsys.readouterr()
    code = ns["main"](["codex", "weekly", "--current-window", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _cw_json(ns, capsys, *argv: str) -> dict:
    code, out, err = _cw_run(ns, capsys, "--json", "--speed", "standard", *argv)
    assert code == 0, err
    return json.loads(out)


def _cw_cost(ns, *input_tokens: int) -> float:
    return sum(ns["_calculate_codex_entry_cost"](
        "gpt-5", tokens, 0, 0, 0, speed="standard") for tokens in input_tokens)


def _cw_cache_exec(ns, sql: str, params=()) -> int:
    conn = ns["open_cache_db"]()
    try:
        changed = conn.execute(sql, params).rowcount
        conn.commit()
    finally:
        conn.close()
    return changed


def _cw_t1_rollout() -> _CwRollout:
    """Overlapping early-reset windows of one identity; the newest window's
    winning reading is an unchanged physical repeat 3600.5 s before as_of,
    with a later future capture. Each entry has a distinct power of ten."""
    return (
        _CwRollout("cw-t1")
        .quota("2026-07-11T10:00:00Z", "2026-07-17T09:00:00Z", 60.0)  # older window
        .usage("2026-07-13T08:59:59.500Z", 1)            # before start: out
        .usage("2026-07-13T09:00:00Z", 10)               # exactly at start
        .usage("2026-07-13T09:00:00.500Z", 100)          # just inside start
        .usage("2026-07-13T09:30:00Z", 1_000)            # before first capture
        .quota("2026-07-13T10:00:00Z", CW_RESET, 20.0)
        .quota("2026-07-15T10:30:00Z", CW_RESET, 41.6)
        .quota("2026-07-15T10:59:59.750Z", CW_RESET, 41.6)  # physical repeat
        .usage("2026-07-15T11:30:00Z", 10_000)           # after last capture
        .usage("2026-07-15T12:00:00.250Z", 100_000)      # exactly at as_of
        .usage("2026-07-15T12:00:00.750Z", 1_000_000)    # after as_of: out
        .quota("2026-07-15T12:30:00Z", CW_RESET, 45.0)   # future capture
    )


def test_current_window_selects_by_latest_reading_and_counts_the_closed_interval(
    tmp_path, monkeypatch, capsys,
):
    """T1 (A3, A4). Failures it detects: the wrong one of two overlapping
    windows selected; spend before the window start, after as_of, or inside
    only the older overlapping window counted, or an endpoint lost; freshness
    describing the future capture instead of the reading that supplies the
    percent; the hour boundary truncated (3600.5 s must be stale, 3600 s
    fresh); a `window` key leaking into plain `codex weekly --json`."""
    ns, roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_cw_t1_rollout()]})
    payload = _cw_json(ns, capsys)
    assert list(payload) == ["schemaVersion", "weekly", "totals", "window"]
    inside = (10, 100, 1_000, 10_000, 100_000)
    (row,) = payload["weekly"]
    assert row["week"] == "Jul 13, 2026"
    assert row["inputTokens"] == sum(inside) == payload["totals"]["inputTokens"]
    assert row["models"]["gpt-5"]["inputTokens"] == sum(inside)
    assert row["costUSD"] == pytest.approx(_cw_cost(ns, *inside), abs=1e-12)
    root = roots["home-a"]
    assert payload["window"] == {
        "startAt": "2026-07-13T09:00:00Z",
        "resetsAt": CW_RESET,
        "asOf": "2026-07-15T12:00:00.250000Z",
        "usedPercent": 41.6,
        "capturedAt": "2026-07-15T10:59:59.750000Z",
        "freshness": {
            "state": "stale", "source": "local-rollout",
            "capturedAt": "2026-07-15T10:59:59.750000Z",
            "ageSeconds": 3600, "staleAfterSeconds": 3600,
        },
        "identity": {
            "source": "codex", "sourceRootKey": root,
            "logicalLimitKey": json.dumps({
                "limitId": "codex", "observedSlot": "secondary",
                "source": "codex", "sourceRootKey": root,
                "windowMinutes": 10080}, separators=(",", ":")),
            "observedSlot": "secondary", "windowMinutes": 10080,
            "limitId": "codex", "limitName": None,
        },
    }
    code, out, err = _cw_run(ns, capsys, "-z", "Etc/UTC", "--speed", "standard")
    assert code == 0, err
    assert ("Codex Token Usage Report - Current Reset Window (Timezone: Etc/UTC)"
            in out)
    assert ("\n Window: Jul 13 09:00 → Jul 20 09:00 · 41% used "
            "(as of Jul 15 10:59)\n") in out
    assert "│ Window " in out and "│ Week " not in out

    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-15T11:59:59.750Z")
    fresh = _cw_json(ns, capsys)["window"]["freshness"]
    assert (fresh["state"], fresh["ageSeconds"]) == ("fresh", 3600)
    code, out, _err = _cw_run(ns, capsys, "-z", "Etc/UTC")
    assert code == 0 and "% used\n" in out and "(as of" not in out

    capsys.readouterr()
    assert ns["main"](["codex", "weekly", "--json"]) == 0
    assert "window" not in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("case", ["winner-nine-days-old", "fold-adopted-account"])
def test_current_window_reads_the_complete_quota_population(
    tmp_path, monkeypatch, capsys, case,
):
    """T1 population controls (R2). Failures they detect: a bounded
    observation load. (i) A winning capture nine days before as_of whose
    reset is still ahead must still select its window. (ii) A recent
    unattributed capture is attributed by the continuity fold to the account
    of an identified capture nine days old; only that account's spend may
    count, so dropping the old capture would change the owner and the spend."""
    rollout = _CwRollout("cw-population").quota(
        "2026-07-06T12:00:00Z", CW_RESET, 5.0)
    if case == "fold-adopted-account":
        rollout.quota("2026-07-15T11:00:00Z", CW_RESET, 33.0)
    rollout.usage("2026-07-14T10:00:00Z", 700).usage("2026-07-14T11:00:00Z", 9_000)
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    expected_tokens, captured = 9_700, "2026-07-06T12:00:00Z"
    if case == "fold-adopted-account":
        import _lib_accounts
        owner = _lib_accounts.account_key("codex", "acct-owner")
        other = _lib_accounts.account_key("codex", "acct-other")
        assert _cw_cache_exec(
            ns, "UPDATE quota_window_snapshots SET account_key = ?"
                " WHERE captured_at_utc = '2026-07-06T12:00:00Z'", (owner,)) == 1
        assert _cw_cache_exec(
            ns, "UPDATE codex_session_entries SET account_key = ?"
                " WHERE input_tokens = 700", (owner,)) == 1
        assert _cw_cache_exec(
            ns, "UPDATE codex_session_entries SET account_key = ?"
                " WHERE input_tokens = 9000", (other,)) == 1
        expected_tokens, captured = 700, "2026-07-15T11:00:00Z"
    payload = _cw_json(ns, capsys)
    assert payload["window"]["resetsAt"] == CW_RESET
    assert payload["window"]["capturedAt"] == captured
    assert payload["totals"]["inputTokens"] == expected_tokens


def test_1241_current_week_survives_the_retired_windows_expiry(
    tmp_path, monkeypatch, capsys,
):
    """A stale 99% report cannot hide the new week after the old reset."""
    rollout = _CwRollout("cw-expired").usage("2026-07-15T09:00:00Z", 50)
    rollout.quota("2026-07-14T10:00:00Z", CW_RESET, 10.0)
    rollout.quota("2026-07-15T11:00:00Z", "2026-07-15T11:30:00Z", 99.0)
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    window = _cw_json(ns, capsys)["window"]
    assert (window["resetsAt"], window["usedPercent"]) == (CW_RESET, 10.0)

@pytest.mark.parametrize("case", [
    "as-of-at-canonical-reset", "only-future", "not-yet-started"])
def test_current_window_without_an_active_window_exits_2(
    tmp_path, monkeypatch, capsys, case,
):
    """T2. Failures they detect: an
    off-by-one expiry (as_of equal to the canonical reset while the raw reset
    is 3 s later); a future capture treated as current; a reading whose window
    has not begun treated as the current one."""
    as_of = "2026-07-15T12:00:00Z"
    rollout = _CwRollout("cw-none").usage("2026-07-15T09:00:00Z", 50)
    if case == "as-of-at-canonical-reset":
        rollout.quota("2026-07-14T10:00:00Z", "2026-07-15T12:00:00Z", 10.0)
        rollout.quota("2026-07-15T11:00:00Z", "2026-07-15T12:00:03Z", 11.0)
    elif case == "only-future":
        rollout.quota("2026-07-15T13:00:00Z", CW_RESET, 10.0)
    else:
        rollout.quota("2026-07-15T11:00:00Z", "2026-07-22T13:00:00Z", 1.0)
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]}, as_of=as_of)
    if case == "as-of-at-canonical-reset":
        conn = ns["open_cache_db"]()
        try:
            anchors = {row[0] for row in conn.execute(
                "SELECT canonical_resets_at_utc FROM quota_window_snapshots")}
        finally:
            conn.close()
        assert anchors == {"2026-07-15T12:00:00Z"}, (
            f"non-vacuity: the jittered reset was not anchored: {anchors}")
    code, out, err = _cw_run(ns, capsys, "--json")
    assert (code, out) == (2, "")
    assert CW_U6 in err.splitlines()


def _cw_simple_rollout(session: str = "cw-simple", *, reset: str = CW_RESET,
                       used: float = 41.0, tokens: "tuple[int, ...]" = (300,),
                       model: str = "gpt-5") -> _CwRollout:
    rollout = _CwRollout(session, model=model).quota(
        "2026-07-15T10:00:00Z", reset, used)
    for index, count in enumerate(tokens):
        rollout.usage(f"2026-07-15T10:{10 + index:02d}:00Z", count)
    return rollout


@pytest.mark.parametrize("case", [
    "read-failure", "contended", "incomplete-walk", "finalization-debt"])
def test_current_window_refuses_an_untrustworthy_store_with_exit_3(
    tmp_path, monkeypatch, capsys, case,
):
    """T3. Failures they detect: a store or ingest failure masquerading as
    "no window" or rendering a partial or zero row — an accounting read that
    raises after a good open, a contended sync that never pinned, an
    incomplete walk (an orphan prune the walk refused), and persisted account
    finalization debt on the pinned snapshot."""
    homes = {"home-a": [_cw_simple_rollout()]}
    if case == "incomplete-walk":
        homes["home-b"] = [_cw_simple_rollout("cw-b")]
    ns, _roots = _cw_home(tmp_path, monkeypatch, homes)
    cache = sys.modules["_cctally_cache"]
    if case == "read-failure":
        analytics = sys.modules["_cctally_source_analytics"]

        def unreadable(*_a, **_k):
            raise analytics.QualifiedMetadataUnavailable("accounting unreadable")
        monkeypatch.setattr(
            analytics, "load_cached_rooted_codex_accounting_entries", unreadable)
        expected = "cctally codex weekly: Codex data could not be read: accounting unreadable"
    elif case == "contended":
        import _lib_cache_writer_lock
        monkeypatch.setattr(_lib_cache_writer_lock, "acquire_cache_writer_flocks",
                            lambda *_a, **_k: None)
        expected = "account attribution unavailable (cache required): concurrent ingest"
    elif case == "incomplete-walk":
        # home-b stays configured and recognizable, but the directory that
        # held its tracked rollout is gone: no deletion witness, so the walk
        # refuses the orphan prune and is not certified.
        import shutil
        shutil.rmtree(tmp_path / "home-b" / "sessions" / "2026" / "07" / "14")
        expected = "account attribution unavailable (cache required): ingest incomplete"
    else:
        real_pin = cache._CodexSnapshotPin.pin

        def pin_after_debt(self, **kwargs):
            # Inside the sync's flocks, after its last commit: debt the
            # snapshot must observe.
            conn = sqlite3.connect(kwargs["db_path"])
            try:
                cache.add_codex_finalization_debt(conn, attribution=True)
                conn.commit()
            finally:
                conn.close()
            return real_pin(self, **kwargs)
        monkeypatch.setattr(cache._CodexSnapshotPin, "pin", pin_after_debt)
        expected = ("account attribution unavailable (cache required): "
                    "account finalization pending")
    code, out, err = _cw_run(ns, capsys, "--json")
    assert (code, out) == (3, ""), err
    assert expected in err, err


def _cw_wrap_sync(ns, monkeypatch, after):
    """Wrap the sync the command calls; ``after(call_number)`` runs once the
    real sync returned (its pin taken, its writer flocks released)."""
    real = ns["sync_codex_cache"]
    calls = {"n": 0}

    def wrapped(conn, **kwargs):
        stats = real(conn, **kwargs)
        calls["n"] += 1
        after(calls["n"], kwargs)
        return stats
    monkeypatch.setitem(ns, "sync_codex_cache", wrapped)
    monkeypatch.setattr(sys.modules["cctally"], "sync_codex_cache", wrapped,
                        raising=False)
    return calls


def test_current_window_reads_the_snapshot_its_own_sync_pinned(
    tmp_path, monkeypatch, capsys,
):
    """T3b(a). Failure it detects: certification and reads done on a later
    generation than the one this command's sync completed — a writer that
    commits an in-window row, prune debt and account finalization debt after
    the sync released its locks must change neither the totals nor the
    certification (finalization debt on the read generation refuses, T3)."""
    ns, roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_cw_simple_rollout()]})
    cache = sys.modules["_cctally_cache"]
    cache_path = tmp_path / "data" / ".local" / "share" / "cctally" / "cache.db"

    def second_writer(_call, kwargs):
        assert kwargs.get("snapshot_pin") is not None
        assert kwargs["snapshot_pin"].snapshot is not None, "premise: pinned"
        with contextlib.closing(sqlite3.connect(cache_path)) as conn:
            conn.execute(
                """INSERT INTO codex_session_entries
                   (source_path, line_offset, timestamp_utc, session_id, model,
                    input_tokens, cached_input_tokens, output_tokens,
                    reasoning_output_tokens, total_tokens, source_root_key)
                   VALUES ('/late/rollout.jsonl', 1, '2026-07-15T10:30:00+00:00',
                           'late', 'gpt-5', 777, 0, 0, 0, 777, ?)""",
                (roots["home-a"],))
            conn.execute(
                "INSERT INTO codex_prune_debt (source_path, source_root_key,"
                " recorded_at_utc) VALUES ('/late/rollout.jsonl', ?, ?)",
                (roots["home-a"], "2026-07-15T10:30:00Z"))
            cache.add_codex_finalization_debt(conn, attribution=True)
            conn.commit()
        sync_pins.append(kwargs["snapshot_pin"])
    sync_pins: list = []
    _cw_wrap_sync(ns, monkeypatch, second_writer)
    # The sync must go through the discovery adapter (#789/#863 D12) in the
    # same role plain `codex weekly` uses, and still carry this command's
    # pin. Failure it detects: a refactor that drops the pin while routing
    # through the adapter would certify an unpinned (later-generation) read.
    adapter_calls: list = []
    real_discovery_sync = cache.discovery_sync

    def recording_discovery_sync(conn, provider, consumer, **kwargs):
        adapter_calls.append((provider, consumer, kwargs.get("role"),
                              kwargs.get("snapshot_pin")))
        return real_discovery_sync(conn, provider, consumer, **kwargs)
    monkeypatch.setattr(cache, "discovery_sync", recording_discovery_sync)
    quota = sys.modules["_cctally_quota"]
    certified_pins: list = []
    real_certify = quota._certify_current_window_snapshot

    def recording_certify(cache_mod, pin, stats):
        certified_pins.append(pin)
        return real_certify(cache_mod, pin, stats)
    monkeypatch.setattr(quota, "_certify_current_window_snapshot",
                        recording_certify)
    code, out, err = _cw_run(ns, capsys, "--json", "--speed", "standard")
    assert code == 0, err
    assert json.loads(out)["totals"]["inputTokens"] == 300
    assert len(certified_pins) == 1, certified_pins
    command_pin = certified_pins[0]
    assert adapter_calls == [("codex", "accounting", "one_shot", command_pin)]
    assert sync_pins == [command_pin]
    with contextlib.closing(sqlite3.connect(cache_path)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_session_entries WHERE input_tokens = 777"
        ).fetchone()[0] == 1, "non-vacuity: the late row was not committed"
        assert not cache.load_codex_finalization_debt(conn).empty, (
            "non-vacuity: the late finalization debt was not committed")


def test_snapshot_pin_repin_closes_the_earlier_snapshot(tmp_path):
    """Failure it detects: a second ``pin`` (a recovery re-run, or a
    multi-pass adapter sync if Codex discovery is ever engaged) leaving the
    first snapshot open — it would hold an old WAL read mark the command no
    longer reads, and a recovery would wait on it. Only the last pass's
    snapshot may survive."""
    load_script()
    cache = sys.modules["_cctally_cache"]
    db_path = tmp_path / "cache.db"
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE cache_meta (key TEXT)")
        conn.commit()
    pin = cache._CodexSnapshotPin()
    pin.pin(db_path=db_path, stats=None, scope=None)
    first = pin.snapshot
    assert first is not None, "premise: the first pin opened"
    pin.pin(db_path=db_path, stats=None, scope=None)
    second = pin.snapshot
    assert second is not None and second is not first
    with pytest.raises(sqlite3.ProgrammingError):
        first.execute("SELECT 1")
    assert second.execute("SELECT 1").fetchone() == (1,)
    pin.discard()
    assert pin.snapshot is None


def test_current_window_failure_after_the_pin_never_blocks_its_own_recovery(
    tmp_path, monkeypatch, capsys,
):
    """T3b(b). Failure it detects: a corruption-classified failure after the
    pin leaving this command's own snapshot open while the recovery wrapper
    drains the family (it would refuse, "still open in process", or wait on
    its own reader), and the re-run after a successful recovery not reaching
    exact totals. The recovery is stubbed to succeed so the second attempt
    runs: it re-syncs, re-pins and must render exactly the first totals."""
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_cw_simple_rollout()]})
    cache = sys.modules["_cctally_cache"]
    snapshots: list = []
    real_pin = cache._CodexSnapshotPin.pin

    def recording_pin(self, **kwargs):
        real_pin(self, **kwargs)
        snapshots.append(self.snapshot)
    monkeypatch.setattr(cache._CodexSnapshotPin, "pin", recording_pin)
    recoveries: list = []

    def recovered(exc, *, origin, active_conn=None):
        first = snapshots[0]
        try:
            first.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            snapshot_open = False
        else:
            snapshot_open = True
        recoveries.append({"origin": origin, "snapshot_open": snapshot_open})
        if active_conn is not None:
            active_conn.close()
        return True
    monkeypatch.setattr(cache, "_recover_corrupt_cache", recovered)

    def corrupt_once(call, _kwargs):
        if call == 1:
            raise sqlite3.DatabaseError("database disk image is malformed")
    calls = _cw_wrap_sync(ns, monkeypatch, corrupt_once)
    code, out, err = _cw_run(ns, capsys, "--json", "--speed", "standard")
    assert "still open in process" not in err, err
    assert "cannot verify" not in err, err
    assert recoveries == [{"origin": "codex.weekly.current_window",
                           "snapshot_open": False}], recoveries
    assert calls["n"] == 2, "the second attempt did not run"
    assert len(snapshots) == 2 and snapshots[0] is not None, snapshots
    assert code == 0, err
    assert json.loads(out)["totals"]["inputTokens"] == 300


def _cw_selector_lines(err: str) -> "list[str]":
    lines = err.splitlines()
    assert CW_W2 in lines, err
    return lines[lines.index(CW_W2) + 1:]


def _cw_selector_argv(line: str) -> "list[str]":
    import shlex
    return shlex.split(line.split("  # ", 1)[0])


def test_current_window_two_roots_are_ambiguous_and_root_key_selects_exactly(
    tmp_path, monkeypatch, capsys,
):
    """T4(a). Failures it detects: two roots' windows silently summed or one
    chosen arbitrarily; W2 lines that are identical or cannot be pasted back;
    cross-root spend leaking into the selected root's row."""
    import shlex
    ns, roots = _cw_home(tmp_path, monkeypatch, {
        "home-a": [_cw_simple_rollout("cw-a", tokens=(300,))],
        "home-b": [_cw_simple_rollout("cw-b", tokens=(5_000,))],
    })
    code, out, err = _cw_run(ns, capsys)
    assert (code, out) == (2, "")

    def key(root):
        return json.dumps({"limitId": "codex", "observedSlot": "secondary",
                           "source": "codex", "sourceRootKey": root,
                           "windowMinutes": 10080}, separators=(",", ":"))
    assert _cw_selector_lines(err) == [
        f"  --root-key {root} --limit-key {shlex.quote(key(root))}"
        f"  # resets {CW_RESET}"
        for root in sorted(roots.values())
    ]
    totals = {roots["home-a"]: 300, roots["home-b"]: 5_000}
    for line in _cw_selector_lines(err):
        argv = _cw_selector_argv(line)
        payload = _cw_json(ns, capsys, *argv)
        assert payload["totals"]["inputTokens"] == totals[argv[1]]
    payload = _cw_json(ns, capsys, "--root-key", roots["home-b"])
    assert payload["window"]["identity"]["sourceRootKey"] == roots["home-b"]
    assert payload["totals"]["inputTokens"] == 5_000


def test_current_window_falls_back_to_a_retained_root_waiting_on_prune_debt(
    tmp_path, monkeypatch, capsys,
):
    """T4(b), through the real relocation path. Failure it detects: the
    certification refusing pending prune debt, or the retained-root fallback
    lost at the activity step, so the active window of a relocated root whose
    rows still wait on the drain exits 2 or 3 instead of rendering it."""
    from test_source_aware_cli import _relocated_codex_store

    rollout = (_CwRollout("cw-reloc", at="2026-07-14T08:00:00Z")
               .quota("2026-07-14T09:00:00Z", CW_RESET, 41.0)
               .usage("2026-07-14T10:00:00Z", 400)
               .usage("2026-07-14T11:00:00Z", 20))
    ns, old_key, new_key, _drain = _relocated_codex_store(
        tmp_path, monkeypatch, as_of="2026-07-14T12:00:00Z", corpus=rollout.text())
    # The current root's copy of the window has expired; only the retained
    # root still holds an active one.
    assert _cw_cache_exec(
        ns, "UPDATE quota_window_snapshots SET resets_at_utc = ?,"
            " canonical_resets_at_utc = ? WHERE source_root_key = ?",
        ("2026-07-14T11:30:00Z", "2026-07-14T11:30:00Z", new_key)) >= 1
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("SELECT COUNT(*) FROM codex_prune_debt").fetchone()[0] > 0, (
            "non-vacuity: no prune debt is pending")
    finally:
        conn.close()
    payload = _cw_json(ns, capsys)
    assert payload["window"]["identity"]["sourceRootKey"] == old_key
    assert payload["window"]["resetsAt"] == CW_RESET
    assert payload["totals"]["inputTokens"] == 420


def _cw_register_accounts(ns, labels: "dict[str, str]") -> "dict[str, str]":
    """Real Codex accounts in the registry; ``labels`` maps a natural id to
    its label. Returns natural id -> account key."""
    import _cctally_journal as jr
    import _lib_accounts
    import _lib_journal as lj
    keys = {}
    for natural, label in labels.items():
        keys[natural] = _lib_accounts.account_key("codex", natural)
        jr.append_record(lj.make_account_observe(
            at="2026-07-01T00:00:00Z", account_key=keys[natural], provider="codex",
            natural_id=natural, email=f"{natural}@x.com", plan_type="plus",
            label=label, label_source="auto"))
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    return keys


def _cw_account_store(tmp_path, monkeypatch, *, second_window: bool,
                      labels: "dict[str, str]"):
    """Register ``labels`` (natural id -> label), then one root. Window A (reset CW_RESET) is account A's; with
    ``second_window`` an unattributed window (a later reset) is active too.
    Spend: A 300 standard + 60 000 Spark, B 5 000, unattributed 40."""
    import _lib_accounts
    rollout = _CwRollout("cw-acct").quota("2026-07-15T09:00:00Z", CW_RESET, 41.0)
    if second_window:
        rollout.quota("2026-07-15T09:05:00Z", "2026-07-21T09:00:00Z", 12.0,
                      slot="primary")
    (rollout.usage("2026-07-15T10:00:00Z", 300)
            .usage("2026-07-15T10:01:00Z", 5_000)
            .usage("2026-07-15T10:02:00Z", 40)
            .model("2026-07-15T10:03:00Z", "gpt-5.3-codex-spark")
            .usage("2026-07-15T10:04:00Z", 60_000))
    ns, roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    _cw_register_accounts(ns, labels)
    account_a = _lib_accounts.account_key("codex", "acct-a")
    account_b = _lib_accounts.account_key("codex", "acct-b")
    assert _cw_cache_exec(
        ns, "UPDATE quota_window_snapshots SET account_key = ?"
            " WHERE resets_at_utc = ?", (account_a, CW_RESET)) == 1
    for tokens, account in ((300, account_a), (60_000, account_a), (5_000, account_b)):
        assert _cw_cache_exec(
            ns, "UPDATE codex_session_entries SET account_key = ?"
                " WHERE input_tokens = ?", (account, tokens)) == 1
    return ns, roots, account_a, account_b


def test_current_window_account_candidates_round_trip_and_scope_strictly(
    tmp_path, monkeypatch, capsys,
):
    """T4(c). Failures it detects: W2 lines for two accounts on one root and
    limit that cannot select their own candidate (the full key and
    `unattributed` must round-trip, even when another account's label equals
    the full key); `--account <label>` counting foreign-account, unattributed
    or separate-pool spend; the R8 label comment missing at two real
    accounts."""
    import _lib_accounts
    # Account B's label is account A's full key: only the exact-key path
    # resolves A's printed selector to A.
    ns, roots, account_a, account_b = _cw_account_store(
        tmp_path, monkeypatch, second_window=True, labels={
            "acct-a": "carol",
            "acct-b": _lib_accounts.account_key("codex", "acct-a")})
    code, out, err = _cw_run(ns, capsys)
    assert (code, out) == (2, "")
    lines = _cw_selector_lines(err)
    assert len(lines) == 2
    by_account = {}
    for line in lines:
        argv = _cw_selector_argv(line)
        assert argv[0] == "--root-key" and argv[4] == "--account", line
        by_account[argv[5]] = line
    assert set(by_account) == {account_a, "unattributed"}
    assert by_account[account_a].endswith(f"  # resets {CW_RESET}, carol")
    assert by_account["unattributed"].endswith(
        "  # resets 2026-07-21T09:00:00Z, Unattributed")
    expected = {account_a: 300, "unattributed": 40}
    for account, line in by_account.items():
        payload = _cw_json(ns, capsys, *_cw_selector_argv(line))
        assert payload["totals"]["inputTokens"] == expected[account], line
    payload = _cw_json(ns, capsys, "--account", "carol")
    assert payload["totals"]["inputTokens"] == 300
    assert payload["window"]["identity"]["accountKey"] == account_a


@pytest.mark.parametrize("registered", [1, 2], ids=["one-real-account", "two-real-accounts"])
def test_current_window_unique_account_window_counts_only_that_account(
    tmp_path, monkeypatch, capsys, registered,
):
    """T4(d, g). Failures they detect: a uniquely selected real-account
    window (no `--account`) counting foreign-account or unattributed spend;
    R8 decoration (`identity.accountKey`) appearing at one real account."""
    ns, _roots, account_a, _account_b = _cw_account_store(
        tmp_path, monkeypatch, second_window=False,
        labels={"acct-a": "carol", "acct-b": "dave"}
        if registered == 2 else {"acct-a": "carol"})
    payload = _cw_json(ns, capsys)
    assert payload["totals"]["inputTokens"] == 300
    identity = payload["window"]["identity"]
    assert identity.get("accountKey") == (account_a if registered == 2 else None)
    assert ("accountKey" in identity) == (registered == 2)


def test_current_window_one_real_account_ambiguity_has_no_label_comment(
    tmp_path, monkeypatch, capsys,
):
    """T4(g). Failure it detects: R8 decoration in the W2 listing at one real
    account (a lone `unattributed` bucket never opens the gate), while the
    `--account` selector itself stays, because the candidates differ by
    account."""
    ns, _roots, account_a, _account_b = _cw_account_store(
        tmp_path, monkeypatch, second_window=True, labels={"acct-a": "carol"})
    code, out, err = _cw_run(ns, capsys)
    assert (code, out) == (2, "")
    lines = _cw_selector_lines(err)
    assert len(lines) == 2
    assert all(" --account " in line for line in lines)
    assert sorted(line.rsplit("  # resets ", 1)[1] for line in lines) == [
        CW_RESET, "2026-07-21T09:00:00Z"]
    assert not any("carol" in line or "Unattributed" in line for line in lines)


@pytest.mark.parametrize("keyed", [False, True], ids=["label-only", "keyed"])
def test_current_window_model_pool_window_counts_only_its_pool(
    tmp_path, monkeypatch, capsys, keyed,
):
    """T4(e). Failure it detects: standard spend counted in a model-pool
    (Spark) window, for a window identified only by its `limit_name` label
    (no `modelPool` key) and for a keyed one. No standard window is active,
    so the model-pool window is the sole candidate."""
    rollout = (_CwRollout("cw-pool")
               .usage("2026-07-15T09:00:00Z", 300))
    if not keyed:
        rollout.quota("2026-07-15T09:10:00Z", CW_RESET, 7.0, slot="primary",
                      limit_id="codex_bengalfox", limit_name="GPT-5.3-Codex-Spark")
    rollout.model("2026-07-15T09:20:00Z", "gpt-5.3-codex-spark")
    rollout.usage("2026-07-15T09:30:00Z", 20)
    if keyed:
        rollout.quota("2026-07-15T09:40:00Z", CW_RESET, 7.0, slot="primary",
                      limit_id="codex_bengalfox")
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    payload = _cw_json(ns, capsys)
    identity = payload["window"]["identity"]
    assert ('"modelPool"' in identity["logicalLimitKey"]) == keyed
    assert payload["totals"]["inputTokens"] == 20
    assert list(payload["weekly"][0]["models"]) == ["gpt-5.3-codex-spark"]


def test_current_window_same_root_slots_differ_by_limit_key(
    tmp_path, monkeypatch, capsys,
):
    """T4(f). Failure it detects: two same-root windows with the same limit id
    and reset but different slots listed with indistinguishable selectors."""
    rollout = _CwRollout("cw-slots").quota(
        "2026-07-15T10:00:00Z", CW_RESET, 41.0, slot="primary",
        extra_slot="secondary").usage("2026-07-15T10:05:00Z", 300)
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    code, out, err = _cw_run(ns, capsys)
    assert (code, out) == (2, "")
    lines = _cw_selector_lines(err)
    limit_keys = {_cw_selector_argv(line)[3] for line in lines}
    assert len(lines) == 2 and len(limit_keys) == 2
    assert {json.loads(key)["observedSlot"] for key in limit_keys} == {
        "primary", "secondary"}
    for line in lines:
        assert _cw_json(ns, capsys, *_cw_selector_argv(line))[
            "totals"]["inputTokens"] == 300


@pytest.mark.parametrize("alias", [("codex", "weekly"), ("codex-weekly",)])
def test_current_window_empty_window_renders_one_zero_row_on_both_aliases(
    tmp_path, monkeypatch, capsys, alias,
):
    """T5. Failures it detects: an active window with no accounting rendering
    no row (or the no-data sentinel) instead of one zero row with the
    observed percent (a valid observed 0); the flag missing or behaving
    differently on the flat `codex-weekly` alias."""
    rollout = (_CwRollout("cw-empty")
               .usage("2026-07-12T10:00:00Z", 900)          # before the window
               .quota("2026-07-15T11:30:00Z", CW_RESET, 0.0))
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    capsys.readouterr()
    assert ns["main"]([*alias, "--current-window", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    (row,) = payload["weekly"]
    assert row["week"] == "Jul 13, 2026"
    assert (row["inputTokens"], row["totalTokens"], row["costUSD"], row["models"]) == (
        0, 0, 0.0, {})
    assert payload["totals"]["totalTokens"] == 0
    assert payload["window"]["usedPercent"] == 0.0
    assert ns["main"]([*alias, "--current-window", "-z", "Etc/UTC"]) == 0
    out = capsys.readouterr().out
    assert "Codex Token Usage Report - Current Reset Window (Timezone: Etc/UTC)" in out
    assert "\n Window: Jul 13 09:00 → Jul 20 09:00 · 0% used\n" in out
    assert "│ Window " in out


@pytest.mark.parametrize("argv,message", [
    (("--current-window", "--since", "2026-07-13"), CW_W1),
    (("--current-window", "--until", "2026-07-20"), CW_W1),
    (("--root-key", "root-a"), CW_SELECTORS),
    (("--limit-key", "limit-a"), CW_SELECTORS),
    (("--account", "carol"), CW_SELECTORS),
])
def test_current_window_flag_conflicts_exit_2_before_any_sync(
    tmp_path, monkeypatch, capsys, argv, message,
):
    """T6. Failures it detects: `--since`/`--until` silently intersected
    with the window, and selectors that silently do nothing without the
    flag; either refusal reaching the sync."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)

    def no_sync(*_a, **_k):
        raise AssertionError("the sync ran")
    monkeypatch.setitem(ns, "sync_codex_cache", no_sync)
    monkeypatch.setitem(ns, "get_codex_entries", no_sync)
    capsys.readouterr()
    code = ns["main"](["codex", "weekly", *argv, "--json"])
    captured = capsys.readouterr()
    assert (code, captured.out) == (2, "")
    assert message in captured.err.splitlines()


def test_current_window_prints_the_sync_warnings_plain_weekly_prints(
    tmp_path, monkeypatch, capsys,
):
    """Failure it detects: `--current-window` silently dropping the one-shot
    warnings plain `codex weekly` prints after its sync — compressed rollouts
    that could not be read (their spend is missing from the row) and history
    maintenance continuing in the background."""
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_cw_simple_rollout()]})
    cache = sys.modules["_cctally_cache"]
    monkeypatch.setattr(cache, "_DECODER_WARNING_EMITTED", False)
    monkeypatch.setattr(cache, "_MAINTENANCE_NOTE_EMITTED", False)
    real = ns["sync_codex_cache"]

    def degraded(conn, **kwargs):
        stats = real(conn, **kwargs)
        stats.container_skipped = {**stats.container_skipped,
                                   "decoder-unavailable": 1}
        stats.drain_requested = (cache.CODEX_REPLAY_DRAIN_COMMAND,)
        return stats
    monkeypatch.setitem(ns, "sync_codex_cache", degraded)
    monkeypatch.setattr(sys.modules["cctally"], "sync_codex_cache", degraded,
                        raising=False)
    code, out, err = _cw_run(ns, capsys, "--json", "--speed", "standard")
    assert code == 0, err
    assert json.loads(out)["totals"]["inputTokens"] == 300
    lines = err.splitlines()
    assert cache.CODEX_COMPRESSED_DECODER_WARNING in lines, err
    assert cache.CODEX_MAINTENANCE_DEFERRED_MESSAGE in lines, err


def test_current_window_prefers_the_standard_window_over_a_model_pool_window(
    tmp_path, monkeypatch, capsys,
):
    """Failure it detects: a standard and a model-pool (Spark) 7-day window
    active on one root reported as ambiguous, the pool window selected, or
    the standard row counting the pool's spend."""
    rollout = (_CwRollout("cw-both")
               .quota("2026-07-15T09:00:00Z", CW_RESET, 41.0)
               .quota("2026-07-15T09:01:00Z", CW_RESET, 7.0, slot="primary",
                      limit_id="codex_bengalfox",
                      limit_name="GPT-5.3-Codex-Spark")
               .usage("2026-07-15T09:10:00Z", 300)
               .model("2026-07-15T09:20:00Z", "gpt-5.3-codex-spark")
               .usage("2026-07-15T09:30:00Z", 20))
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    payload = _cw_json(ns, capsys)
    identity = payload["window"]["identity"]
    assert identity["limitId"] == "codex", identity
    assert '"modelPool"' not in identity["logicalLimitKey"], identity
    assert payload["window"]["usedPercent"] == 41.0
    assert payload["totals"]["inputTokens"] == 300
    assert list(payload["weekly"][0]["models"]) == ["gpt-5"]


def test_current_window_rejects_an_unknown_zone_before_any_sync(
    tmp_path, monkeypatch, capsys,
):
    """Failure it detects: an invalid `--timezone` with `--current-window`
    rendering in another zone, crashing, or reaching the sync instead of the
    exit-1 zone refusal."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)

    def no_sync(*_a, **_k):
        raise AssertionError("the sync ran")
    monkeypatch.setitem(ns, "sync_codex_cache", no_sync)
    monkeypatch.setattr(sys.modules["cctally"], "sync_codex_cache", no_sync,
                        raising=False)
    code, out, err = _cw_run(ns, capsys, "-z", "Not/AZone")
    assert (code, out) == (1, "")
    assert ("Error: --timezone must be a valid IANA zone, got 'Not/AZone'"
            in err.splitlines()), err


def test_current_window_breakdown_prices_each_model_from_its_entries(
    tmp_path, monkeypatch, capsys,
):
    """Failure it detects: `--current-window --breakdown` showing a model's
    USD that is not the sum of its own entries priced at that model's rate
    (one model's rate applied to another, or spend moved between models)."""
    import re
    usage = {"gpt-5": (1_000_000, 2_000_000), "gpt-5-mini": (4_000_000,)}
    rollout = _CwRollout("cw-breakdown").quota(
        "2026-07-15T09:00:00Z", CW_RESET, 41.0)
    minute = 10
    for model, counts in usage.items():
        rollout.model(f"2026-07-15T09:{minute:02d}:00Z", model)
        for count in counts:
            minute += 1
            rollout.usage(f"2026-07-15T09:{minute:02d}:00Z", count)
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    code, out, err = _cw_run(ns, capsys, "--breakdown", "--speed", "standard",
                             "-z", "Etc/UTC")
    assert code == 0, err
    expected = {
        model: sum(ns["_calculate_codex_entry_cost"](
            model, count, 0, 0, 0, speed="standard") for count in counts)
        for model, counts in usage.items()
    }
    assert len({f"{cost:.2f}" for cost in expected.values()}) == 2, (
        "premise: the two models' USD differ", expected)
    # A breakdown row is told apart by its token total (the wide table may
    # ellipsize a long model name).
    assert len({sum(counts) for counts in usage.values()}) == 2, "premise"
    for model, cost in expected.items():
        tokens = f" {sum(usage[model]):,} "
        lines = [line for line in out.splitlines()
                 if re.search(r"(\u2514\u2500|\|_)", line) and tokens in line]
        if len(lines) != 1:
            pytest.fail(f"{model}: no single breakdown row\n{out}")
        assert model[:5] in lines[0], (model, lines[0])
        assert f"${cost:.2f}" in lines[0], (model, lines[0])


@pytest.mark.timeout(240)
@pytest.mark.parametrize("current_window", [False, True],
                         ids=["plain-weekly", "current-window"])
def test_current_window_sync_keeps_the_off_hook_defer_only_contract(
    tmp_path, monkeypatch, capsys, current_window,
):
    """T3b(c), on the #1076 off-hook fixture. Failure it detects: the
    current-window sync's passive pin installing a read policy (or otherwise
    changing what the sync's auto reconcile does), so the pending Claude
    observation consumed inside that reconcile records or dispatches a Codex
    budget crossing, or nests a Codex sync, reconcile or ingest-lock attempt,
    where plain `codex weekly`'s sync defers every Codex reader."""
    from test_codex_quota_alert_axes import (
        _assert_nothing_nested,
        _codex_budget_rows,
        _codex_dispatches,
        _nesting_seams,
        _off_hook_store,
    )

    fx = _off_hook_store(tmp_path, monkeypatch, obligation=False,
                         uncertified_row=True, full_codex_budget=False)
    ns, cache, now = fx["ns"], fx["cache"], fx["now"]
    monkeypatch.setenv("CCTALLY_AS_OF", now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    seen = _nesting_seams(monkeypatch, fx)
    pins: list = []
    real_pin = cache._CodexSnapshotPin.pin

    def recording_pin(self, **kwargs):
        pins.append(cache._active_codex_read_policy())
        return real_pin(self, **kwargs)
    monkeypatch.setattr(cache._CodexSnapshotPin, "pin", recording_pin)
    argv = ["codex", "weekly", "--json"]
    if current_window:
        argv.append("--current-window")
    capsys.readouterr()
    code = ns["main"](argv)
    out = capsys.readouterr().out
    assert code in ((0, 2, 3) if current_window else (0,)), code
    assert code == 0 or out == ""
    assert pins == ([None] if current_window else []), (
        "the pin ran under a read policy, or was taken outside the "
        "current-window sync", pins)
    assert seen["dollarAxes"] > 0, ("premise: the observation was consumed "
                                    "inside the sync's reconcile", seen)
    _assert_nothing_nested(seen)
    assert seen["deferrals"] == [("codex_budget:*", "off_hook_unpinned")], (
        seen["deferrals"])
    assert _codex_budget_rows(ns) == []
    assert _codex_dispatches(fx["dispatched"]) == []
    assert cache._active_codex_read_policy() is None


# ── #1195 T8: a Codex command meeting a Claude busy through a replay ────────

_T8_TOTALS = "Codex totals are unavailable because cache.db stayed busy; try again."
_T8_QUOTA_ROUTES = {
    # The automatic post-unlock reconciliation of the report's Codex sync.
    "codex-daily": (["codex-daily", "--json"], _T8_TOTALS),
    # The explicit reconciliation alone (no Codex sync).
    "quota-history": (["codex", "quota", "history", "--no-sync", "--json"],
                      None),
}


class _T8KeepsClaudeCost:
    """The #1076 fixture's monkeypatch, minus its stubbed Claude cost read:
    the replayed Claude cost sync must really read (and sync) cache.db."""

    def __init__(self, monkeypatch) -> None:
        self._mp = monkeypatch

    def setitem(self, mapping, name, value):
        if name != "_sum_cost_for_range":
            self._mp.setitem(mapping, name, value)

    def __getattr__(self, name):
        return getattr(self._mp, name)


def _t8_replay_store(tmp_path, monkeypatch, pending: str):
    """The #1076 armed quota store with a stale quota certificate (so a
    reconciliation applies a pass) and one pending Claude record: a
    `sync_week` operation, or an observation crossing weekly milestones.
    New Claude transcript lines give the replay's Claude sync a walk.
    Returns ``(ns, cache, jr, now)``."""
    import _lib_journal as jl
    from test_codex_quota_alert_axes import _off_hook_store
    from helpers.quota_projection_dump import (
        append_one_observation_to_live_window)
    from test_901_sync_transactions import _claude_line

    fx = _off_hook_store(tmp_path, _T8KeepsClaudeCost(monkeypatch),
                         obligation=False,
                         uncertified_row=False, full_codex_budget=False)
    ns, cache, jr, now = fx["ns"], fx["cache"], fx["jr"], fx["now"]
    monkeypatch.setenv("CCTALLY_AS_OF", now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    # Drain the fixture's own Claude observation, then stale the quota
    # certificate so the command's reconciliation applies a pass.
    assert jr.run_stats_ingest(mode="opportunistic").ran
    append_one_observation_to_live_window(ns)
    if pending == "sync-week-op":
        jr.append_record(jl.make_op(
            at=now.strftime("%Y-%m-%dT%H:%M:%SZ"), src="sync-week",
            payload={"kind": "sync_week", "week_start": None,
                     "week_end": None, "week_start_name": None,
                     "mode": "auto", "offline": False, "project": None}))
    else:
        resets = int((now - dt.timedelta(minutes=1)
                      + dt.timedelta(days=3)).timestamp())
        jr.append_record(jl.make_obs(
            at=now.strftime("%Y-%m-%dT%H:%M:%SZ"), src="record-usage",
            provider="claude",
            payload={"weekly_percent": 43.5, "source": "statusline",
                     "resets_at": resets}))
    config = tmp_path / "claude-config"
    projects = config / "projects" / "-synthetic-1195"
    projects.mkdir(parents=True)
    with (projects / "t8.jsonl").open("w", encoding="utf-8") as fh:
        for number in range(1, 3):
            fh.write(_claude_line("t8", number, f"t8 line {number}"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    return ns, cache, jr, now


def _t8_hold_at_replay(monkeypatch, ns, writer) -> list:
    """The competitor takes cache.db as a replayed Claude cost sync begins
    (the `sync_week` fold or the milestone cost sync, each re-entering
    `cmd_sync_week` with the cycle connection). Records each replay's
    exception type name (None on success)."""
    replays: list = []
    real_sync_week = ns["cmd_sync_week"]

    def replayed_claude_sync(*args, **kwargs):
        if kwargs.get("conn") is None:
            return real_sync_week(*args, **kwargs)
        writer.hold()
        try:
            result = real_sync_week(*args, **kwargs)
        except BaseException as exc:
            replays.append(type(exc).__name__)
            raise
        replays.append(None)
        return result

    monkeypatch.setitem(ns, "cmd_sync_week", replayed_claude_sync)
    return replays


@pytest.mark.timeout(240)
@pytest.mark.parametrize("mode", ["whole_call", "release_at_first_busy"])
@pytest.mark.parametrize("pending", ["sync-week-op", "milestone-obs"])
@pytest.mark.parametrize("route", sorted(_T8_QUOTA_ROUTES))
def test_1195_t8_a_codex_command_refuses_a_claude_busy_in_its_replay(
    tmp_path, monkeypatch, capsys, route, pending, mode,
):
    """#1195 T8 (A9, R-c). The Codex command's reconciliation takes its
    applying path (a stale quota certificate) and replays a pending Claude
    `sync_week` operation, or a Claude observation crossing a weekly
    milestone, whose Claude sync meets a competitor holding cache.db.
    Detects: that Claude busy escaping the Codex boundary as `Error: database
    is locked` (rc 1); the milestone cost sync swallowing it so the command
    renders totals after the competitor lets go; and the Codex boundary's
    report-owned mark leaking past the command."""
    from test_901_sync_transactions import (
        _1195_spy_cache_connections, _busy_cache_policy, _CacheWriter,
        _StatementSpy)
    import _cctally_core

    ns, cache, _jr, _now = _t8_replay_store(tmp_path, monkeypatch, pending)
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, 300)
    writer = _CacheWriter(_cctally_core.CACHE_DB_PATH)
    if mode == "release_at_first_busy":
        spy.on_busy = writer.release
    replays = _t8_hold_at_replay(monkeypatch, ns, writer)
    argv, sentence = _T8_QUOTA_ROUTES[route]
    if sentence is None:
        sentence = cache.CODEX_QUOTA_BUSY_MESSAGE
    capsys.readouterr()
    try:
        code = ns["main"](argv)
        captured = capsys.readouterr()
    finally:
        writer.close()
    assert replays, "premise: the reconciliation replayed no Claude sync"
    assert replays[0] == "ClaudeCacheBusy", replays
    assert (code, captured.out) == (3, ""), (code, captured.out, captured.err)
    assert captured.err.strip().splitlines()[-1] == sentence, captured.err
    assert cache.is_report_owned() is False
    assert cache._active_codex_read_policy() is None


# ── #1195 T10 (Codex routes): a busy inside the correction-recovery retry ──


def _t10_retry_seam(monkeypatch, jr, retry_error=None) -> dict:
    """The first authoritative attempt raises a recovery-eligible correction
    signal and recovery succeeds at once, so the single correction-recovery
    retry runs the real cycle (or raises ``retry_error``). Records the
    attempts, the recoveries and what `run_stats_ingest` raised."""
    seen = {"attempts": [], "recovered": 0, "raised": []}
    real_once = jr._run_stats_ingest_once
    real_ingest = jr.run_stats_ingest

    def once(**kwargs):
        authoritative = kwargs.get("mode") == "authoritative"
        seen["attempts"].append(kwargs.get("mode"))
        if authoritative and seen["recovered"] == 0:
            raise jr.CorrectionRebuildRequired(
                "#1195 T10 correction signal", recovery_eligible=True)
        if authoritative and retry_error is not None:
            raise retry_error
        return real_once(**kwargs)

    def recover(signal, **kwargs):
        seen["recovered"] += 1

    def ingest(**kwargs):
        try:
            return real_ingest(**kwargs)
        except BaseException as exc:
            seen["raised"].append(exc)
            raise

    monkeypatch.setattr(jr, "_run_stats_ingest_once", once)
    monkeypatch.setattr(jr, "_recover_completed_correction", recover)
    monkeypatch.setattr(jr, "run_stats_ingest", ingest)
    return seen


@pytest.mark.timeout(240)
@pytest.mark.parametrize("retry", ["claude-busy", "unrelated"])
@pytest.mark.parametrize("route", sorted(_T8_QUOTA_ROUTES))
def test_1195_t10_a_codex_command_refuses_a_busy_in_the_recovery_retry(
    tmp_path, monkeypatch, capsys, route, retry,
):
    """#1195 T10 (A1, A9), the Codex routes. The reconciliation's single
    correction-recovery retry replays a pending Claude `sync_week` operation
    whose Claude sync meets a competitor holding cache.db; the retry wraps
    the busy as `CorrectionRecoveryError`. Detects: the Codex boundary not
    recognizing the typed busy in the explicit cause chain, so the command
    exits 1 with the recovery guidance instead of its busy sentence; and an
    unrelated retry failure being re-typed as a busy."""
    from test_901_sync_transactions import _busy_cache_policy, _CacheWriter
    import _cctally_core

    ns, cache, jr, _now = _t8_replay_store(tmp_path, monkeypatch,
                                           "sync-week-op")
    _busy_cache_policy(monkeypatch, 300)
    writer = _CacheWriter(_cctally_core.CACHE_DB_PATH)
    replays = _t8_hold_at_replay(monkeypatch, ns, writer)
    seen = _t10_retry_seam(
        monkeypatch, jr,
        None if retry == "claude-busy"
        else sqlite3.OperationalError("disk I/O error"))
    argv, sentence = _T8_QUOTA_ROUTES[route]
    if sentence is None:
        sentence = cache.CODEX_QUOTA_BUSY_MESSAGE
    capsys.readouterr()
    try:
        code = ns["main"](argv)
        captured = capsys.readouterr()
    finally:
        writer.close()
    assert seen["recovered"] == 1, seen
    assert seen["attempts"].count("authoritative") == 2, seen
    wrapped = [exc for exc in seen["raised"]
               if isinstance(exc, jr.CorrectionRecoveryError)]
    assert len(wrapped) == 1, seen["raised"]
    busy = cache.find_cache_busy_cause(wrapped[0])
    last = captured.err.strip().splitlines()[-1]
    if retry == "claude-busy":
        assert replays == ["ClaudeCacheBusy"], replays
        assert type(busy).__name__ == "ClaudeCacheBusy", busy
        assert (code, captured.out, last) == (3, "", sentence), captured.err
    else:
        assert busy is None and replays == []
        assert (code, captured.out) == (1, ""), (code, captured.err)
        assert last.startswith("Error: ") and (
            "single correction-recovery retry failed: disk I/O error"
            in last), last
    assert cache.is_report_owned() is False


_T8_OTHER_ROUTES = {
    # load_codex_current_window_report's pinned sync.
    "codex-weekly-current-window": ["codex", "weekly", "--current-window",
                                    "--json"],
    # load_qualified_codex_entries (project attribution).
    "project-codex": ["project", "--source", "codex", "--json"],
    # load_codex_accounting_entries (unqualified accounting).
    "range-cost-codex": ["range-cost", "--source", "codex",
                         "-s", "2026-06-01T00:00:00Z",
                         "-e", "2026-07-02T00:00:00Z"],
    # cmd_source_report --sync-current: its sync plus explicit reconcile.
    "report-codex-sync-current": ["report", "--source", "codex",
                                  "--sync-current", "--json"],
}


@pytest.mark.timeout(240)
@pytest.mark.parametrize("route", sorted(_T8_OTHER_ROUTES))
def test_1195_t8_every_codex_totals_boundary_refuses_a_replayed_claude_busy(
    tmp_path, monkeypatch, capsys, route,
):
    """#1195 T8, the other Codex totals boundaries (6.14): each one's sync
    reconciles, replays a pending Claude `sync_week` operation and meets a
    competitor holding cache.db. Detects a boundary that still catches only
    `CodexCacheBusy`, so the Claude busy escapes as `Error: database is
    locked` (rc 1) or is rendered as unavailable metadata or quota."""
    from test_901_sync_transactions import _busy_cache_policy, _CacheWriter
    import _cctally_core

    ns, cache, _jr, _now = _t8_replay_store(tmp_path, monkeypatch,
                                            "sync-week-op")
    _busy_cache_policy(monkeypatch, 300)
    writer = _CacheWriter(_cctally_core.CACHE_DB_PATH)
    replays = _t8_hold_at_replay(monkeypatch, ns, writer)
    capsys.readouterr()
    try:
        code = ns["main"](_T8_OTHER_ROUTES[route])
        captured = capsys.readouterr()
    finally:
        writer.close()
    assert replays == ["ClaudeCacheBusy"], (replays, captured.err)
    assert (code, captured.out) == (3, ""), (code, captured.out, captured.err)
    assert captured.err.strip().splitlines()[-1] == _T8_TOTALS, captured.err
    assert cache.is_report_owned() is False
