"""Provider-native Codex dashboard read model contracts for #294 S4."""
from __future__ import annotations

import importlib
import dataclasses
import datetime as dt
import json
import pathlib
import sqlite3

import _lib_snapshot_cache
import shutil
import re
import sys
from collections.abc import Mapping
import types
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from _cctally_dashboard_sources import (
    DashboardReadContext,
    build_codex_source_state,
    codex_projection_coherence,
    refresh_codex_source_clock,
    resolve_dashboard_source_semantics,
)
from conftest import load_script, redirect_paths
from _lib_dashboard_sources import SOURCE_SCHEMA_VERSION, CapabilityRecord
from _lib_quota import QuotaObservation, QuotaWindowIdentity


UTC = dt.timezone.utc
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CORPUS = REPO_ROOT / "tests" / "fixtures" / "codex-parity" / "v1" / "rollouts"
START = dt.datetime(2026, 7, 1, tzinfo=UTC)
NOW = dt.datetime(2026, 7, 20, tzinfo=UTC)


def _quota_observation(
    *,
    root: str,
    window_minutes: int,
    resets_at: dt.datetime,
    captured_at: dt.datetime = NOW - dt.timedelta(minutes=10),
    limit_name: str | None = None,
    logical_limit_key: str = "limit",
    observed_slot: str = "primary",
    used_percent: float = 25.0,
    account_key: str | None = None,
    line_offset: int = 1,
) -> QuotaObservation:
    return QuotaObservation(
        identity=QuotaWindowIdentity(
            source="codex",
            source_root_key=root,
            logical_limit_key=logical_limit_key,
            observed_slot=observed_slot,
            window_minutes=window_minutes,
            limit_name=limit_name,
            **({"account_key": account_key} if account_key is not None else {}),
        ),
        captured_at=captured_at,
        used_percent=used_percent,
        resets_at=resets_at,
        source_path=f"/private/{root}.jsonl",
        line_offset=line_offset,
    )


def test_native_quota_labels_derive_familiar_names_from_duration():
    source_module = sys.modules["_cctally_dashboard_sources"]

    assert source_module._native_limit_label("  five-hour quota  ", 300) == "five-hour quota"
    assert source_module._native_limit_label(" Weekly limit ", 10_080) == "Weekly limit"
    assert source_module._native_limit_label(None, 90) == "90-minute limit"


def test_codex_blocks_wire_uses_current_cycle_five_hour_activity_and_models(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    stats = ns["open_db"]()
    source_module = sys.modules["_cctally_dashboard_sources"]
    cycle = source_module.CodexCycleBoundary(
        window_minutes=10_080,
        start_at=dt.datetime(2026, 7, 13, tzinfo=UTC),
        resets_at=dt.datetime(2026, 7, 20, tzinfo=UTC),
        source_root_keys=("root-a",),
    )
    try:
        stats.executemany(
            "INSERT INTO quota_window_blocks "
            "(source, source_root_key, logical_limit_key, observed_slot, "
            "window_minutes, limit_name, resets_at_utc, nominal_start_at_utc, "
            "first_observed_at_utc, last_observed_at_utc, first_percent, "
            "current_percent, last_source_path, last_line_offset, generation) "
            "VALUES ('codex', 'root-a', ?, 'primary', ?, ?, ?, ?, ?, ?, 1, 2, ?, 1, 'g')",
            (
                (
                    "five-hour", 300, "5-hour limit",
                    "2026-07-18T15:00:00+00:00", "2026-07-18T10:00:00+00:00",
                    "2026-07-18T10:05:00+00:00", "2026-07-18T14:00:00+00:00",
                    "/private/five-hour.jsonl",
                ),
                (
                    "weekly", 10_080, "7-day limit",
                    "2026-07-20T00:00:00+00:00", "2026-07-13T00:00:00+00:00",
                    "2026-07-13T00:05:00+00:00", "2026-07-18T14:00:00+00:00",
                    "/private/weekly.jsonl",
                ),
            ),
        )
        entries = (
            SimpleNamespace(
                timestamp=dt.datetime(2026, 7, 18, 11, tzinfo=UTC),
                source_root_key="root-a", model="gpt-5.6-sol", cost_usd=7.0,
                input_tokens=100, cached_input_tokens=80, output_tokens=10,
                reasoning_output_tokens=2, total_tokens=110,
            ),
            SimpleNamespace(
                timestamp=dt.datetime(2026, 7, 18, 12, tzinfo=UTC),
                source_root_key="root-a", model="gpt-5.6-terra", cost_usd=3.0,
                input_tokens=50, cached_input_tokens=20, output_tokens=5,
                reasoning_output_tokens=1, total_tokens=55,
            ),
        )

        rows = source_module._quota_wire(
            stats,
            accounting_entries=entries,
            cycle=cycle,
            now_utc=dt.datetime(2026, 7, 18, 13, tzinfo=UTC),
            display_tz_name="UTC",
        )

        assert len(rows) == 1
        assert rows[0]["window_minutes"] == 300
        assert rows[0]["cost_usd"] == 10.0
        assert [row["modelName"] for row in rows[0]["model_breakdowns"]] == [
            "gpt-5.6-sol", "gpt-5.6-terra",
        ]
        assert rows[0]["model_breakdowns"][0]["inputTokens"] == 100

        # #1108 T8 (A13). Failure it detects: newer 5-hour blocks of a root
        # outside the cycle (a retired root while its prune debt is pending)
        # consuming the wire's row cap ahead of the cycle's own block, so the
        # current block silently drops out of the wire.
        monkeypatch.setattr(source_module, "SOURCE_HISTORY_LIMIT", 3)
        stats.executemany(
            "INSERT INTO quota_window_blocks "
            "(source, source_root_key, logical_limit_key, observed_slot, "
            "window_minutes, limit_name, resets_at_utc, nominal_start_at_utc, "
            "first_observed_at_utc, last_observed_at_utc, first_percent, "
            "current_percent, last_source_path, last_line_offset, generation) "
            "VALUES ('codex', 'root-retired', 'five-hour', 'primary', 300, "
            "'5-hour limit', ?, ?, ?, ?, 1, 2, '/private/retired.jsonl', 1, 'g')",
            tuple(
                (
                    f"2026-07-19T{hour:02d}:00:00+00:00",
                    f"2026-07-19T{hour - 5:02d}:00:00+00:00",
                    f"2026-07-19T{hour - 5:02d}:05:00+00:00",
                    f"2026-07-19T{hour - 1:02d}:00:00+00:00",
                )
                for hour in range(10, 14)
            ),
        )
        assert source_module._quota_wire(
            stats,
            accounting_entries=entries,
            cycle=cycle,
            now_utc=dt.datetime(2026, 7, 18, 13, tzinfo=UTC),
            display_tz_name="UTC",
        ) == rows
        stats.execute(
            "DELETE FROM quota_window_blocks WHERE source_root_key='root-retired'")

        stats.execute("DELETE FROM quota_window_blocks WHERE window_minutes=300")
        assert source_module._quota_wire(
            stats,
            accounting_entries=entries,
            cycle=cycle,
            now_utc=dt.datetime(2026, 7, 18, 13, tzinfo=UTC),
            display_tz_name="UTC",
        ) == ()
    finally:
        stats.close()


def test_codex_cache_report_computes_savings_and_breakdowns_from_native_counters(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    source_module = sys.modules["_cctally_dashboard_sources"]
    entry = SimpleNamespace(
        timestamp=NOW - dt.timedelta(hours=1),
        source_root_key="root-a",
        source_path="/private/session.jsonl",
        project_label="cctally-dev",
        model="gpt-5",
        input_tokens=100,
        cached_input_tokens=80,
        output_tokens=10,
        reasoning_output_tokens=2,
        total_tokens=110,
        cost_usd=0.01,
    )

    report = source_module._codex_cache_report_wire(
        (entry,), metadata={}, now_utc=NOW,
        display_tz_name="UTC", speed="standard",
    )

    assert report["is_empty"] is False
    # NOW is midnight UTC, so this entry is dated YESTERDAY and #443 S2
    # inserts an unobserved synthetic row for today at position 0. The
    # measured row is therefore the observed one, not days[0].
    measured = next(row for row in report["days"] if row["observed"])
    assert "cache_hit_percent" not in measured
    assert measured["cached_input_percent"] == pytest.approx(80.0)
    assert measured["saved_usd"] == pytest.approx(
        80 * (1.25e-6 - 1.25e-7)
    )
    assert measured["net_usd"] == measured["saved_usd"]
    assert measured["wasted_usd"] is None
    assert measured["cache_creation_tokens"] == 0
    assert report["fourteen_day_counterfactual_usd"] == measured["saved_usd"]
    assert report["fourteen_day_efficiency_ratio"] is None
    assert report["by_project"][0]["key"] == "cctally-dev"
    assert report["by_model"][0]["key"] == "gpt-5"

    long_entry = SimpleNamespace(**vars(entry))
    long_entry.model = "gpt-6-luna"
    long_entry.input_tokens = 300_000
    long_entry.cached_input_tokens = 20_000
    long_entry.total_tokens = 300_010
    long_report = source_module._codex_cache_report_wire(
        (long_entry,), metadata={}, now_utc=NOW,
        display_tz_name="UTC", speed="standard",
    )
    long_measured = next(row for row in long_report["days"] if row["observed"])
    assert long_measured["saved_usd"] == pytest.approx(
        20_000 * (0.20e-6 - 0.02e-6)
    )


def test_codex_cache_report_uses_canonical_fast_multiplier_for_auto_review(
    tmp_path, monkeypatch,
):
    """Passing the raw alias to the shared multiplier must still select 2.5x."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    source_module = sys.modules["_cctally_dashboard_sources"]
    entry = SimpleNamespace(
        timestamp=NOW - dt.timedelta(hours=1),
        source_root_key="root-a",
        source_path="/private/guardian.jsonl",
        project_label="cctally-dev",
        model="codex-auto-review",
        input_tokens=100,
        cached_input_tokens=80,
        output_tokens=10,
        reasoning_output_tokens=2,
        total_tokens=110,
        cost_usd=0.01,
    )

    report = source_module._codex_cache_report_wire(
        (entry,), metadata={}, now_utc=NOW,
        display_tz_name="UTC", speed="fast",
    )

    measured = next(row for row in report["days"] if row["observed"])
    assert measured["saved_usd"] == pytest.approx(
        80 * (5e-6 - 5e-7) * 2.5
    )
    assert report["fourteen_day_counterfactual_usd"] == measured["saved_usd"]


def test_codex_empty_report_carries_codex_vocabulary(tmp_path, monkeypatch):
    """#443 S2 F18 — the empty early return goes through the shared builder.

    Before S2 it was a hand-built literal that omitted anomaly_unevaluated
    and observed entirely, so the empty and populated Codex returns had
    different shapes.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    source_module = sys.modules["_cctally_dashboard_sources"]

    report = source_module._codex_cache_report_wire(
        (), metadata={}, now_utc=NOW,
        display_tz_name="UTC", speed="standard",
    )

    assert report["is_empty"] is True
    assert report["today"]["cached_input_percent"] == 0.0
    assert "cache_hit_percent" not in report["today"]
    assert report["today"]["wasted_usd"] is None
    assert report["fourteen_day_efficiency_ratio"] is None
    assert report["anomaly_predicates"] == ["cache_drop"]
    assert "wasted_usd" in report["not_applicable"]
    # An empty store measured nothing, so every applicable predicate is
    # unevaluated and today is unobserved.
    assert report["today"]["observed"] is False
    assert report["today"]["anomaly_unevaluated"] == ["cache_drop"]


# === #443 S2 — the synthetic unobserved Codex today row ==================
# NOW is midnight UTC, so day 0 lands exactly on it: dated today, and not
# after now_utc. Nudging it forward would place the entry outside the
# qualified reader's half-open window, making the observed-today tests
# assert a state production cannot produce.

def _codex_entry(days_ago, *, input_tokens=100, cached=80):
    return SimpleNamespace(
        timestamp=NOW - dt.timedelta(days=days_ago),
        source_root_key="root-a", source_path="/private/session.jsonl",
        project_label="cctally-dev", model="gpt-5",
        input_tokens=input_tokens, cached_input_tokens=cached,
        output_tokens=10, reasoning_output_tokens=2,
        total_tokens=input_tokens + 10, cost_usd=0.01,
    )


def _wire(entries, source_module):
    return source_module._codex_cache_report_wire(
        tuple(entries), metadata={}, now_utc=NOW,
        display_tz_name="UTC", speed="standard",
    )


def test_codex_idle_today_gets_an_unobserved_synthetic_row(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    source_module = sys.modules["_cctally_dashboard_sources"]
    # Newest real entry is YESTERDAY.
    report = _wire([_codex_entry(d) for d in range(1, 10)], source_module)

    today_iso = NOW.strftime("%Y-%m-%d")
    assert report["days"][0]["date"] == today_iso
    assert report["days"][0]["observed"] is False
    assert report["days"][0]["cached_input_percent"] == 0.0
    assert report["today"]["observed"] is False
    assert sorted(report["days"][0]["anomaly_unevaluated"]) == ["cache_drop"]


def test_synthetic_row_does_not_inflate_the_baseline_count(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    source_module = sys.modules["_cctally_dashboard_sources"]
    report = _wire([_codex_entry(d) for d in range(1, 10)], source_module)
    # Nine real non-today rows. The synthetic row must not become a tenth,
    # or it would push a thin history over the five-sample baseline floor.
    assert report["today"]["baseline_daily_row_count"] == 9


def test_codex_active_today_row_is_observed(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    source_module = sys.modules["_cctally_dashboard_sources"]
    report = _wire([_codex_entry(0), _codex_entry(1)], source_module)
    assert report["days"][0]["date"] == NOW.strftime("%Y-%m-%d")
    assert report["days"][0]["observed"] is True
    assert report["today"]["observed"] is True


def test_codex_cycle_selects_the_active_seven_day_boundary_over_five_hour_limit():
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)

    cycle = source_module._resolve_codex_weekly_cycle((
        _quota_observation(root="root", window_minutes=300, resets_at=NOW + dt.timedelta(hours=4)),
        _quota_observation(root="root", window_minutes=10_080, resets_at=reset),
    ), NOW)[0]  # #341: per-account list — single-account scenario -> 1 element

    assert cycle.window_minutes == 10_080
    assert cycle.start_at == reset - dt.timedelta(days=7)
    assert cycle.resets_at == reset


def test_codex_cycle_allows_a_fresh_weekly_boundary_without_a_five_hour_window():
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)

    cycle = source_module._resolve_codex_weekly_cycle((
        _quota_observation(root="root", window_minutes=10_080, resets_at=reset),
    ), NOW)[0]  # #341: per-account list — single-account scenario -> 1 element

    assert cycle.resets_at == reset


def test_codex_cycle_ignores_a_concurrent_model_scoped_spark_week():
    source_module = sys.modules["_cctally_dashboard_sources"]
    standard_reset = NOW + dt.timedelta(days=5)
    spark_reset = NOW + dt.timedelta(days=7)
    spark_key = '{"modelPool":"gpt-5.3-codex-spark"}'

    cycle = source_module._resolve_codex_weekly_cycle((
        _quota_observation(
            root="root", window_minutes=10_080, resets_at=standard_reset,
            logical_limit_key="standard-limit",
        ),
        _quota_observation(
            root="root", window_minutes=10_080, resets_at=spark_reset,
            logical_limit_key=spark_key,
        ),
    ), NOW)[0]  # #341: per-account list — single-account scenario -> 1 element

    assert cycle.resets_at == standard_reset


def test_codex_weekly_rows_follow_native_reset_reanchors_not_calendar_weeks(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    stats = ns["open_db"]()
    source_module = sys.modules["_cctally_dashboard_sources"]
    root = "root-native-weekly"
    try:
        stats.executemany(
            "INSERT INTO quota_window_blocks "
            "(source, source_root_key, logical_limit_key, observed_slot, "
            "window_minutes, limit_name, resets_at_utc, nominal_start_at_utc, "
            "first_observed_at_utc, last_observed_at_utc, first_percent, "
            "current_percent, last_source_path, last_line_offset, generation) "
            "VALUES ('codex', ?, ?, 'primary', 10080, '7-day limit', ?, ?, ?, ?, "
            "0, 10, ?, 1, 'g')",
            (
                (
                    root, "weekly-a", "2026-07-08T00:00:00+00:00",
                    "2026-07-01T00:00:00+00:00", "2026-07-01T00:05:00+00:00",
                    "2026-07-02T23:00:00+00:00", "/private/a.jsonl",
                ),
                (
                    root, "weekly-b", "2026-07-10T00:00:00+00:00",
                    "2026-07-03T00:00:00+00:00", "2026-07-03T00:05:00+00:00",
                    "2026-07-09T23:00:00+00:00", "/private/b.jsonl",
                ),
                (
                    root, "weekly-b-jitter", "2026-07-10T00:00:30+00:00",
                    "2026-07-03T00:00:30+00:00", "2026-07-03T00:05:30+00:00",
                    "2026-07-09T23:00:30+00:00", "/private/b-jitter.jsonl",
                ),
                (
                    root, '{"modelPool":"gpt-5.3-codex-spark"}',
                    "2026-07-12T00:00:00+00:00", "2026-07-05T00:00:00+00:00",
                    "2026-07-05T00:00:05+00:00", "2026-07-05T00:01:00+00:00",
                    "/private/spark.jsonl",
                ),
            ),
        )
        entries = (
            SimpleNamespace(
                timestamp=dt.datetime(2026, 7, 2, 12, tzinfo=UTC),
                source_root_key=root, source_path="/private/first.jsonl", session_id="first",
                model="gpt-5", input_tokens=100, cached_input_tokens=0,
                output_tokens=10, reasoning_output_tokens=0, total_tokens=110,
            ),
            SimpleNamespace(
                timestamp=dt.datetime(2026, 7, 3, 0, tzinfo=UTC),
                source_root_key=root, source_path="/private/boundary.jsonl", session_id="boundary",
                model="gpt-5", input_tokens=200, cached_input_tokens=0,
                output_tokens=20, reasoning_output_tokens=0, total_tokens=220,
            ),
            SimpleNamespace(
                timestamp=dt.datetime(2026, 7, 4, 0, tzinfo=UTC),
                source_root_key=root, source_path="/private/spark.jsonl", session_id="spark",
                model="gpt-5.3-codex-spark", input_tokens=400, cached_input_tokens=0,
                output_tokens=40, reasoning_output_tokens=0, total_tokens=440,
            ),
            SimpleNamespace(
                timestamp=dt.datetime(2026, 7, 8, 12, tzinfo=UTC),
                source_root_key=root, source_path="/private/second.jsonl", session_id="second",
                model="gpt-5", input_tokens=300, cached_input_tokens=0,
                output_tokens=30, reasoning_output_tokens=0, total_tokens=330,
            ),
        )

        periods = source_module._codex_weekly_periods(
            stats, source_root_keys=(root,), active_cycle=None,
        )
        view = source_module._build_codex_native_weekly_view(
            stats, entries, source_root_keys=(root,), active_cycle=None,
            now_utc=dt.datetime(2026, 7, 9, tzinfo=UTC),
            display_tz_name="UTC", speed="standard",
        )

        assert [(row.start_at, row.end_at) for row in periods] == [
            (
                dt.datetime(2026, 7, 1, tzinfo=UTC),
                dt.datetime(2026, 7, 3, tzinfo=UTC),
            ),
            (
                dt.datetime(2026, 7, 3, tzinfo=UTC),
                dt.datetime(2026, 7, 10, 0, 0, 30, tzinfo=UTC),
            ),
        ]
        assert [row.bucket for row in view.rows] == [
            "07-01 00:00", "07-03 00:00",
        ]
        assert [row.input_tokens for row in view.rows] == [100, 500]
        assert [row.used_pct for row in view.rows] == [10, 10]
        assert all(row.dollar_per_pct == pytest.approx(row.cost_usd / 10) for row in view.rows)
        assert [row.period_start_at for row in view.rows] == [
            dt.datetime(2026, 7, 1, 0, 0, tzinfo=UTC),
            dt.datetime(2026, 7, 3, 0, 0, tzinfo=UTC),
        ]
        assert [row.period_end_at for row in view.rows] == [
            dt.datetime(2026, 7, 3, 0, 0, tzinfo=UTC),
            dt.datetime(2026, 7, 10, 0, 0, 30, tzinfo=UTC),
        ]
        assert view.total_tokens == 660
    finally:
        stats.close()


# =========================================================================
# #350 — build-time weekly-cycle ranking (spec §3.2, §5.2).
#
# "Projections blank. Actuals stay." A weekly quota observation goes STALE after
# exactly one idle hour (`stale_after_seconds(10_080) == 3600`), and Codex has no
# background poll, so a lone stale-but-future boundary must still bound the hero's
# backward-looking actuals. Ranking is FRESH-FIRST: one fresh boundary wins; else
# one stale boundary wins and the cycle is marked stale. Only the EXACT `"stale"`
# freshness state is eligible — `"future"` and `"unavailable"` stay invalid.
# =========================================================================


def _stale_weekly_observation(
    *, root: str = "root", resets_at: dt.datetime | None = None,
    logical_limit_key: str = "limit", account_key: str | None = None,
    used_percent: float = 25.0, now_utc: dt.datetime = NOW,
) -> QuotaObservation:
    """One weekly observation whose capture is older than its 3600s stale bound."""
    return _quota_observation(
        root=root,
        window_minutes=10_080,
        resets_at=resets_at if resets_at is not None else now_utc + dt.timedelta(days=2),
        captured_at=now_utc - dt.timedelta(hours=2),
        logical_limit_key=logical_limit_key,
        account_key=account_key,
        used_percent=used_percent,
    )


def test_lone_stale_future_weekly_boundary_yields_a_live_cycle():
    """#350: the headline. A stale-but-future weekly boundary keeps the hero's
    actuals bounded instead of raising `CodexCycleUnavailable("stale")`."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)

    cycles = source_module._resolve_codex_weekly_cycle(
        (_stale_weekly_observation(resets_at=reset),), NOW,
    )

    assert len(cycles) == 1
    assert cycles[0].resets_at == reset
    assert cycles[0].resets_at > NOW
    assert cycles[0].start_at == reset - dt.timedelta(days=7)
    assert cycles[0].used_percent == 25.0
    assert cycles[0].evidence_stale is True


def test_one_fresh_plus_one_stale_boundary_prefers_the_fresh_one():
    """Regression guard for the ranking rule: a FLAT count would call this
    `conflicting`. It resolves valid TODAY and must keep doing so — fresh-first."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    fresh_reset = NOW + dt.timedelta(days=2)
    stale_reset = NOW + dt.timedelta(days=5)

    cycles = source_module._resolve_codex_weekly_cycle((
        _quota_observation(
            root="root-fresh", window_minutes=10_080, resets_at=fresh_reset,
            captured_at=NOW - dt.timedelta(minutes=10), logical_limit_key="limit-fresh",
        ),
        _stale_weekly_observation(
            root="root-stale", resets_at=stale_reset, logical_limit_key="limit-stale",
        ),
    ), NOW)

    assert len(cycles) == 1
    assert cycles[0].resets_at == fresh_reset
    assert cycles[0].evidence_stale is False


def test_future_start_boundary_is_skipped_before_fresh_first_ranking():
    """A provider reset more than one window ahead cannot describe ``now``.

    The anomalous boundary is fresh while the viable current boundary is stale,
    so freshness ranking would otherwise select the future-start range and hand
    the accounting reader ``end <= start``.
    """
    source_module = sys.modules["_cctally_dashboard_sources"]
    viable_reset = NOW + dt.timedelta(days=1)

    cycles = source_module._resolve_codex_weekly_cycle((
        _quota_observation(
            root="root-anomalous", window_minutes=10_080,
            resets_at=NOW + dt.timedelta(days=8),
            logical_limit_key="limit-anomalous",
        ),
        _stale_weekly_observation(
            root="root-viable", resets_at=viable_reset,
            logical_limit_key="limit-viable",
        ),
    ), NOW)

    assert len(cycles) == 1
    assert cycles[0].resets_at == viable_reset
    assert cycles[0].start_at < NOW
    assert cycles[0].evidence_stale is True


def test_two_stale_boundaries_with_no_fresh_is_conflicting():
    source_module = sys.modules["_cctally_dashboard_sources"]

    with pytest.raises(source_module.CodexCycleUnavailable, match="conflicting"):
        source_module._resolve_codex_weekly_cycle((
            _stale_weekly_observation(
                root="root-a", resets_at=NOW + dt.timedelta(days=1),
                logical_limit_key="limit-a",
            ),
            _stale_weekly_observation(
                root="root-b", resets_at=NOW + dt.timedelta(days=2),
                logical_limit_key="limit-b",
            ),
        ), NOW)


def test_future_dated_weekly_evidence_is_never_a_stale_fallback():
    """`"future"` freshness must stay INVALID. The identity carries a live
    baseline (an already-captured point) plus a future-dated latest physical
    capture, so `quota_freshness` reports exactly `"future"` — not `"stale"`."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)

    with pytest.raises(source_module.CodexCycleUnavailable):
        source_module._resolve_codex_weekly_cycle((
            _quota_observation(
                root="root", window_minutes=10_080, resets_at=reset,
                captured_at=NOW - dt.timedelta(minutes=10), used_percent=25.0,
            ),
            _quota_observation(
                root="root", window_minutes=10_080, resets_at=reset,
                captured_at=NOW + dt.timedelta(minutes=10), used_percent=30.0,
                line_offset=2,
            ),
        ), NOW)


def test_lone_future_dated_weekly_observation_is_missing_not_stale():
    """A capture entirely ahead of ``now`` is not baseline-eligible at all, so it
    never reaches the stale branch."""
    source_module = sys.modules["_cctally_dashboard_sources"]

    with pytest.raises(source_module.CodexCycleUnavailable, match="missing"):
        source_module._resolve_codex_weekly_cycle((
            _quota_observation(
                root="root", window_minutes=10_080,
                resets_at=NOW + dt.timedelta(days=2),
                captured_at=NOW + dt.timedelta(minutes=10),
            ),
        ), NOW)


def test_model_scoped_stale_weekly_identity_stays_excluded():
    """The spark-week exclusion is unchanged: a model-scoped stale weekly
    identity is not a candidate, so the standard stale boundary wins alone."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    standard_reset = NOW + dt.timedelta(days=5)

    cycles = source_module._resolve_codex_weekly_cycle((
        _stale_weekly_observation(
            resets_at=standard_reset, logical_limit_key="standard-limit",
        ),
        _stale_weekly_observation(
            resets_at=NOW + dt.timedelta(days=7),
            logical_limit_key='{"modelPool":"gpt-5.3-codex-spark"}',
        ),
    ), NOW)

    assert len(cycles) == 1
    assert cycles[0].resets_at == standard_reset
    assert cycles[0].evidence_stale is True


def test_stale_ranking_without_account_key_reduces_to_one_bucket():
    """R8 byte-stability: with no real accounts every row falls into the single
    reserved bucket, so two distinct stale boundaries still conflict."""
    source_module = sys.modules["_cctally_dashboard_sources"]

    with pytest.raises(source_module.CodexCycleUnavailable, match="conflicting"):
        source_module._resolve_codex_weekly_cycle((
            _stale_weekly_observation(
                root="root-a", resets_at=NOW + dt.timedelta(days=1),
                logical_limit_key="limit-a",
            ),
            _stale_weekly_observation(
                root="root-b", resets_at=NOW + dt.timedelta(days=2),
                logical_limit_key="limit-b",
            ),
        ), NOW)


def test_stale_ranking_is_scoped_per_account():
    """Two real accounts each with ONE stale boundary each yield a live cycle —
    the same per-account scoping the fresh path already has."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    a_reset = NOW + dt.timedelta(days=1)
    b_reset = NOW + dt.timedelta(days=3)

    cycles = source_module._resolve_codex_weekly_cycle((
        _stale_weekly_observation(
            root="root-a", resets_at=a_reset, logical_limit_key="limit-a",
            account_key="acct-a",
        ),
        _stale_weekly_observation(
            root="root-b", resets_at=b_reset, logical_limit_key="limit-b",
            account_key="acct-b",
        ),
    ), NOW)

    assert [cycle.resets_at for cycle in cycles] == [a_reset, b_reset]
    assert all(cycle.evidence_stale for cycle in cycles)


def test_one_account_fresh_another_stale_keeps_both_cycles():
    source_module = sys.modules["_cctally_dashboard_sources"]
    a_reset = NOW + dt.timedelta(days=1)
    b_reset = NOW + dt.timedelta(days=3)

    cycles = source_module._resolve_codex_weekly_cycle((
        _quota_observation(
            root="root-a", window_minutes=10_080, resets_at=a_reset,
            captured_at=NOW - dt.timedelta(minutes=10),
            logical_limit_key="limit-a", account_key="acct-a",
        ),
        _stale_weekly_observation(
            root="root-b", resets_at=b_reset, logical_limit_key="limit-b",
            account_key="acct-b",
        ),
    ), NOW)

    assert [(cycle.resets_at, cycle.evidence_stale) for cycle in cycles] == [
        (a_reset, False), (b_reset, True),
    ]


# =========================================================================
# #350 — the cycle decision deadline (spec §3.3, §5.3).
#
# Cycle validity is TIME-DEPENDENT even on frozen evidence (spec §2.2), and the
# idle clock's public-history view is lossy (§2.3), so the clock may neither
# re-resolve nor trust an old verdict forever. Build time therefore records the
# earliest future instant at which any time-dependent resolution input flips;
# the tick rebuilds authoritatively when it passes. One rebuild per crossing —
# a handful per weekly cycle — not one per tick.
# =========================================================================


def _next_decision_at(observations, now_utc=NOW):
    """Resolve the cycle list the way the builder does, then compute the deadline."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        cycles = source_module._resolve_codex_weekly_cycle(observations, now_utc)
    except source_module.CodexCycleUnavailable:
        cycles = []
    return source_module._codex_next_decision_at(observations, cycles, now_utc)


def test_weekly_stale_after_seconds_is_3600():
    """Guards the `max(900, min(window*60//10, 3600))` arithmetic the whole
    design rests on: an idle weekly observation goes stale after ONE hour."""
    from _lib_quota import stale_after_seconds

    assert stale_after_seconds(10_080) == 3600


def test_deadline_is_the_reset_when_nothing_flips_sooner():
    reset = NOW + dt.timedelta(days=2)

    # Already stale: its fresh->stale flip is in the past, so only expiry remains.
    assert _next_decision_at((_stale_weekly_observation(resets_at=reset),)) == reset


def test_deadline_is_capture_plus_stale_after_when_that_is_sooner():
    reset = NOW + dt.timedelta(days=2)
    captured_at = NOW - dt.timedelta(minutes=10)

    deadline = _next_decision_at((
        _quota_observation(
            root="root", window_minutes=10_080, resets_at=reset,
            captured_at=captured_at,
        ),
    ))

    # #857: `quota_freshness` compares the whole-second age with a strict `>`,
    # so the flip is at capture + 3601s; capture + 3600s is still fresh.
    assert deadline == captured_at + dt.timedelta(seconds=3601)
    assert deadline < reset


def test_deadline_is_a_future_dated_capture_when_that_is_soonest():
    """A future-dated capture becomes baseline-eligible purely because time
    passed, which can switch the selected reset (spec §2.2)."""
    reset = NOW + dt.timedelta(days=2)
    future_capture = NOW + dt.timedelta(minutes=5)

    deadline = _next_decision_at((
        _quota_observation(
            root="root", window_minutes=10_080, resets_at=reset,
            captured_at=NOW - dt.timedelta(minutes=10), used_percent=25.0,
        ),
        _quota_observation(
            root="root", window_minutes=10_080, resets_at=reset,
            captured_at=future_capture, used_percent=30.0, line_offset=2,
        ),
    ))

    assert deadline == future_capture


def test_deadline_is_the_min_across_all_three_input_kinds():
    a_reset = NOW + dt.timedelta(days=3)
    b_reset = NOW + dt.timedelta(minutes=20)
    future_capture = NOW + dt.timedelta(minutes=45)

    deadline = _next_decision_at((
        # (2) fresh -> stale at NOW+30m; (1) expiry at NOW+3d
        _quota_observation(
            root="root-a", window_minutes=10_080, resets_at=a_reset,
            captured_at=NOW - dt.timedelta(minutes=30),
            logical_limit_key="limit-a", account_key="acct-a",
        ),
        # (1) expiry at NOW+20m — the soonest of every candidate
        _quota_observation(
            root="root-b", window_minutes=10_080, resets_at=b_reset,
            captured_at=NOW - dt.timedelta(minutes=10),
            logical_limit_key="limit-b", account_key="acct-b",
        ),
        # (3) a future-dated capture at NOW+45m
        _quota_observation(
            root="root-c", window_minutes=10_080, resets_at=NOW + dt.timedelta(days=2),
            captured_at=NOW - dt.timedelta(minutes=10),
            logical_limit_key="limit-c", account_key="acct-c",
        ),
        _quota_observation(
            root="root-c", window_minutes=10_080, resets_at=NOW + dt.timedelta(days=2),
            captured_at=future_capture, used_percent=30.0,
            logical_limit_key="limit-c", account_key="acct-c", line_offset=2,
        ),
    ))

    assert deadline == b_reset
    assert deadline < future_capture


def test_five_hour_evidence_is_dated_by_its_reset_and_its_future_captures():
    """#1222: the account card shows the live five-hour percent, so an idle
    dashboard must rebuild when that window resets or a later capture becomes
    current. Detects a card that keeps the value of a closed five-hour
    window."""
    reset = NOW + dt.timedelta(hours=4)
    row = _quota_observation(root="root", window_minutes=300, resets_at=reset)
    later = _quota_observation(
        root="root", window_minutes=300, resets_at=reset, line_offset=2,
        captured_at=NOW + dt.timedelta(minutes=5))

    assert _next_decision_at((row,)) == reset
    assert _next_decision_at((row,), now_utc=reset) is None
    assert _next_decision_at((row, later)) == later.captured_at


def test_deadline_is_none_for_an_expired_stale_weekly_boundary():
    """Nothing left to flip: the boundary already reset and its evidence is
    already stale, so no future instant changes the resolution."""
    assert _next_decision_at((
        _quota_observation(
            root="root", window_minutes=10_080, resets_at=NOW - dt.timedelta(hours=1),
            captured_at=NOW - dt.timedelta(hours=2),
        ),
    )) is None


def test_deadline_is_never_at_or_before_now():
    deadline = _next_decision_at((
        _stale_weekly_observation(resets_at=NOW + dt.timedelta(days=2)),
    ))

    assert deadline is not None and deadline > NOW


# =========================================================================
# #857 — deadline COMPLETENESS. A settled cycle-unavailable generation idles
# until its decision deadline, so every instant at which frozen evidence can
# resolve differently must be a candidate, and each candidate must be the FIRST
# instant its transition is observable: a deadline that fires early is
# discarded by the rebuild it causes (candidates at or before `now` drop out)
# while the transition it stood for is still ahead, so that transition is then
# missed for good.
# =========================================================================

_ONE_MICROSECOND = dt.timedelta(microseconds=1)


def _cycle_verdict(observations, now_utc):
    """What an authoritative build would resolve at ``now_utc``."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        cycles = source_module._resolve_codex_weekly_cycle(observations, now_utc)
    except source_module.CodexCycleUnavailable as exc:
        return exc.reason
    return tuple((cycle.resets_at, cycle.evidence_stale) for cycle in cycles)


def _deadline_passed(deadline, now_utc):
    source_module = sys.modules["_cctally_dashboard_sources"]
    return source_module.codex_decision_deadline_passed(
        SimpleNamespace(clock_data={"codex_next_decision_at": deadline}), now_utc,
    )


def test_857_the_stale_deadline_is_the_first_instant_the_evidence_is_stale():
    """`quota_freshness` truncates the age to whole seconds and compares with a
    strict `>`, so evidence captured at C is still fresh at C + 3600s and at
    C + 3600.999999s, and stale from C + 3601s. A deadline at C + 3600s fires
    one second early, and the rebuild at that instant drops it while the flip
    is still ahead."""
    reset = NOW + dt.timedelta(days=2)
    captured_at = NOW - dt.timedelta(minutes=10)
    observations = (
        _quota_observation(
            root="root", window_minutes=10_080, resets_at=reset,
            captured_at=captured_at,
        ),
    )
    flip = captured_at + dt.timedelta(seconds=3601)

    assert _next_decision_at(observations) == flip
    assert _cycle_verdict(observations, captured_at + dt.timedelta(seconds=3600)) == (
        (reset, False),
    )
    assert _cycle_verdict(observations, flip - _ONE_MICROSECOND) == ((reset, False),)
    assert _cycle_verdict(observations, flip) == ((reset, True),)
    assert _cycle_verdict(observations, flip + dt.timedelta(seconds=1)) == (
        (reset, True),
    )
    assert not _deadline_passed(flip, flip - _ONE_MICROSECOND)
    assert _deadline_passed(flip, flip)
    # A rebuild that lands inside the last second before the flip must still
    # carry the flip forward rather than skip to the reset.
    assert _next_decision_at(
        observations, now_utc=captured_at + dt.timedelta(seconds=3600.5),
    ) == flip


def test_857_a_future_start_window_becomes_eligible_strictly_after_its_start():
    """The resolver rejects `start >= now`, so a captured window whose nominal
    start lies ahead is usable only strictly after that start — on frozen
    evidence, with no new observation to move any signature."""
    start = NOW + dt.timedelta(days=1)
    reset = start + dt.timedelta(minutes=10_080)
    observations = (_stale_weekly_observation(resets_at=reset),)
    eligible = start + _ONE_MICROSECOND

    assert _cycle_verdict(observations, NOW) == "missing"
    assert _next_decision_at(observations) == eligible
    assert _cycle_verdict(observations, start) == "missing"
    assert _cycle_verdict(observations, eligible) == ((reset, True),)
    assert _cycle_verdict(observations, eligible + dt.timedelta(minutes=5)) == (
        (reset, True),
    )
    assert not _deadline_passed(eligible, start)
    assert _deadline_passed(eligible, eligible)


def test_857_a_conflict_resolves_when_an_unselected_boundary_expires():
    """Two stale boundaries conflict and neither is SELECTED, so the old
    candidate set (selected resets only) recorded no deadline at all — yet the
    conflict resolves on its own the instant the earlier one resets."""
    a_reset = NOW + dt.timedelta(hours=1)
    b_reset = NOW + dt.timedelta(days=3)
    observations = (
        _stale_weekly_observation(
            root="root-a", resets_at=a_reset, logical_limit_key="limit-a",
        ),
        _stale_weekly_observation(
            root="root-b", resets_at=b_reset, logical_limit_key="limit-b",
        ),
    )

    assert _cycle_verdict(observations, NOW) == "conflicting"
    assert _next_decision_at(observations) == a_reset
    assert _cycle_verdict(observations, a_reset - _ONE_MICROSECOND) == "conflicting"
    assert _cycle_verdict(observations, a_reset) == ((b_reset, True),)
    assert _cycle_verdict(observations, a_reset + dt.timedelta(seconds=1)) == (
        (b_reset, True),
    )


def test_857_a_future_dated_capture_stops_being_future_inside_the_skew_window():
    """A physical capture more than `FUTURE_CLOCK_SKEW_SECONDS` ahead makes the
    history `future` (ineligible). It turns `fresh` once the truncated age is no
    longer below -300, i.e. strictly after F - 301s — five minutes before the
    capture itself becomes a baseline, which was the only candidate recorded."""
    reset = NOW + dt.timedelta(days=2)
    future_capture = NOW + dt.timedelta(minutes=20)
    observations = (
        _quota_observation(
            root="root", window_minutes=10_080, resets_at=reset,
            captured_at=NOW - dt.timedelta(minutes=10), used_percent=25.0,
        ),
        _quota_observation(
            root="root", window_minutes=10_080, resets_at=reset,
            captured_at=future_capture, used_percent=30.0, line_offset=2,
        ),
    )
    flip = future_capture - dt.timedelta(seconds=301) + _ONE_MICROSECOND

    assert _cycle_verdict(observations, NOW) == "stale"
    assert _next_decision_at(observations) == flip
    assert _cycle_verdict(observations, flip - _ONE_MICROSECOND) == "stale"
    assert _cycle_verdict(observations, flip) == ((reset, False),)
    assert _cycle_verdict(observations, flip + dt.timedelta(seconds=1)) == (
        (reset, False),
    )


def _888_capped_quota_store(tmp_path, monkeypatch, rows, *, cap):
    """A real cache.db holding ``rows`` (``(root, path, offset, captured,
    limit_key, window_minutes, resets, account_key[, percent[, canonical]])``;
    an instant is stored as its ISO text and a string verbatim, the percent
    defaults to 25 and the canonical reset to none), each root registered as a current
    Codex root, with the dashboard's quota observation cap lowered to ``cap``
    (read at call time). Returns the source module, the cache and stats."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    source_module = sys.modules["_cctally_dashboard_sources"]
    monkeypatch.setattr(source_module, "DASHBOARD_QUOTA_OBSERVATION_LIMIT", cap)
    cache = ns["open_cache_db"]()

    def text(value):
        return value if isinstance(value, str) else value.isoformat()

    cache.executemany(
        "INSERT INTO quota_window_snapshots "
        "(source, source_root_key, source_path, line_offset, captured_at_utc, "
        "observed_slot, logical_limit_key, limit_name, window_minutes, "
        "used_percent, resets_at_utc, account_key, canonical_resets_at_utc) "
        "VALUES ('codex', ?, ?, ?, ?, 'primary', ?, NULL, ?, ?, ?, ?, ?)",
        [(root, path, offset, text(captured), limit, window,
          extra[0] if extra else 25.0, text(resets), account,
          text(extra[1]) if len(extra) > 1 else None)
         for root, path, offset, captured, limit, window, resets, account,
         *extra in rows],
    )
    cache.executemany(
        "INSERT OR IGNORE INTO codex_source_roots "
        "(source_root_key, canonical_root_path, first_seen_utc, last_seen_utc) "
        "VALUES (?, ?, ?, ?)",
        [(root, f"/codex/{root}", START.isoformat(), NOW.isoformat())
         for root in sorted({row[0] for row in rows})],
    )
    cache.commit()
    return source_module, cache, ns["open_db"]()


def _888_dashboard_quota_read(source_module, cache, roots, now_utc):
    """The bounded read the Codex source build makes at ``now_utc``."""
    return tuple(source_module._cached_codex_quota_observations(
        source_root_keys=roots,
        cache_conn=cache,
        memoize=False,
        captured_at_or_after=(
            now_utc - dt.timedelta(
                days=source_module.DASHBOARD_QUOTA_RECENT_DAYS)),
        active_at=now_utc,
        max_rows=source_module.DASHBOARD_QUOTA_OBSERVATION_LIMIT,
    ))


def _888_build(source_module, cache, stats, now_utc):
    """The production Codex source build at ``now_utc``."""
    return source_module.build_codex_source_state(
        DashboardReadContext(
            cache_conn=cache, stats_conn=stats, range_start=START,
            now_utc=now_utc, display_tz_name="UTC",
        ),
        data_version=f"888-cap-{now_utc.isoformat()}",
    )


def _888_published_deadline(source_module, cache, stats, now_utc):
    """The decision deadline the build at ``now_utc`` publishes."""
    state = _888_build(source_module, cache, stats, now_utc)
    return state.clock_data["codex_next_decision_at"]


def _888_slot_demotion(cache, reset):
    """First instant at which this connection demotes a whole-second reset.

    SQLite may round up at the half-millisecond. Check the SQL predicate on
    both sides of the boundary, independently of the loader's calculation.
    """
    def active(at):
        return cache.execute(
            "SELECT unixepoch(?) > unixepoch(?)",
            (reset.isoformat(), at.isoformat())).fetchone()[0]

    early = reset - dt.timedelta(microseconds=500)
    deadline = reset if active(early) else early
    assert active(deadline - _ONE_MICROSECOND) == 1
    assert active(deadline) == 0
    return deadline


def _888_assert_first_change(source_module, cache, roots, *, since, deadline):
    """``deadline`` is exactly the first instant at which the capped read
    selects differently from its selection at ``since``."""
    def read(at):
        return _888_dashboard_quota_read(source_module, cache, roots, at)

    baseline = read(since)
    assert read(deadline - _ONE_MICROSECOND) == baseline, (
        f"the selection had already changed before the deadline {deadline}")
    assert read(deadline) != baseline, (
        f"the deadline {deadline} names no change in the selection")


def test_888_a_cap_membership_change_is_a_decision_deadline(
    tmp_path, monkeypatch,
):
    """#888 S2 item 3, #1222: an active row can hold a slot of the cap while a
    newer closed observation waits outside. When its raw reset passes, the
    waiting row takes the slot, while the demoted window stays live through its
    later canonical anchor and is kept as a supplement. No row of the capped
    set dates that by its window, so detects a settled generation that idles
    past a membership change of its read."""
    switch = NOW + dt.timedelta(minutes=30)
    rows = [
        ("root", "/private/active.jsonl", 1, NOW - dt.timedelta(hours=1),
         "five-hour", 300, switch, None, 25.0, NOW + dt.timedelta(hours=3)),
        ("root", "/private/closed.jsonl", 2, NOW - dt.timedelta(minutes=1),
         "five-hour-b", 300, NOW - dt.timedelta(seconds=30), None),
    ]
    source_module, cache, stats = _888_capped_quota_store(
        tmp_path, monkeypatch, rows, cap=1)

    def members(at):
        return [(o.source_path, o.supplement) for o in _888_dashboard_quota_read(
            source_module, cache, ("root",), at)]

    try:
        assert members(NOW) == [("/private/active.jsonl", False)]
        deadline = _888_slot_demotion(cache, switch)
        assert _888_published_deadline(
            source_module, cache, stats, NOW) == deadline
        _888_assert_first_change(
            source_module, cache, ("root",), since=NOW, deadline=deadline)
        assert members(deadline) == [
            ("/private/closed.jsonl", False), ("/private/active.jsonl", True)]
    finally:
        cache.close()
        stats.close()


def test_888_a_fractional_sql_boundary_is_the_connections_own_first_instant(
    tmp_path, monkeypatch,
):
    """#888 S2 item 3, L4: a reset stored with a fraction demotes its row at
    the first instant this connection's `unixepoch` reaches the stored second,
    which a floor puts on the whole second and SQLite before 3.46 (rounding to
    the millisecond) puts 500 µs earlier. Detects a deadline computed from an
    assumed conversion, which fires after the membership change (served stale)
    or before it (dropped by its own rebuild)."""
    demoted = NOW + dt.timedelta(minutes=30, seconds=0.9998)
    rows = [
        # Active until its fractional reset, so it holds the one slot.
        ("root", "/private/active.jsonl", 1, NOW - dt.timedelta(minutes=2),
         "five-hour", 300, demoted, None),
        # A newer closed window waiting behind it.
        ("root", "/private/closed.jsonl", 2, NOW - dt.timedelta(seconds=30),
         "five-hour-b", 300, NOW - dt.timedelta(minutes=1), None),
    ]
    source_module, cache, stats = _888_capped_quota_store(
        tmp_path, monkeypatch, rows, cap=1)
    try:
        deadline = _888_published_deadline(source_module, cache, stats, NOW)
        assert deadline is not None
        assert abs(deadline - demoted) <= dt.timedelta(seconds=1), deadline
        _888_assert_first_change(
            source_module, cache, ("root",), since=NOW, deadline=deadline)
    finally:
        cache.close()
        stats.close()


def test_888_a_precisely_excluded_row_keeps_its_slot_deadline_at_saturation(
    tmp_path, monkeypatch,
):
    """#888 S2 item 3, L4: a closed row's precise exclusion
    (`captured_at < cutoff`, to the microsecond) comes up to a second before
    SQL releases its slot (`unixepoch(captured) < unixepoch(cutoff)`), and only
    the release admits the row waiting outside the cap. Detects a saturated
    read that forgets a slot once Python has filtered its observation, so the
    waiting row's arrival has no deadline."""
    captured = NOW - dt.timedelta(days=34) + dt.timedelta(seconds=0.25)
    rows = [
        ("root", "/private/closed.jsonl", 1, captured, "five-hour", 300,
         NOW - dt.timedelta(hours=1), None),
        # A reset SQLite cannot read (basic ISO format, which Python parses)
        # ranks after every closed row, so this valid window waits outside.
        ("root", "/private/waiting.jsonl", 2, NOW - dt.timedelta(hours=1),
         "five-hour-b", 300, "20260801T000000Z", None),
    ]
    source_module, cache, stats = _888_capped_quota_store(
        tmp_path, monkeypatch, rows, cap=1)
    try:
        precise = captured + dt.timedelta(days=35, microseconds=1)
        assert _888_published_deadline(
            source_module, cache, stats, NOW) == precise
        _888_assert_first_change(
            source_module, cache, ("root",), since=NOW, deadline=precise)
        assert _888_dashboard_quota_read(
            source_module, cache, ("root",), precise) == (), (
            "precondition: the precise filter removed the row, which still "
            "holds the slot")

        released = _888_published_deadline(
            source_module, cache, stats, precise)
        assert released is not None and precise < released <= (
            precise + dt.timedelta(seconds=1)), released
        _888_assert_first_change(
            source_module, cache, ("root",), since=precise, deadline=released)
        assert [o.source_path for o in _888_dashboard_quota_read(
            source_module, cache, ("root",), released)] == [
                "/private/waiting.jsonl"]
    finally:
        cache.close()
        stats.close()


def test_888_a_malformed_row_holding_a_slot_has_a_deadline(
    tmp_path, monkeypatch,
):
    """#888 S2 item 3, L4: a malformed row still occupies a SQL slot, so its
    demotion admits the valid row it was keeping out. Detects slots counted
    after malformed-row rejection, which leave that arrival undated."""
    rows = [
        # A relative source path fails interpretation but not the SQL.
        ("root", "relative/malformed.jsonl", 1, NOW - dt.timedelta(hours=2),
         "five-hour", 300, NOW + dt.timedelta(minutes=30), None),
        ("root", "/private/valid.jsonl", 2, NOW - dt.timedelta(hours=1),
         "five-hour-b", 300, NOW - dt.timedelta(minutes=10), None),
    ]
    source_module, cache, stats = _888_capped_quota_store(
        tmp_path, monkeypatch, rows, cap=1)
    try:
        assert _888_dashboard_quota_read(
            source_module, cache, ("root",), NOW) == (), (
            "precondition: the malformed row holds the only slot")
        deadline = _888_published_deadline(source_module, cache, stats, NOW)
        assert deadline == _888_slot_demotion(cache, NOW + dt.timedelta(minutes=30))
        _888_assert_first_change(
            source_module, cache, ("root",), since=NOW, deadline=deadline)
    finally:
        cache.close()
        stats.close()


def test_888_an_under_cap_row_leaving_the_window_is_a_deadline(
    tmp_path, monkeypatch,
):
    """#888 S2 item 3, L4: below the cap a row still leaves the 35-day
    population, at its precise exclusion; a demotion that only re-ranks rows is
    not a candidate there. Detects an under-cap exit with no deadline, and a
    ranking-only demotion that costs a rebuild."""
    old_capture = NOW - dt.timedelta(days=34)
    rows = [
        ("root", "/private/old.jsonl", 1, old_capture, "five-hour", 300,
         old_capture + dt.timedelta(hours=5), None),
        ("root", "/private/active.jsonl", 2, NOW - dt.timedelta(hours=1),
         "five-hour-b", 300, NOW + dt.timedelta(hours=1), None),
    ]
    source_module, cache, stats = _888_capped_quota_store(
        tmp_path, monkeypatch, rows, cap=5)
    try:
        five_hour_reset = NOW + dt.timedelta(hours=1)
        assert _888_published_deadline(
            source_module, cache, stats, NOW) == five_hour_reset
        deadline = _888_published_deadline(
            source_module, cache, stats, five_hour_reset)
        assert deadline == old_capture + dt.timedelta(days=35, microseconds=1)
        _888_assert_first_change(
            source_module, cache, ("root",), since=NOW, deadline=deadline)
    finally:
        cache.close()
        stats.close()


def test_888_each_rebuild_publishes_the_successor_selection_deadline(
    tmp_path, monkeypatch,
):
    """#888 S2 item 3, L4: the rebuild at one deadline publishes the next
    transition, and a rebuild after several elapsed transitions publishes only
    the ones still ahead of it. Detects a chain that stops after its first
    deadline, or that publishes an instant already passed."""
    first = NOW + dt.timedelta(minutes=30)
    second = NOW + dt.timedelta(minutes=90)
    anchor = NOW + dt.timedelta(hours=4)
    # Two active windows whose raw resets pass before their shared canonical
    # anchor, and two newer closed windows waiting outside the cap.
    rows = [
        ("root", "/private/a.jsonl", 1, NOW - dt.timedelta(hours=1),
         "five-hour", 300, first, None, 25.0, anchor),
        ("root", "/private/b.jsonl", 2, NOW - dt.timedelta(hours=1),
         "five-hour-b", 300, second, None, 25.0, anchor),
        ("root", "/private/closed.jsonl", 3, NOW - dt.timedelta(minutes=2),
         "five-hour-c", 300, NOW - dt.timedelta(minutes=1), None),
        ("root", "/private/closed.jsonl", 4, NOW - dt.timedelta(minutes=2),
         "five-hour-d", 300, NOW - dt.timedelta(minutes=1), None),
    ]
    source_module, cache, stats = _888_capped_quota_store(
        tmp_path, monkeypatch, rows, cap=2)
    try:
        first_deadline = _888_slot_demotion(cache, first)
        second_deadline = _888_slot_demotion(cache, second)
        assert _888_published_deadline(
            source_module, cache, stats, NOW) == first_deadline
        assert _888_published_deadline(
            source_module, cache, stats, first_deadline) == second_deadline
        _888_assert_first_change(
            source_module, cache, ("root",), since=first_deadline,
            deadline=second_deadline)
        past_both = second + dt.timedelta(minutes=1)
        assert _888_published_deadline(
            source_module, cache, stats, past_both) == anchor
        _888_assert_first_change(
            source_module, cache, ("root",), since=past_both, deadline=anchor)
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("case", ("crowded", "masked"))
def test_888_the_detail_route_agrees_with_the_snapshot_at_one_instant(
    tmp_path, monkeypatch, case,
):
    """#888 S2 item 3, L4: the cycle-detail route keeps its own request-time
    read, so at any instant it must agree with the snapshot the dashboard
    SERVES then: the generation built at NOW, rebuilt only once its published
    decision deadline has passed. ``crowded`` (#1222): a weekly window behind
    a full cap is visible to both before and after the rows ahead of it are
    demoted. ``masked``: the window's identity has a newer reading of an
    expired anchor, which hides it until that reading leaves the 35 days.
    Detects either route missing the cycle, or the snapshot still serving "no
    cycle" after a change the detail route already sees."""
    cap = 2
    weekly_reset = NOW + dt.timedelta(days=2)
    switch = NOW + dt.timedelta(minutes=30)
    if case == "crowded":
        rows = [("root", "/private/weekly.jsonl", 1,
                 NOW - dt.timedelta(hours=3), "weekly", 10_080, weekly_reset,
                 None)]
        rows += [
            ("root", "/private/five.jsonl", 10 + index,
             NOW - dt.timedelta(minutes=cap - index), "five-hour", 300, switch,
             None)
            for index in range(cap)
        ]
        expected = [weekly_reset] * 3
    else:
        masking = switch - dt.timedelta(days=35, microseconds=1)
        rows = [
            ("root", "/private/weekly.jsonl", 1,
             masking - dt.timedelta(hours=1), "weekly", 10_080, weekly_reset,
             None),
            ("root", "/private/weekly.jsonl", 2, masking, "weekly", 10_080,
             masking + dt.timedelta(days=1), None),
        ]
        expected = [None, None, weekly_reset]
    source_module, cache, stats = _888_capped_quota_store(
        tmp_path, monkeypatch, rows, cap=cap)
    # This bare store carries no projection certificate, which withholds the
    # hero cycle for reasons unrelated to the cap.
    monkeypatch.setattr(
        source_module, "codex_projection_coherence",
        lambda _context: SimpleNamespace(coherent=True))
    try:
        served = _888_build(source_module, cache, stats, NOW)
        published = []
        for instant in (NOW, switch - _ONE_MICROSECOND, switch):
            if source_module.codex_decision_deadline_passed(served, instant):
                served = _888_build(source_module, cache, stats, instant)
            cycle = served.data["hero"]["cycle"]
            snapshot_reset = (
                None if cycle is None
                else dt.datetime.fromisoformat(cycle["resets_at"]))
            detail = source_module.resolve_codex_cycle_detail_identity(
                cache, source_root_keys=("root",), now_utc=instant,
                stats_conn=stats,
            )
            assert detail.resets_at == snapshot_reset, (instant, cycle)
            published.append(snapshot_reset)
        assert published == expected
    finally:
        cache.close()
        stats.close()


def _1222_cycles(source_module, observations, now_utc):
    """Each account's resolved weekly cycle, by its public decision."""
    try:
        cycles = source_module._resolve_codex_weekly_cycle(
            observations, now_utc)
    except source_module.CodexCycleUnavailable:
        return {}
    return {
        (cycle.quota_identity.account_key if cycle.quota_identity else None):
        (cycle.quota_identity, cycle.start_at, cycle.resets_at)
        for cycle in cycles
    }


@pytest.mark.parametrize("reverse", (False, True))
def test_1241_a_stale_report_cannot_displace_the_hidden_reset(
    tmp_path, monkeypatch, reverse,
):
    """A single stale capture can fill the cap or be a competing supplement."""
    def at(h, m=0):
        return NOW.replace(hour=h, minute=m)
    rows = [
        ("root", "/a", 1, at(15, 50), "limit", 300, at(19), "acct-a", 78),
        ("root", "/a", 2, at(16, 10), "limit", 300, at(21), "acct-a", 8),
        ("root", "/a", 3, at(17, 20), "limit", 300, at(19), "acct-a", 80),
        ("root", "/b", 4, at(17, 21), "limit", 300, at(19), "acct-b", 55),
    ]
    if reverse:
        rows.reverse()
    source, cache, stats = _888_capped_quota_store(tmp_path, monkeypatch, rows, cap=1)
    try:
        for now in (at(17, 21), at(19)):
            read = _888_dashboard_quota_read(source, cache, ("root",), now)
            if now < at(19):
                assert [(o.identity.account_key, o.used_percent)
                        for o in read if o.supplement] == [("acct-a", 8)]
            expected = {"acct-a": 8, "acct-b": 55} if now < at(19) else {"acct-a": 8}
            assert source._codex_account_five_hour_percent(read, now) == expected
    finally:
        cache.close()
        stats.close()

@pytest.mark.parametrize("cap", (5, 1000))
@pytest.mark.parametrize("newer_first", (False, True))
def test_1222_another_accounts_newer_rows_cannot_crowd_out_a_live_cycle(
    tmp_path, monkeypatch, cap, newer_first,
):
    """#1222: account B's newer active weekly rows fill the cap, so account
    A's live weekly window is never read and A's cycle reads unavailable while
    its boundary is live. Detects a cycle that exists in the store but not on
    the dashboard, at a small cap and at the production one."""
    rows = [("root", "/private/a.jsonl", 1, NOW - dt.timedelta(hours=3),
             "weekly", 10_080, NOW + dt.timedelta(days=2), "acct-a")]
    rows += [
        ("root", "/private/b.jsonl", 10 + index,
         NOW - dt.timedelta(seconds=cap - index), "weekly", 10_080,
         NOW + dt.timedelta(days=3), "acct-b")
        for index in range(cap)
    ]
    if newer_first:
        rows.reverse()
    source_module, cache, stats = _888_capped_quota_store(
        tmp_path, monkeypatch, rows, cap=cap)
    try:
        capped = _888_dashboard_quota_read(source_module, cache, ("root",), NOW)
        monkeypatch.setattr(
            source_module, "DASHBOARD_QUOTA_OBSERVATION_LIMIT", None)
        full = _888_dashboard_quota_read(source_module, cache, ("root",), NOW)
        expected = _1222_cycles(source_module, full, NOW)
        assert set(expected) == {"acct-a", "acct-b"}, (
            "precondition: both accounts hold a live cycle", expected)
        assert _1222_cycles(source_module, capped, NOW) == expected
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("shape", (
    "malformed_newest", "burst", "one_row_inside", "leaving", "no_summary"))
def test_1222_the_supplement_reads_the_newest_valid_row_of_a_hidden_window(
    tmp_path, monkeypatch, shape,
):
    """#1222: what the supplement adds for a hidden window. Detects a newest
    row that cannot be read hiding the valid one under it, a burst of
    readings in one second (more than the cap) hiding the newest of them, one
    physical row returned twice, a supplement that leaves the 35 days with no
    deadline, and a store without the maintained summary answering differently
    from before."""
    cap = 4
    reset = NOW + dt.timedelta(days=2)
    newest = NOW - dt.timedelta(hours=3)

    def a_row(offset, captured, percent, path="/private/a.jsonl"):
        return ("root", path, offset, captured, "weekly", 10_080, reset,
                "acct-a", percent)

    rows = [a_row(1, newest - dt.timedelta(minutes=5), 20.0),
            a_row(2, newest, 27.0)]
    crowd = cap
    if shape == "malformed_newest":
        # A relative path passes the SQL and fails interpretation.
        rows += [a_row(3, newest + dt.timedelta(minutes=1), 90.0,
                       path="relative/a.jsonl"),
                 a_row(4, newest + dt.timedelta(minutes=2), 91.0,
                       path="relative/a.jsonl")]
    elif shape == "burst":
        # The newest of the second is stored first, so reading only some of
        # its rows would miss it.
        rows += [a_row(30 - tick, newest + dt.timedelta(milliseconds=tick),
                       20.0 + tick) for tick in range(cap + 4, 0, -1)]
    elif shape == "one_row_inside":
        crowd = cap - 1
    elif shape == "leaving":
        # Only its canonical anchor still lies ahead.
        rows = [a_row(1, NOW - dt.timedelta(days=34), 27.0)[:6] + (
            NOW - dt.timedelta(days=30), "acct-a", 27.0, reset)]
    rows += [("root", "/private/b.jsonl", 100 + index,
              NOW - dt.timedelta(seconds=index + 1), "weekly", 10_080,
              NOW + dt.timedelta(days=3), "acct-b", 60.0)
             for index in range(crowd)]
    source_module, cache, stats = _888_capped_quota_store(
        tmp_path, monkeypatch, rows, cap=cap)
    try:
        if shape == "no_summary":
            cache.execute("DROP TRIGGER trg_qws_latest_upd")
            cache.commit()
        accumulator = sys.modules["_cctally_quota"].QuotaSelectionDeadline()
        read = tuple(source_module._cached_codex_quota_observations(
            source_root_keys=("root",), cache_conn=cache, memoize=False,
            captured_at_or_after=NOW - dt.timedelta(days=35), active_at=NOW,
            max_rows=cap, selection_deadline=accumulator))
        hidden = [(o.line_offset, o.used_percent, o.supplement) for o in read
                  if o.identity.account_key == "acct-a"]
        assert hidden == {
            "malformed_newest": [(2, 27.0, True)],
            "burst": [(22, 28.0, True)],
            "one_row_inside": [(2, 27.0, False)],
            "leaving": [(1, 27.0, True)],
            "no_summary": [],
        }[shape]
        assert len(read) == cap + sum(o.supplement for o in read)
        # The crowd's reset is a slot's demotion; the supplemented window
        # stops being live a day earlier.
        assert accumulator.at == {
            "no_summary": _888_slot_demotion(cache, NOW + dt.timedelta(days=3)),
            "one_row_inside": _888_slot_demotion(cache, reset),
            "leaving": NOW + dt.timedelta(days=1, microseconds=1),
        }.get(shape, reset)
    finally:
        cache.close()
        stats.close()


def test_1222_an_equal_percent_tie_does_not_depend_on_the_cap(
    tmp_path, monkeypatch,
):
    """#1222: one account reports one window at one percent from two roots.
    The baseline is the first row of a run of equal readings, so its capture
    depends on how much of the run was read. Detects a card whose spend moves
    to the other root's when another account's activity fills the cap."""
    cap = 3
    reset = NOW + dt.timedelta(days=2)
    # root-a: a run whose newest part fills the cap. root-b: one reading,
    # newer than the first of that run and older than the part inside the cap.
    rows = [("root-a", "/private/a.jsonl", 1 + n,
             NOW - dt.timedelta(minutes=5 * n + 1), "weekly", 10_080, reset,
             "acct-a", 40.0) for n in range(8)]
    rows.append(("root-b", "/private/b.jsonl", 1,
                 NOW - dt.timedelta(minutes=22), "weekly", 10_080, reset,
                 "acct-a", 40.0))
    source_module, cache, stats = _888_capped_quota_store(
        tmp_path, monkeypatch, rows, cap=cap)
    try:
        winners = []
        for limit in (cap, None):
            monkeypatch.setattr(
                source_module, "DASHBOARD_QUOTA_OBSERVATION_LIMIT", limit)
            (cycle,) = source_module._resolve_codex_weekly_cycle(
                _888_dashboard_quota_read(
                    source_module, cache, ("root-a", "root-b"), NOW), NOW)
            winners.append((cycle.source_root_keys, cycle.start_at,
                            cycle.resets_at, cycle.used_percent))
        assert winners[0] == winners[1]
        assert winners[0][0] == ("root-b",)
    finally:
        cache.close()
        stats.close()


def _1222_answer(source_module, observations, now_utc):
    """What the dashboard decides from one read: every account's cycle, and
    every live identity's baseline and newest eligible capture. The account is
    part of the identity, so this carries ownership too."""
    from _lib_quota import build_history, quota_freshness, select_baseline

    try:
        cycles = source_module._resolve_codex_weekly_cycle(
            observations, now_utc)
    except source_module.CodexCycleUnavailable:
        cycles = []
    answer = {
        ("cycle", cycle.quota_identity.account_key): (
            cycle.quota_identity.logical_limit_key, cycle.used_percent,
            cycle.resets_at, cycle.evidence_stale)
        for cycle in cycles
    }
    for history in build_history(observations):
        baseline = select_baseline(history.observations, now_utc)
        if baseline is None or baseline.canonical_resets_at <= now_utc:
            continue
        identity = history.identity
        weekly = identity.window_minutes == 10_080
        answer[(identity.logical_limit_key, identity.account_key)] = (
            baseline.used_percent, baseline.canonical_resets_at,
            max(o.captured_at for o in history.physical_observations
                if o.captured_at <= now_utc
                and o.canonical_resets_at == baseline.canonical_resets_at),
            # The clock re-derives a five-hour row's freshness on its own.
            quota_freshness(history.physical_observations, now_utc).state
            if weekly else None,
        )
    return answer


@pytest.mark.parametrize("plan", ("indexed", "single_statement"))
def test_1222_a_capped_read_answers_like_an_uncapped_one_at_every_transition(
    tmp_path, monkeypatch, plan,
):
    """#1222: on one crowded store, the capped read must decide what the
    uncapped one decides at every instant where time alone can change the
    answer, and a generation rebuilt only at its published deadlines must
    never serve a stale answer. Detects a window lost or wrongly owned under
    the cap, a live cycle hidden by a retired reading, and a
    transition whose deadline is missing, late or already passed."""
    import _cctally_quota as quota

    cap = 5
    week, five = 10_080, 300
    hours = lambda n: dt.timedelta(hours=n)
    path = "/private/%s.jsonl"
    rows = [
        # The cap: an unattributed window whose two identified accounts must
        # both be seen (one is outside), and another account's newer rows.
        ("root", path % "shared", 1, NOW - dt.timedelta(seconds=1), "shared",
         week, NOW + hours(48), None, 11.0),
        ("root", path % "shared", 2, NOW - dt.timedelta(seconds=2), "shared",
         week, NOW + hours(48), "acct-p", 12.0),
        ("root", path % "shared", 3, NOW - hours(4), "shared", week,
         NOW + hours(48), "acct-q", 13.0),
        *(("root", path % "crowd", 10 + n, NOW - dt.timedelta(seconds=10 + n),
           "crowd", week, NOW + hours(140), "acct-b", 60.0)
          for n in range(cap)),
        # The newest reading's anchor passes first. The later-starting
        # window stays live on both sides of that obsolete reset.
        ("root", path % "passed", 20, NOW - hours(1), "passed", week,
         NOW + hours(1), "acct-v", 5.0),
        ("root", path % "passed", 21, NOW - hours(5), "passed", week,
         NOW + hours(72), "acct-v", 80.0),
        # Two captures of one second around `now`. Their raw reset has passed,
        # so nothing but the supplement and its own deadlines sees them.
        ("root", path % "second", 30, NOW - hours(0.2), "second", week,
         NOW - hours(1), "acct-s", 29.0, NOW + hours(6)),
        ("root", path % "second", 31, NOW + dt.timedelta(seconds=0.1),
         "second", week, NOW - hours(1), "acct-s", 30.0, NOW + hours(6)),
        ("root", path % "second", 32, NOW + dt.timedelta(seconds=0.4),
         "second", week, NOW - hours(1), "acct-s", 31.0, NOW + hours(6)),
        # One window under two raw resets: the unattributed reading is owned
        # by the account seen on the other spelling.
        ("root", path % "jitter", 40, NOW - dt.timedelta(minutes=40),
         "jitter", week, NOW + hours(4) + dt.timedelta(seconds=7), None, 41.0,
         NOW + hours(4)),
        ("root", path % "jitter", 41, NOW - dt.timedelta(minutes=50),
         "jitter", week, NOW + hours(4), "acct-j", 40.0, NOW + hours(4)),
        ("root", path % "five", 50, NOW - dt.timedelta(minutes=30), "five",
         five, NOW + dt.timedelta(minutes=90), "acct-j", 70.0),
        # An operator attribution that applies, and one the window's own
        # identified account suppresses.
        ("root", path % "asserted", 60, NOW - hours(3), "asserted", week,
         NOW + hours(5), None, 51.0),
        ("root", path % "refused", 70, NOW - hours(3), "refused", week,
         NOW + hours(7), None, 53.0),
        ("root", path % "refused", 71, NOW - hours(6), "refused", week,
         NOW + hours(7), "acct-x", 52.0),
    ]
    source_module, cache, stats = _888_capped_quota_store(
        tmp_path, monkeypatch, rows, cap=cap)
    for limit, account, reset in (
        ("asserted", "acct-o", NOW + hours(5)),
        ("refused", "acct-z", NOW + hours(7)),
    ):
        cache.execute(
            "INSERT INTO codex_window_attributions (op_id, account_key,"
            " source_root_key, logical_limit_key, observed_slot,"
            " window_minutes, raw_resets_at_utc, canonical_resets_at_utc,"
            " asserted_at_utc, retracted_by_op_id)"
            " VALUES (?, ?, 'root', ?, 'primary', ?, ?, ?, ?, NULL)",
            (f"o:{limit}", account, limit, week,
             json.dumps([reset.isoformat()]), reset.isoformat(),
             NOW.isoformat()))
    cache.commit()
    if plan == "single_statement":
        real_objects = quota._codex_quota_read_objects
        monkeypatch.setattr(quota, "_codex_quota_read_objects", lambda conn: (
            real_objects(conn) - set(quota._CODEX_QUOTA_RECENT_INDEXES)))

    def read(now_utc, max_rows, deadline=None):
        return quota.load_codex_quota_observations(
            source_root_keys=("root",), cache_conn=cache,
            captured_at_or_after=now_utc - dt.timedelta(days=35),
            active_at=now_utc, max_rows=max_rows, selection_deadline=deadline)

    def build(now_utc):
        accumulator = quota.QuotaSelectionDeadline()
        observations = read(now_utc, cap, accumulator)
        try:
            cycles = source_module._resolve_codex_weekly_cycle(
                observations, now_utc)
        except source_module.CodexCycleUnavailable:
            cycles = []
        return (
            _1222_answer(source_module, observations, now_utc),
            source_module._codex_next_decision_at(
                observations, cycles, now_utc,
                selection_deadline=accumulator.at))

    instants = {NOW}
    for _root, _path, _line, captured, _limit, window, reset, _account, \
            _percent, *canonical in rows:
        anchor = canonical[0] if canonical else reset
        for instant in (
            captured, captured + dt.timedelta(days=35), reset, anchor,
            anchor - dt.timedelta(minutes=window),
            captured + dt.timedelta(
                seconds=quota._lib_quota.stale_after_seconds(window) + 1),
        ):
            whole = instant.replace(microsecond=0)
            instants |= {
                instant - _ONE_MICROSECOND, instant,
                instant + _ONE_MICROSECOND, whole,
                whole + dt.timedelta(seconds=1)}
    samples = sorted(instant for instant in instants if instant >= NOW)
    seen: "dict[object, set]" = {}
    hidden = set()
    try:
        served = deadline = None
        for instant in samples:
            full = _1222_answer(source_module, read(instant, None), instant)
            cold, following = build(instant)
            assert cold == full, instant
            if served is None or (
                    deadline is not None and instant >= deadline):
                served, deadline = cold, following
                assert deadline is None or deadline > instant, deadline
            assert served == cold, (instant, deadline)
            for key in {row[4] for row in rows}:
                seen.setdefault(key, set()).add(repr(sorted(
                    item for item in full.items() if item[0][0] == key)))
            with monkeypatch.context() as patch:
                patch.setattr(quota, "_codex_quota_latest_summary_ready",
                              lambda _objects: False)
                bare = _1222_answer(source_module, read(instant, cap), instant)
            hidden |= {key[0] for key in full
                       if bare.get(key) != full[key]}
        # Non-vacuity: every case changes its answer over time, and every one
        # but the crowd itself is answered wrongly without the supplement.
        assert all(len(answers) > 1 for answers in seen.values()), seen
        assert hidden >= {row[4] for row in rows} - {"crowd"}, hidden
    finally:
        cache.close()
        stats.close()


def _888_two_account_store(
    tmp_path, monkeypatch, observations_for, *, deadline,
):
    """A decorated two-account Codex store whose quota read returns
    ``observations_for(root)`` and reports ``deadline`` as its selection
    deadline: the instant another account's cap membership changes."""
    from test_codex_account_read_model import _decorate, _split_corpus_accounts

    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    root = _cache_root_key(cache)
    _split_corpus_accounts(cache)
    _decorate(stats)
    observations = observations_for(root)

    def load(**kwargs):
        accumulator = kwargs.get("selection_deadline")
        if accumulator is not None:
            accumulator.consider(deadline)
        return observations

    monkeypatch.setattr(source_module, "load_codex_quota_observations", load)
    return source_module, cache, stats, root


def _888_quota_observation(root, account_key, *, window_minutes, captured_at,
                           resets_at, used_percent, line_offset):
    return QuotaObservation(
        identity=QuotaWindowIdentity(
            source="codex", source_root_key=root, logical_limit_key="limit",
            observed_slot="primary", window_minutes=window_minutes,
            account_key=account_key,
        ),
        captured_at=captured_at, used_percent=used_percent,
        resets_at=resets_at,
        source_path=f"/private/{account_key[:4]}-888.jsonl",
        line_offset=line_offset,
    )


def _888_weekly_pair(root, accounts):
    """One live weekly window per account, captured ten minutes ago."""
    return tuple(
        _888_quota_observation(
            root, account, window_minutes=10_080,
            captured_at=NOW - dt.timedelta(minutes=10),
            resets_at=NOW + dt.timedelta(days=2), used_percent=used,
            line_offset=1)
        for account, used in accounts
    )


def test_1241_a_retired_report_never_replaces_an_account_cards_reading(
    tmp_path, monkeypatch,
):
    """The overlap on one account must not retire another account's window."""
    from test_dashboard_accounts_wire import _ACCT_A, _ACCT_B

    def observations_for(root):
        rows = list(_888_weekly_pair(root, ((_ACCT_A, 40.0), (_ACCT_B, 55.0))))
        for account, age, remaining, percent in (
            (_ACCT_A, 90, 100, 78), (_ACCT_A, 70, 220, 8),
            (_ACCT_A, 0, 100, 80), (_ACCT_B, 5, 100, 55),
        ):
            rows.append(_888_quota_observation(
                root, account, window_minutes=300, used_percent=percent,
                resets_at=NOW + dt.timedelta(minutes=remaining),
                captured_at=NOW - dt.timedelta(minutes=age), line_offset=len(rows)))
        return tuple(rows)

    source, cache, stats, _root = _888_two_account_store(
        tmp_path, monkeypatch, observations_for, deadline=NOW + dt.timedelta(days=1))
    try:
        state = _888_build(source, cache, stats, NOW)
        cards = {row["accountKey"]: row["fiveHourPercent"]
                 for row in state.data["accounts"]}
        assert (cards[_ACCT_A], cards[_ACCT_B]) == (8, 55)
    finally:
        cache.close()
        stats.close()


def test_888_a_warm_child_equals_a_cold_build_across_a_selection_deadline(
    tmp_path, monkeypatch,
):
    """#888 S2 item 3, V4: a rebuild at another account's selection deadline
    leaves account A's observations unchanged, while A's future-dated capture
    becomes eligible at the same instant. Detects a focused child served from
    its cached build with the percentage it had before that capture counted."""
    from test_dashboard_accounts_wire import _ACCT_A, _ACCT_B

    deadline = NOW + dt.timedelta(minutes=10)
    five_reset = NOW + dt.timedelta(hours=4)

    def observations_for(root):
        rows = list(_888_weekly_pair(root, ((_ACCT_A, 40.0), (_ACCT_B, 55.0))))
        for account in (_ACCT_A, _ACCT_B):
            rows.append(_888_quota_observation(
                root, account, window_minutes=300,
                captured_at=NOW - dt.timedelta(minutes=10),
                resets_at=five_reset, used_percent=12.0, line_offset=2))
        # Only A's: captured ahead of NOW, eligible from the deadline on.
        rows.append(_888_quota_observation(
            root, _ACCT_A, window_minutes=300,
            captured_at=NOW + dt.timedelta(minutes=10),
            resets_at=five_reset, used_percent=30.0, line_offset=3))
        return tuple(rows)

    source_module, cache, stats, _root = _888_two_account_store(
        tmp_path, monkeypatch, observations_for, deadline=deadline)
    try:
        first = _888_build(source_module, cache, stats, NOW)
        assert first.clock_data["codex_next_decision_at"] == deadline
        assert _ACCT_A in source_module._CODEX_ACCOUNT_SCOPE_CACHE, (
            "precondition: the focused child was cached at NOW")
        warm = _888_build(source_module, cache, stats, deadline)
        source_module.reset_codex_account_scope_cache()
        cold = _888_build(source_module, cache, stats, deadline)
        cold_quota = cold.data["account_scopes"][_ACCT_A]["quota"]
        assert cold_quota != first.data["account_scopes"][_ACCT_A]["quota"], (
            "precondition: A's child changes across the deadline")
        assert warm.data["account_scopes"][_ACCT_A]["quota"] == cold_quota
    finally:
        cache.close()
        stats.close()


def test_888_a_block_ending_at_a_selection_deadline_rebuilds_its_child(
    tmp_path, monkeypatch,
):
    """#888 S2 item 3, W2: account A's five-hour block ends at the very
    instant another account's selection deadline rebuilds the source, with
    every A capture already eligible. Detects a focused child, and the merged
    block list that prefers the child's rows, still flagging the ended block
    active."""
    from test_codex_account_read_model import _seed_5h_block
    from test_dashboard_accounts_wire import _ACCT_A, _ACCT_B

    # Before the weekly evidence's own fresh -> stale deadline (NOW + 50 min).
    block_end = NOW + dt.timedelta(minutes=30)

    def observations_for(root):
        rows = list(_888_weekly_pair(root, ((_ACCT_A, 40.0), (_ACCT_B, 55.0))))
        rows.append(_888_quota_observation(
            root, _ACCT_A, window_minutes=300,
            captured_at=NOW - dt.timedelta(minutes=10), resets_at=block_end,
            used_percent=12.0, line_offset=2))
        rows.append(_888_quota_observation(
            root, _ACCT_B, window_minutes=300,
            captured_at=NOW - dt.timedelta(minutes=10),
            resets_at=NOW + dt.timedelta(hours=4), used_percent=30.0,
            line_offset=2))
        return tuple(rows)

    source_module, cache, stats, root = _888_two_account_store(
        tmp_path, monkeypatch, observations_for, deadline=block_end)
    _seed_5h_block(stats, root=root, account_key=_ACCT_A, limit_key="limit",
                   start_at=block_end - dt.timedelta(hours=5),
                   resets_at=block_end)

    def a_blocks(state):
        return state.data["account_scopes"][_ACCT_A]["quota"]["blocks"]

    try:
        first = _888_build(source_module, cache, stats, NOW)
        assert [block["is_active"] for block in a_blocks(first)] == [True], (
            "precondition: A's block is live at NOW")
        assert first.clock_data["codex_next_decision_at"] == block_end
        warm = _888_build(source_module, cache, stats, block_end)
        source_module.reset_codex_account_scope_cache()
        cold = _888_build(source_module, cache, stats, block_end)
        assert [block["is_active"] for block in a_blocks(cold)] == [False], (
            "precondition: the block has ended at the deadline")
        assert a_blocks(warm) == a_blocks(cold)
        assert warm.data["quota"]["blocks"] == cold.data["quota"]["blocks"]
    finally:
        cache.close()
        stats.close()


def test_1222_a_block_that_ends_between_two_ticks_stops_being_active():
    """#1222: an idle dashboard re-derives a five-hour block's activity from
    its own bounds. Detects a finished block still shown as running, for the
    provider or for one account, until something else rebuilds the source."""
    from _lib_dashboard_sources import SourceDashboardState

    source_module = sys.modules["_cctally_dashboard_sources"]
    end = NOW + dt.timedelta(minutes=30)
    quota = {
        "summary": {"window_count": 1, "active_window_count": 0,
                    "latest_percent": None, "freshness": "unavailable",
                    "active": ()},
        "histories": (), "milestones": (), "cycle_index": (),
        "blocks": ({
            "key": "block", "start_at": (end - dt.timedelta(hours=5)).isoformat(),
            "end_at": end.isoformat(), "is_active": True, "cost_usd": 1.0},),
    }
    state = SourceDashboardState(
        source="codex", availability="ok", freshness="fresh", warnings=(),
        data_version="1222", last_success_at=NOW, capabilities={},
        data={"quota": quota, "account_scopes": {"acct-a": {"quota": quota}}},
    )

    def active(at):
        data = source_module.refresh_codex_source_clock(
            state, now_utc=at).data
        return [scope["quota"]["blocks"][0]["is_active"] for scope in
                (data, data["account_scopes"]["acct-a"])]

    assert active(end - _ONE_MICROSECOND) == [True, True]
    assert active(end) == [False, False]
    assert source_module._reclock_quota_domain(
        quota, now_utc=NOW) == quota, "an unchanged domain must compare equal"


def _1222_scope(source_module, observations, *, publish=True, now_utc=NOW,
                account_key=None, decorated=False):
    """One scope's quota domain and its resolved cycle, built as the source
    build builds them."""
    try:
        (cycle,) = source_module._resolve_codex_weekly_cycle(
            observations, now_utc)
    except source_module.CodexCycleUnavailable:
        cycle = None
    cache = sqlite3.connect(":memory:")
    stats = sqlite3.connect(":memory:")
    try:
        return cycle, source_module._quota_read_model(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=now_utc, display_tz_name="UTC"),
            observations, account_key=account_key, decorated=decorated,
            weekly_cycle=cycle, publish_weekly_selection=publish)
    finally:
        cache.close()
        stats.close()


def _1222_weekly(limit, percent, *, days=2, minutes_ago=10, **extra):
    return _quota_observation(
        root="root", window_minutes=10_080, logical_limit_key=limit,
        resets_at=NOW + dt.timedelta(days=days), used_percent=percent,
        captured_at=NOW - dt.timedelta(minutes=minutes_ago), **extra)


def test_1222_the_scope_names_the_weekly_window_its_card_shows():
    """#1222: with several live weekly windows the client must not choose one
    for itself. Detects a scope that names no winner, names another window
    than its card shows, stays silent when no cycle resolved, or changes the
    ordinary one-window payload."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    fresh, stale = (_1222_weekly("fresh", 25.0),
                    _1222_weekly("stale", 80.0, days=3, minutes_ago=180))

    cycle, quota = _1222_scope(source_module, (stale, fresh))
    (winner,) = (row for row in quota["histories"]
                 if row["current_percent"] == cycle.used_percent)
    assert cycle.used_percent == 25.0, "precondition: the fresh window wins"
    assert quota["current_weekly_key"] == winner["key"]
    assert not any("current_weekly" in row for row in quota["histories"])

    # Two fresh boundaries conflict; a window that has not started yet is
    # live to the clock and refused by the resolver.
    for unresolved in (
        (fresh, _1222_weekly("other", 30.0, days=3)),
        (_1222_weekly("ahead", 5.0, days=8),),
    ):
        cycle, quota = _1222_scope(source_module, unresolved)
        assert cycle is None
        assert quota["summary"]["active_window_count"] == len(unresolved)
        assert quota["current_weekly_key"] is None

    for ordinary, publish in (
        ((fresh,), True), ((), True), ((stale, fresh), False)):
        _cycle, quota = _1222_scope(source_module, ordinary, publish=publish)
        assert "current_weekly_key" not in quota


def test_1222_the_winner_and_its_crossings_survive_the_caps(monkeypatch):
    """#1222: the 250-row caps rank active rows by opaque key and crossings by
    recency. Detects the window the card shows, or its milestone ladder,
    dropped in favour of a sibling's."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    cap = 3
    monkeypatch.setattr(source_module, "SOURCE_HISTORY_LIMIT", cap)
    # The winner sorts last among the opaque keys, so today's order drops it.
    limits = sorted(
        (f"limit-{n}" for n in range(6)),
        key=lambda limit: source_module.dashboard_resource_key(
            "quota", "codex", "root", limit, "primary", 10_080))
    observations = [
        _1222_weekly(limit, 20.0 + tick, days=3, minutes_ago=150 - tick,
                     line_offset=1 + tick)
        for limit in limits[:-1] for tick in range(5)
    ] + [
        _1222_weekly(limits[-1], 10.0, minutes_ago=300, line_offset=1),
        _1222_weekly(limits[-1], 12.0, minutes_ago=200, line_offset=2),
        _1222_weekly(limits[-1], 12.0, minutes_ago=5, line_offset=3),
    ]
    cycle, quota = _1222_scope(source_module, tuple(observations))
    assert cycle.quota_identity.logical_limit_key == limits[-1]
    key = quota["current_weekly_key"]
    assert key in {row["key"] for row in quota["histories"]}
    assert key in {row["key"] for row in quota["summary"]["active"]}
    assert len(quota["histories"]) == cap
    captured = [row["captured_at"] for row in quota["milestones"]]
    assert captured == sorted(captured, reverse=True) and len(captured) == cap
    assert [row["percent"] for row in quota["milestones"]
            if row["quota_key"] == key] == [11, 12]


@pytest.mark.parametrize("sibling", ("closed", "live"))
def test_1222_a_winner_that_shares_its_key_is_marked(sibling):
    """#1222: a row's key names no account, so an install's older unattributed
    window can share the winner's. Detects a client that finds the wrong row
    by key, at build and after a clock tick."""
    from _lib_dashboard_sources import SourceDashboardState

    source_module = sys.modules["_cctally_dashboard_sources"]
    observations = (
        _1222_weekly("weekly", 90.0, days=-1 if sibling == "closed" else 3,
                     minutes_ago=3_000 if sibling == "closed" else 180),
        _1222_weekly("weekly", 25.0, account_key="acct-a", line_offset=2),
    )
    cycles = source_module._resolve_codex_weekly_cycle(observations, NOW)
    (cycle,) = (c for c in cycles
                if c.quota_identity.account_key == "acct-a")
    cache, stats = sqlite3.connect(":memory:"), sqlite3.connect(":memory:")
    try:
        quota = source_module._quota_read_model(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC"),
            observations, decorated=False, weekly_cycle=cycle,
            publish_weekly_selection=True)
    finally:
        cache.close()
        stats.close()
    assert len({row["key"] for row in quota["histories"]}) == 1, (
        "precondition: the two rows share a key")
    clocked = source_module.refresh_codex_source_clock(
        SourceDashboardState(
            source="codex", availability="ok", freshness="fresh", warnings=(),
            data_version="1222", last_success_at=NOW, capabilities={},
            data={"quota": quota}),
        now_utc=NOW + dt.timedelta(minutes=1)).data["quota"]
    for domain in (quota, clocked):
        for rows in (domain["histories"], domain["summary"]["active"]):
            assert [row["current_percent"] for row in rows
                    if row.get("current_weekly")] == [25.0]
        if sibling == "closed":
            assert "current_weekly_key" not in domain
        else:
            assert domain["current_weekly_key"] == quota["histories"][0]["key"]


def test_1222_only_a_scope_with_one_cycle_names_its_winner(
    tmp_path, monkeypatch,
):
    """#1222, through the source build: an account's own scope names its
    winner, and the merged parent of several accounts, which has no single
    cycle, names none. Detects a merged view that presents one account's
    window as everybody's."""
    from test_dashboard_accounts_wire import _ACCT_A, _ACCT_B

    def observations_for(root):
        rows = list(_888_weekly_pair(root, ((_ACCT_A, 25.0), (_ACCT_B, 55.0))))
        stale = _888_quota_observation(
            root, _ACCT_A, window_minutes=10_080,
            captured_at=NOW - dt.timedelta(hours=3),
            resets_at=NOW + dt.timedelta(days=3), used_percent=80.0,
            line_offset=2)
        rows.append(dataclasses.replace(stale, identity=dataclasses.replace(
            stale.identity, logical_limit_key="other")))
        return tuple(rows)

    source_module, cache, stats, _root = _888_two_account_store(
        tmp_path, monkeypatch, observations_for,
        deadline=NOW + dt.timedelta(days=1))
    try:
        data = _888_build(source_module, cache, stats, NOW).data
    finally:
        cache.close()
        stats.close()
    scopes = data["account_scopes"]
    card = next(card for card in data["accounts"]
                if card["accountKey"] == _ACCT_A)
    (winner,) = (row for row in scopes[_ACCT_A]["quota"]["histories"]
                 if row["key"] == scopes[_ACCT_A]["quota"]["current_weekly_key"])
    assert winner["current_percent"] == card["weeklyPercent"] == 25.0
    assert "current_weekly_key" not in scopes[_ACCT_B]["quota"]
    assert "current_weekly_key" not in data["quota"]


def test_1222_a_supplement_is_no_crossing_and_no_boundary():
    """#1222: a supplement proves one reading, not the readings between it and
    the capped rows. Detects a percent crossing invented across that gap, and
    an accounting boundary at the supplement's instant."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    rows = (
        _1222_weekly("weekly", 10.0, minutes_ago=20, line_offset=1),
        _1222_weekly("weekly", 14.0, minutes_ago=10, line_offset=2),
    )
    for supplemented in (False, True):
        observations = (rows[0], dataclasses.replace(rows[1], supplement=supplemented))
        _cycle, quota = _1222_scope(source_module, observations)
        assert [row["percent"] for row in quota["milestones"]] == (
            [] if supplemented else [11, 12, 13, 14])
        assert quota["histories"][0]["current_percent"] == 14.0
        stats = sqlite3.connect(":memory:")
        try:
            boundaries = source_module._codex_population_boundaries(
                DashboardReadContext(
                    cache_conn=stats, stats_conn=stats, range_start=START,
                    now_utc=NOW, display_tz_name="UTC"),
                quota_observations=observations, quota_roots=(), instants=(),
                lo=NOW - dt.timedelta(hours=1), hi=NOW)
        finally:
            stats.close()
        assert (rows[1].captured_at in boundaries) is not supplemented


@pytest.mark.parametrize("five_hour", (False, True))
@pytest.mark.parametrize("captured", (False, True))
def test_1222_the_five_hour_correlation_reads_only_when_it_can_match(
    tmp_path, monkeypatch, five_hour, captured,
):
    """#1222: a live weekly window with crossings re-reads its root's whole
    week only to find five-hour readings. Detects that read made for a root
    that has none, a skip that loses the percent beside a crossing when the
    only live five-hour reading is unattributed and spelled 301 minutes, and
    captured evidence that keeps a week of readings to annotate one crossing."""
    from _cctally_quota import CodexQuotaBreakdownRow

    crossing = NOW - dt.timedelta(minutes=10)
    rows = [("root", "/private/a.jsonl", 1, crossing, "weekly", 10_080,
             NOW + dt.timedelta(days=2), "acct-a", 25.0),
            # Before the week began, so it can annotate no crossing.
            ("root", "/private/a.jsonl", 2, NOW - dt.timedelta(days=9),
             "five", 300, NOW - dt.timedelta(days=8), "acct-a", 70.0)]
    if five_hour:
        rows.extend(("root", "/private/a.jsonl", 3 + index,
                     NOW - dt.timedelta(minutes=30 + index), "five", 301,
                     NOW + dt.timedelta(hours=2), None, 33.0 - index)
                    for index in range(5))
    source_module, cache, stats = _888_capped_quota_store(
        tmp_path, monkeypatch, rows, cap=1000)
    monkeypatch.setattr(
        source_module, "codex_quota_breakdown",
        lambda *_args, **_kwargs: (CodexQuotaBreakdownRow(
            percent=25, captured_at=crossing, input_tokens=1,
            cached_input_tokens=0, output_tokens=1,
            reasoning_output_tokens=0, total_tokens=2, cost_usd=1.0,
            marginal_cost_usd=1.0),))
    real_read = source_module._cached_codex_quota_observations
    uncapped = []

    def read(**kwargs):
        if kwargs.get("max_rows") is None:
            uncapped.append(kwargs)
        return real_read(**kwargs)

    context = DashboardReadContext(
        cache_conn=cache, stats_conn=stats, range_start=START, now_utc=NOW,
        display_tz_name="UTC")
    try:
        observations = _888_dashboard_quota_read(
            source_module, cache, ("root",), NOW)
        monkeypatch.setattr(
            source_module, "_cached_codex_quota_observations", read)
        evidence = (source_module._capture_quota_breakdown_evidence(
            context, observations) if captured else None)
        quota = source_module._quota_read_model(
            context, observations, account_key="acct-a", decorated=False,
            captured_breakdowns=evidence)
    finally:
        cache.close()
        stats.close()
    (weekly,) = (row for row in quota["milestones"]
                 if row["window_minutes"] == 10_080)
    assert weekly["five_hour_percent"] == (33.0 if five_hour else None)
    assert bool(uncapped) is five_hour
    for crossings, readings in (evidence or {}).values():
        assert len(readings) <= len(crossings)


def test_1222_another_accounts_blocks_cannot_fill_the_block_cap(
    tmp_path, monkeypatch,
):
    """#1222: the block list is capped in SQL. Detects an account whose
    five-hour blocks vanish because another account on the same root holds
    enough newer ones, or because its own newer ones are orphaned, for an
    identified and for an unattributed scope."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    source_module = sys.modules["_cctally_dashboard_sources"]
    monkeypatch.setattr(source_module, "SOURCE_HISTORY_LIMIT", 2)
    stats = ns["open_db"]()
    cycle = source_module.CodexCycleBoundary(
        window_minutes=10_080, start_at=NOW - dt.timedelta(days=5),
        resets_at=NOW + dt.timedelta(days=2), source_root_keys=("root",))
    from test_codex_account_read_model import _seed_5h_block

    entries = []
    try:
        for index, account in enumerate(
                ("acct-b", "acct-b", "acct-b", "acct-a", "")):
            start = NOW - dt.timedelta(hours=6 * (index + 1))
            _seed_5h_block(
                stats, root="root", account_key=account, limit_key="five",
                start_at=start, resets_at=start + dt.timedelta(hours=5))
            entries.append(SimpleNamespace(
                timestamp=start + dt.timedelta(hours=1),
                source_root_key="root", model="gpt-5", cost_usd=1.0,
                input_tokens=1, cached_input_tokens=0, output_tokens=1,
                reasoning_output_tokens=0, total_tokens=2))
        for account in ("acct-a", ""):
            for index in range(3):
                start = NOW - dt.timedelta(hours=index + 1)
                _seed_5h_block(
                    stats, root="root", account_key=account,
                    limit_key="orphan", start_at=start,
                    resets_at=start + dt.timedelta(hours=5))
        stats.execute("UPDATE quota_window_blocks SET orphaned_at=? "
                      "WHERE logical_limit_key='orphan'", (NOW.isoformat(),))
        for account, index in (("acct-a", 3), ("unattributed", 4)):
            rows = source_module._quota_wire(
                stats, accounting_entries=entries, cycle=cycle, now_utc=NOW,
                display_tz_name="UTC", account_key=account, decorated=True)
            assert [(row["account_key"], row["start_at"]) for row in rows] == [
                (account,
                 (NOW - dt.timedelta(hours=6 * (index + 1))).isoformat())]
    finally:
        stats.close()


def _1074_block_row(root, key, reset, percent):
    return (root, key, reset.isoformat(),
            *[(reset - dt.timedelta(hours=5)).isoformat()] * 2,
            (reset - dt.timedelta(hours=1)).isoformat(), percent)


def _1074_seed_rows(stats, rows):
    stats.executemany(
        "INSERT INTO quota_window_blocks "
        "(source, source_root_key, logical_limit_key, observed_slot, "
        "window_minutes, resets_at_utc, nominal_start_at_utc, "
        "first_observed_at_utc, last_observed_at_utc, first_percent, "
        "current_percent, last_source_path, last_line_offset, generation) "
        "VALUES ('codex', ?, ?, 'primary', 300, ?, ?, ?, ?, 1, ?, '/r', 1, 'g')",
        rows)
    stats.commit()


#: Canonical-JSON order: the pool key sorts before the account's own.
_1074_POOL_KEY = '{"limitId":"codex","modelPool":"gpt-5.3-codex-spark"}'
_1074_ACCOUNT_KEY = '{"limitId":"codex","observedSlot":"primary"}'


def test_1241_blocks_keep_the_retired_row_inactive_across_ticks(tmp_path, monkeypatch):
    """Both rows retain the original bounds and account for their own spend."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    source = sys.modules["_cctally_dashboard_sources"]
    cycle = source.CodexCycleBoundary(
        window_minutes=10_080, start_at=NOW - dt.timedelta(days=6),
        resets_at=NOW + dt.timedelta(days=1), source_root_keys=("root",))
    old, new = NOW + dt.timedelta(hours=1), NOW + dt.timedelta(hours=3)
    stats = ns["open_db"]()
    try:
        _1074_seed_rows(stats, [
            _1074_block_row("root", "limit", old, 80),
            _1074_block_row("root", "limit", new, 8)])
        observations = [
            _quota_observation(
                root="root", window_minutes=300, resets_at=reset, used_percent=percent,
                captured_at=NOW + dt.timedelta(minutes=offset), line_offset=index)
            for index, (reset, percent, offset) in enumerate(
                [(old, 78, -90), (new, 8, -70), (old, 80, 5)])]
        wire = source._quota_wire(
            stats, cycle=cycle, now_utc=NOW, display_tz_name="UTC",
            observations=observations,
            accounting_entries=[SimpleNamespace(
                timestamp=NOW - dt.timedelta(hours=hours), source_root_key="root",
                model="gpt-5", cost_usd=1.0)
                for hours in (1, 3)])
        assert [(row["resets_at"], row["is_active"], row["cost_usd"],
                 row["current_percent"]) for row in wire] == [
            (new.isoformat(), True, 1.0, 8), (old.isoformat(), False, 1.0, 78)]
        assert not source._reclock_quota_block(
            wire[1], NOW + dt.timedelta(minutes=1))["is_active"]
    finally:
        stats.close()


def test_1241_spark_alias_jitter_is_one_five_hour_window(tmp_path, monkeypatch):
    """A few seconds between the anchors must not retire the newer reading."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    source = sys.modules["_cctally_dashboard_sources"]
    cycle = source.CodexCycleBoundary(
        window_minutes=10_080, start_at=NOW - dt.timedelta(days=6),
        resets_at=NOW + dt.timedelta(days=1), source_root_keys=("root",))
    reset = NOW + dt.timedelta(minutes=20)
    alias = '{"limitId":"codex_bengalfox"}'
    stats = ns["open_db"]()
    try:
        _1074_seed_rows(stats, [
            _1074_block_row("root", _1074_POOL_KEY, reset, 8),
            _1074_block_row("root", alias, reset + dt.timedelta(seconds=6), 80)])
        stats.execute(
            "UPDATE quota_window_blocks SET limit_name = ?, last_observed_at_utc = ?"
            " WHERE logical_limit_key = ?",
            ("GPT-5.3-Codex-Spark", (NOW - dt.timedelta(hours=1)).isoformat(), alias))
        windows = source._codex_five_hour_windows(stats, cycle=cycle, now_utc=NOW)
        assert [(row.pool, row.current_percent) for row in windows] == [
            ("gpt-5.3-codex-spark", 8)]
    finally:
        stats.close()

@pytest.mark.parametrize("shape", ("full_page", "crowded_reset", "two_pages"))
def test_1074_the_row_cap_never_hides_a_listed_windows_account_member(
    tmp_path, monkeypatch, shape,
):
    """#1074: the list reads 250 rows at a time. Detects an account window
    listed as its model pool because the page ended between the two, windows
    lost behind rows of another weekly cycle, and a read that stops after one
    continuation."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    source_module = sys.modules["_cctally_dashboard_sources"]
    assert source_module.SOURCE_HISTORY_LIMIT == 250
    cycle = source_module.CodexCycleBoundary(
        window_minutes=10_080, start_at=NOW - dt.timedelta(days=7),
        resets_at=NOW, source_root_keys=("root-a", "root-b"))
    if shape == "full_page":
        resets = [NOW - dt.timedelta(minutes=30 * (index + 1))
                  for index in range(125)]
        rows = [_1074_block_row("root-b", key, reset, percent)
                for reset in resets
                for key, percent in ((_1074_POOL_KEY, 36.0),
                                     (_1074_ACCOUNT_KEY, 9.0))]
        assert len(rows) == 250
        # The next week's rows are newer and belong to no window listed here.
        rows += [_1074_block_row(
            "root-b", _1074_POOL_KEY,
            NOW + dt.timedelta(hours=6, minutes=index), 50.0)
            for index in range(40)]
    else:
        # The pool is row 250 (or 500) of its reset, its account member next.
        resets = [NOW - dt.timedelta(hours=1)]
        rows = [_1074_block_row("root-a", f"crowd-{index:03d}", resets[0], 5.0)
                for index in range(249 if shape == "crowded_reset" else 499)]
        rows += [_1074_block_row("root-b", _1074_POOL_KEY, resets[0], 36.0),
                 _1074_block_row("root-b", _1074_ACCOUNT_KEY, resets[0], 9.0)]
    stats = ns["open_db"]()
    try:
        _1074_seed_rows(stats, rows)
        wire = source_module._quota_wire(
            stats, cycle=cycle, now_utc=NOW, display_tz_name="UTC",
            accounting_entries=[SimpleNamespace(
                timestamp=NOW - dt.timedelta(hours=hours),
                source_root_key="root-b", model="gpt-5", cost_usd=1.0,
                input_tokens=1, cached_input_tokens=0, output_tokens=1,
                reasoning_output_tokens=0, total_tokens=2)
                for hours in range(1, 24 * 7)])
    finally:
        stats.close()
    assert [row["resets_at"] for row in wire] == [
        reset.isoformat() for reset in resets]
    for row in wire:
        assert row["key"] == source_module.dashboard_resource_key(
            "block", "codex", "root-b", _1074_ACCOUNT_KEY, "primary", 300,
            row["resets_at"])
        assert row["current_percent"] == 9.0
        assert list(row["model_pools"]) == [
            {"model_pool": "gpt-5.3-codex-spark", "current_percent": 36.0}]


@pytest.mark.parametrize("change", ("became_supplement", "crossing_appears"))
def test_1222_a_cached_child_equals_a_cold_one(tmp_path, monkeypatch, change):
    """#1222: a focused account's scope is reused while its signature holds.
    Detects a scope that keeps a projected rate after its samples left the
    capped read, and one that never shows a crossing written a tick after the
    reading that caused it."""
    from _cctally_quota import CodexQuotaBreakdownRow
    from test_dashboard_accounts_wire import _ACCT_A, _ACCT_B

    later = {"on": False}

    def observations_for(root):
        first, other = _888_weekly_pair(
            root, ((_ACCT_A, 40.0), (_ACCT_B, 55.0)))
        return (dataclasses.replace(first, used_percent=35.0, line_offset=2,
                        captured_at=NOW - dt.timedelta(hours=2)), first, other)

    source_module, cache, stats, root = _888_two_account_store(
        tmp_path, monkeypatch, observations_for,
        deadline=NOW + dt.timedelta(days=1))
    if change == "became_supplement":
        monkeypatch.setattr(
            source_module, "load_codex_quota_observations",
            lambda **_kwargs: tuple(
                dataclasses.replace(o, supplement=later["on"]
                        and o.identity.account_key == _ACCT_A)
                for o in observations_for(root)))
    else:
        monkeypatch.setattr(
            source_module, "codex_quota_breakdown",
            lambda identity, *_args, **_kwargs: (CodexQuotaBreakdownRow(
                percent=40, captured_at=NOW - dt.timedelta(minutes=10),
                input_tokens=1, cached_input_tokens=0, output_tokens=1,
                reasoning_output_tokens=0, total_tokens=2, cost_usd=1.0,
                marginal_cost_usd=1.0),)
            if later["on"] and identity.account_key == _ACCT_A else ())
    try:
        source_module.reset_codex_account_scope_cache()
        first = _888_build(source_module, cache, stats, NOW)
        later["on"] = True
        warm = _888_build(source_module, cache, stats, NOW)
        source_module.reset_codex_account_scope_cache()
        cold = _888_build(source_module, cache, stats, NOW)
    finally:
        cache.close()
        stats.close()
    quotas = [state.data["account_scopes"][_ACCT_A]["quota"]
              for state in (first, warm, cold)]
    assert quotas[2] != quotas[0], "precondition: the change is visible"
    assert quotas[1] == quotas[2]


def test_857_a_future_capture_on_a_model_scoped_history_is_still_a_deadline():
    """The pool label is read from the BASELINE, and `limit_name` is not part of
    history identity, so a future capture can move a history out of the Spark
    pool. Skipping the history before its future captures were recorded missed
    that transition."""
    reset = NOW + dt.timedelta(days=2)
    standard_capture = NOW + dt.timedelta(seconds=10)
    observations = (
        _quota_observation(
            root="root", window_minutes=10_080, resets_at=reset,
            captured_at=NOW - dt.timedelta(minutes=10),
            limit_name="GPT-5.3-Codex-Spark",
        ),
        _quota_observation(
            root="root", window_minutes=10_080, resets_at=reset,
            captured_at=standard_capture, limit_name="Standard weekly",
            line_offset=2,
        ),
    )

    assert _cycle_verdict(observations, NOW) == "missing"
    assert _next_decision_at(observations) == standard_capture
    assert _cycle_verdict(observations, standard_capture - _ONE_MICROSECOND) == (
        "missing"
    )
    assert _cycle_verdict(observations, standard_capture) == ((reset, False),)


def test_codex_cycle_selects_one_full_identity_for_one_boundary():
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)

    cycle = source_module._resolve_codex_weekly_cycle((
        _quota_observation(
            root="root-a", window_minutes=10_080, resets_at=reset,
            logical_limit_key="limit-a", used_percent=25.0,
        ),
        _quota_observation(
            root="root-b", window_minutes=10_080, resets_at=reset,
            logical_limit_key="limit-b", observed_slot="secondary",
            used_percent=61.0,
        ),
    ), NOW)[0]  # #341: per-account list — single-account scenario -> 1 element

    assert cycle.resets_at == reset
    assert cycle.source_root_keys == ("root-b",)
    assert cycle.used_percent == 61.0
    assert cycle.quota_identity == QuotaWindowIdentity(
        source="codex", source_root_key="root-b",
        logical_limit_key="limit-b", observed_slot="secondary",
        window_minutes=10_080,
    )


@pytest.mark.parametrize(
    "observations, reason",
    (
        ((
            _quota_observation(root="root", window_minutes=300, resets_at=NOW + dt.timedelta(hours=4)),
        ), "missing"),
        ((
            _quota_observation(root="root-a", window_minutes=10_080, resets_at=NOW + dt.timedelta(days=1)),
            _quota_observation(root="root-b", window_minutes=10_080, resets_at=NOW + dt.timedelta(days=2)),
        ), "conflicting"),
        ((
            _quota_observation(root="root", window_minutes=10_080, resets_at=NOW),
        ), "missing"),
    ),
    ids=("five-hour-only", "conflicting-weekly-boundaries", "expired-weekly-boundary"),
)
def test_codex_cycle_rejects_missing_conflicting_or_expired_weekly_boundaries(
    observations: tuple[QuotaObservation, ...], reason: str,
):
    source_module = sys.modules["_cctally_dashboard_sources"]

    with pytest.raises(source_module.CodexCycleUnavailable, match=reason):
        source_module._resolve_codex_weekly_cycle(observations, NOW)


def _install_active_native_cycle(
    monkeypatch,
    source_module,
    *,
    reset: dt.datetime,
    now_utc: dt.datetime = NOW,
    root: str = "root",
) -> None:
    observations = (
        _quota_observation(
            root=root,
            window_minutes=300,
            resets_at=now_utc + dt.timedelta(hours=4),
            captured_at=now_utc - dt.timedelta(minutes=10),
        ),
        _quota_observation(
            root=root,
            window_minutes=10_080,
            resets_at=reset,
            captured_at=now_utc - dt.timedelta(minutes=10),
        ),
    )
    monkeypatch.setattr(
        source_module,
        "load_codex_quota_observations",
        lambda **_kwargs: observations,
    )


def test_codex_cycle_hero_uses_only_native_boundary_accounting_rows(tmp_path, monkeypatch):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)
    cycle_start = reset - dt.timedelta(days=7)
    try:
        for offset, line_offset in (
            (-dt.timedelta(microseconds=1), 20_001),
            (dt.timedelta(), 20_002),
            (NOW - cycle_start, 20_003),
            (NOW - cycle_start + dt.timedelta(microseconds=1), 20_004),
            (reset - cycle_start, 20_005),
        ):
            _insert_incomplete_accounting_row(
                cache,
                source_path=f"/cached/cycle-boundary-{line_offset}.jsonl",
                line_offset=line_offset,
                session_id=f"cycle-boundary-{line_offset}",
                timestamp=cycle_start + offset,
            )
        cache.commit()
        _install_active_native_cycle(
            monkeypatch, source_module, reset=reset, root=_cache_root_key(cache),
        )

        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="cycle-boundary-v1",
        )

        hero = state.data["hero"]
        assert hero["cycle"] == {
            "window_minutes": 10_080,
            "start_at": cycle_start.isoformat(),
            "resets_at": reset.isoformat(),
        }
        assert hero["total_tokens"] == 3_200
        assert hero["input_tokens"] == 2_400
        assert hero["cached_input_tokens"] == 600
        assert hero["output_tokens"] == 800
        assert hero["reasoning_output_tokens"] == 200
        assert state.capabilities["projects"].status == "supported"
        assert state.capabilities["projects"].semantics == "conversation-metadata-partial"
        assert state.data["periods"]["daily"]["rows"]
    finally:
        cache.close()
        stats.close()


def test_codex_cycle_failure_replaces_a_prior_generation_without_retained_hero_totals(
    tmp_path, monkeypatch,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        _install_active_native_cycle(
            monkeypatch, source_module, reset=NOW + dt.timedelta(days=2), root=_cache_root_key(cache),
        )
        coherent = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="cycle-coherent-v1",
        )
        assert coherent.capabilities["hero"].semantics == "native-reset-cycle"

        monkeypatch.setattr(
            source_module, "load_codex_quota_observations", lambda **_kwargs: (),
        )
        failed = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="cycle-failure-v2",
        )

        assert failed.availability == "partial"
        assert failed.freshness == "fresh"
        assert failed.data_version != coherent.data_version
        assert failed.capabilities["hero"].status == "unavailable"
        assert failed.capabilities["hero"].semantics == "missing-or-conflicting-native-cycle"
        assert failed.warnings[-1].code == "codex_cycle_unavailable"
        assert failed.warnings[-1].domain == "hero"
        assert failed.data["hero"]["cycle"] is None
        assert failed.data["hero"]["cost_usd"] is None
        assert failed.data["hero"]["input_tokens"] is None
        assert failed.data["hero"]["cached_input_tokens"] is None
        assert failed.data["hero"]["output_tokens"] is None
        assert failed.data["hero"]["reasoning_output_tokens"] is None
        assert failed.data["hero"]["total_tokens"] is None
        assert failed.data["periods"]["daily"]["rows"]
    finally:
        cache.close()
        stats.close()


_HERO_WIRE_KEYS = (
    "cost_usd", "input_tokens", "cached_input_tokens", "output_tokens",
    "reasoning_output_tokens", "total_tokens", "cycle", "quota", "budget",
    "alerts",
)


def _install_weekly_only_cycle(
    monkeypatch, source_module, *, reset: dt.datetime, root: str,
    captured_at: dt.datetime,
) -> None:
    """Freeze exactly one weekly observation so its freshness is the only variable."""
    monkeypatch.setattr(
        source_module,
        "load_codex_quota_observations",
        lambda **_kwargs: (
            _quota_observation(
                root=root,
                window_minutes=10_080,
                resets_at=reset,
                captured_at=captured_at,
            ),
        ),
    )


def _copy_accounting_row_at(cache: sqlite3.Connection, *, timestamp: dt.datetime,
                            source_path: str) -> None:
    """Clone a COMPLETE cached accounting row to a new instant (metadata stays healthy)."""
    row_id = cache.execute(
        "SELECT id FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()[0]
    cache.execute(
        "INSERT INTO codex_session_entries "
        "(source_path, line_offset, timestamp_utc, session_id, model, "
        "input_tokens, cached_input_tokens, output_tokens, reasoning_output_tokens, "
        "total_tokens, source_root_key, conversation_key) "
        "SELECT ?, ?, ?, session_id, model, input_tokens, cached_input_tokens, "
        "output_tokens, reasoning_output_tokens, total_tokens, source_root_key, "
        "conversation_key FROM codex_session_entries WHERE id=?",
        (source_path, 1, timestamp.isoformat(), row_id),
    )
    cache.commit()


def test_stale_weekly_baseline_retains_the_hero_and_stamps_cycle_freshness(
    tmp_path, monkeypatch,
):
    """#350 build-time contract (spec §3.2, §3.4, §5.5). The stale-but-future
    boundary keeps every backward-looking hero field, provider metadata is
    untouched, and staleness rides the hero-local freshness fields."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)
    try:
        root_key = _cache_root_key(cache)
        _copy_accounting_row_at(
            cache, timestamp=NOW - dt.timedelta(days=1),
            source_path="/private/350-in-cycle.jsonl",
        )
        context = DashboardReadContext(
            cache_conn=cache, stats_conn=stats, range_start=START,
            now_utc=NOW, display_tz_name="UTC",
        )
        _install_weekly_only_cycle(
            monkeypatch, source_module, reset=reset, root=root_key,
            captured_at=NOW - dt.timedelta(hours=2),
        )
        state = source_module.build_codex_source_state(
            context, data_version="stale-cycle-v1",
        )

        # Provider metadata remains coherent; the QUOTA axis moves.
        # #556 S1 §4.1 repointed `hero` to current-cycle accounting
        # resolvability, and this boundary is stale-but-still-FUTURE — the
        # spend it bounds is correct, so the accounting axis stays fresh. The
        # observation age it used to report is carried by `quota` and by the
        # additive hero-local `cycle_freshness` asserted below.
        assert state.availability == "ok"
        assert state.freshness == "fresh"
        assert dict(state.domain_freshness) == {
            "hero": "fresh",
            "quota": "stale",
            "sessions": "fresh",
        }
        assert state.warnings == ()
        assert state.capabilities["hero"].status == "supported"
        assert state.capabilities["hero"].semantics == "native-reset-cycle"

        hero = state.data["hero"]
        assert hero["cycle_freshness"] == "stale"
        assert hero["cost_usd"] > 0
        assert hero["cycle"] == {
            "window_minutes": 10_080,
            "start_at": (reset - dt.timedelta(days=7)).isoformat(),
            "resets_at": reset.isoformat(),
        }
        for field in (
            "input_tokens", "cached_input_tokens", "output_tokens",
            "reasoning_output_tokens", "total_tokens",
        ):
            assert hero[field], field
        # The quota domain keeps reporting the real (stale) evidence age; the
        # client's Snapshot chip derives its marker from that, not the envelope.
        assert state.data["quota"]["summary"]["freshness"] == "stale"
        # Undecorated (<=1 real account) stays byte-stable: no per-account wire.
        assert "cycles" not in hero
        assert "accounts" not in state.data
        assert state.data["periods"]["daily"]["rows"]

        # §5.5 non-hero pins. The selected cycle also feeds native weekly
        # periods, the 5h quota-block wire, the cycle index and the per-account
        # wires, so pin the stale build against a FRESH build at the same reset:
        # evidence age must change nothing but the hero's disclosure field.
        _install_weekly_only_cycle(
            monkeypatch, source_module, reset=reset, root=root_key,
            captured_at=NOW - dt.timedelta(minutes=10),
        )
        fresh = source_module.build_codex_source_state(
            context, data_version="stale-cycle-v1",
        )
        assert state.data["periods"]["weekly"] == fresh.data["periods"]["weekly"]
        assert state.data["quota"]["blocks"] == fresh.data["quota"]["blocks"]
        assert state.data["quota"]["cycle_index"] == fresh.data["quota"]["cycle_index"]
        assert state.data["hero"]["cycle"] == fresh.data["hero"]["cycle"]
        assert state.data["hero"]["cost_usd"] == fresh.data["hero"]["cost_usd"]
        assert "cycle_freshness" not in fresh.data["hero"]
        # This fixture has no durable 300-minute projection, so both wires are
        # empty; pin the exact value so a future emission trips this test.
        assert state.data["quota"]["blocks"] == ()
        assert state.data["quota"]["cycle_index"] == ()

        # Quota histories / milestones / alerts are untouched by this change:
        # compare against the pre-#350 behavior (resolver refuses the boundary).
        _install_weekly_only_cycle(
            monkeypatch, source_module, reset=reset, root=root_key,
            captured_at=NOW - dt.timedelta(hours=2),
        )
        monkeypatch.setattr(
            source_module,
            "_resolve_codex_weekly_cycle",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                source_module.CodexCycleUnavailable("stale")
            ),
        )
        blanked = source_module.build_codex_source_state(
            context, data_version="stale-cycle-v1",
        )
        assert state.data["quota"]["histories"] == blanked.data["quota"]["histories"]
        assert state.data["quota"]["milestones"] == blanked.data["quota"]["milestones"]
        assert state.data["alerts"] == blanked.data["alerts"]
        # Non-vacuity: the reference build IS the old full-blank behavior, and
        # the cycle-driven weekly periods genuinely differ without a live cycle.
        assert blanked.data["hero"]["cost_usd"] is None
        assert blanked.availability == "partial"
        assert blanked.freshness == "fresh"
        assert dict(blanked.domain_freshness) == {
            "hero": "stale",
            "quota": "stale",
            "sessions": "fresh",
        }
        assert state.data["periods"]["weekly"] != blanked.data["periods"]["weekly"]
    finally:
        cache.close()
        stats.close()


def test_fresh_live_cycle_omits_cycle_freshness_and_keeps_the_old_hero_wire(
    tmp_path, monkeypatch,
):
    """No golden exercises a live Codex cycle (all nine publish `empty`), so the
    fresh hero-local shape and additive map are asserted directly."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        _install_active_native_cycle(
            monkeypatch, source_module, reset=NOW + dt.timedelta(days=2),
            root=_cache_root_key(cache),
        )
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="fresh-cycle-v1",
        )

        hero = state.data["hero"]
        assert "cycle_freshness" not in hero
        assert tuple(hero) == _HERO_WIRE_KEYS
        assert state.availability == "ok"
        assert state.freshness == "fresh"
        assert state.warnings == ()
        assert state.capabilities["hero"].status == "supported"
        wire = importlib.import_module("_cctally_dashboard_envelope")._source_state_to_wire(state)
        assert "cycle_freshness" not in wire["data"]["hero"]
        assert wire["domain_freshness"] == {
            "hero": "fresh",
            "quota": "fresh",
            "sessions": "fresh",
        }
    finally:
        cache.close()
        stats.close()


def test_build_records_the_cycle_decision_deadline_in_private_clock_data(
    tmp_path, monkeypatch,
):
    """The deadline is server-only: it drives the tick, never the public wire."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)
    captured_at = NOW - dt.timedelta(minutes=10)
    try:
        _install_weekly_only_cycle(
            monkeypatch, source_module, reset=reset, root=_cache_root_key(cache),
            captured_at=captured_at,
        )
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="deadline-v1",
        )

        # A fresh boundary goes stale before it resets, so that is the deadline.
        assert state.clock_data["codex_next_decision_at"] == (
            captured_at + dt.timedelta(seconds=3601)
        )
        assert "codex_budget_cost_events" in state.clock_data
        wire = importlib.import_module("_cctally_dashboard_envelope")._source_state_to_wire(state)
        assert "clock_data" not in wire
        assert "codex_next_decision_at" not in repr(wire)
    finally:
        cache.close()
        stats.close()


def test_source_wire_legacy_state_falls_back_to_provider_freshness():
    legacy = SimpleNamespace(
        availability="partial",
        freshness="stale",
        warnings=(),
        data_version="legacy-v1",
        last_success_at=None,
        capabilities={},
        data={"sessions": {"rows": ()}},
    )

    wire = importlib.import_module("_cctally_dashboard_envelope")._source_state_to_wire(legacy)

    assert wire["domain_freshness"] == {
        "hero": "stale",
        "quota": "stale",
        "sessions": "stale",
    }


def _codex_state_with_in_cycle_spend(
    cache, stats, source_module, monkeypatch, *, reset: dt.datetime,
    captured_at: dt.datetime, data_version: str,
):
    """Build a Codex source state that has real in-cycle spend to retain."""
    _copy_accounting_row_at(
        cache, timestamp=NOW - dt.timedelta(days=1),
        source_path=f"/private/350-{data_version}.jsonl",
    )
    _install_weekly_only_cycle(
        monkeypatch, source_module, reset=reset, root=_cache_root_key(cache),
        captured_at=captured_at,
    )
    return source_module.build_codex_source_state(
        DashboardReadContext(
            cache_conn=cache, stats_conn=stats, range_start=START,
            now_utc=NOW, display_tz_name="UTC",
        ),
        data_version=data_version,
    )


def test_idle_clock_retains_actuals_for_a_stale_but_future_cycle(
    tmp_path, monkeypatch,
):
    """#350 (spec §3.1, §3.3, §5.5). The idle clock no longer re-derives cycle
    validity — its public-history view is lossy, so it CANNOT resolve correctly
    (§2.3). It keeps only a cheap expiry guard, so a stale-but-future cycle
    retains every backward-looking hero field and touches no provider metadata."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)
    try:
        state = _codex_state_with_in_cycle_spend(
            cache, stats, source_module, monkeypatch, reset=reset,
            captured_at=NOW - dt.timedelta(hours=2), data_version="clock-stale-v1",
        )
        assert state.capabilities["hero"].status == "supported"
        assert state.data["hero"]["cycle_freshness"] == "stale"
        expected_cost = state.data["hero"]["cost_usd"]
        assert expected_cost > 0
        before_rows = cache.execute("SELECT COUNT(*) FROM codex_session_entries").fetchone()[0]

        monkeypatch.setattr(
            source_module,
            "load_codex_quota_observations",
            lambda **_kwargs: (_ for _ in ()).throw(AssertionError("idle clock must not read cache")),
        )
        refreshed = source_module.refresh_codex_source_clock(
            state, now_utc=NOW + dt.timedelta(hours=4),
        )

        assert cache.execute("SELECT COUNT(*) FROM codex_session_entries").fetchone()[0] == before_rows
        hero = refreshed.data["hero"]
        assert hero["cost_usd"] == pytest.approx(expected_cost)
        assert hero["cycle"] == state.data["hero"]["cycle"]
        assert hero["cycle_freshness"] == "stale"
        for field in (
            "input_tokens", "cached_input_tokens", "output_tokens",
            "reasoning_output_tokens", "total_tokens",
        ):
            assert hero[field] == state.data["hero"][field], field
        assert refreshed.capabilities["hero"].status == "supported"
        # Envelope metadata untouched on the retain path (§3.4, §5.5).
        assert refreshed.availability == state.availability
        assert refreshed.freshness == state.freshness
        assert refreshed.warnings == state.warnings
        assert not any(
            warning.code == "codex_cycle_unavailable" for warning in refreshed.warnings
        )
        # Forward-looking projections still pause: the forecast stamps its OWN
        # status, which is what blanks `Forecast @ reset` on the client.
        weekly_row = next(
            row for row in refreshed.data["quota"]["histories"]
            if row["window_minutes"] == 10_080
        )
        assert weekly_row["freshness"] == "stale"
        assert weekly_row["forecast"]["status"] == "stale"
        # #1179: the clock republishes the rows, so also their failed reads.
        failures = (("weekly",), (("a" * 32, ("blocks",)),))
        clocked = source_module.refresh_codex_source_clock(
            dataclasses.replace(state, panel_read_failures=failures),
            now_utc=NOW + dt.timedelta(hours=4),
        )
        assert clocked.data != state.data
        assert clocked.panel_read_failures == failures
    finally:
        cache.close()
        stats.close()


def test_idle_clock_retains_a_cycle_that_was_fresh_at_build(tmp_path, monkeypatch):
    """A cycle built FRESH that goes stale while idle keeps its actuals. The
    clock deliberately does NOT stamp `cycle_freshness` — only the build-time
    resolver does, which is exactly why the §3.3 decision deadline exists."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)
    try:
        state = _codex_state_with_in_cycle_spend(
            cache, stats, source_module, monkeypatch, reset=reset,
            captured_at=NOW - dt.timedelta(minutes=10), data_version="clock-fresh-v1",
        )
        assert "cycle_freshness" not in state.data["hero"]

        refreshed = source_module.refresh_codex_source_clock(
            state, now_utc=NOW + dt.timedelta(hours=2),
        )

        hero = refreshed.data["hero"]
        assert hero["cost_usd"] == pytest.approx(state.data["hero"]["cost_usd"])
        assert hero["cycle"] == state.data["hero"]["cycle"]
        assert refreshed.capabilities["hero"].status == "supported"
        assert "cycle_freshness" not in hero
        assert refreshed.availability == state.availability
        assert refreshed.warnings == state.warnings
    finally:
        cache.close()
        stats.close()


def test_envelope_freshness_is_not_taken_from_the_last_retained_history_row(
    tmp_path, monkeypatch,
):
    """Spec §3.9. The envelope-level `freshness` was assigned `state.freshness`
    and then SHADOWED by the per-row loop variable, so after the loop it held
    the LAST retained history row's freshness. With a single weekly history that
    row is the active weekly one, so an idle stale crossing silently marked the
    whole provider stale and tripped idle eligibility on its own."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        state = _codex_state_with_in_cycle_spend(
            cache, stats, source_module, monkeypatch,
            reset=NOW + dt.timedelta(days=2),
            captured_at=NOW - dt.timedelta(minutes=10), data_version="shadow-v1",
        )
        assert state.freshness == "fresh"
        assert len(state.data["quota"]["histories"]) == 1

        refreshed = source_module.refresh_codex_source_clock(
            state, now_utc=NOW + dt.timedelta(hours=2),
        )

        # Non-vacuity: the trailing (only) retained row really did go stale.
        assert refreshed.data["quota"]["histories"][-1]["freshness"] == "stale"
        assert refreshed.freshness == "fresh"
        assert dict(refreshed.domain_freshness) == {
            "hero": "fresh",
            "quota": "stale",
            "sessions": "fresh",
        }
    finally:
        cache.close()
        stats.close()


def test_claude_idle_clock_advances_only_weekly_domain_freshness(monkeypatch):
    ns = load_script()
    tui = ns["_cctally_tui"]
    state = tui.SourceDashboardState(
        source="claude",
        availability="ok",
        freshness="fresh",
        warnings=(),
        data_version="claude-clock-v1",
        last_success_at=NOW,
        capabilities={
            "hero": tui.CapabilityRecord("supported", "subscription-week"),
            "quota": tui.CapabilityRecord("supported", "subscription-week"),
            "sessions": tui.CapabilityRecord("supported", "legacy-session-rollup"),
        },
        data={"hero": {}, "quota": {}, "sessions": {"rows": ()}},
        domain_freshness={"hero": "fresh", "quota": "fresh", "sessions": "fresh"},
    )
    # #556 S1 §4.1: the clock now advances two axes from different evidence,
    # so the fixture has to carry the boundary as well as the capture. #1018
    # twin: the quota axis ages from the confirming weekly reading, and its
    # label comes from the one derivation the envelope shares.
    current_week = SimpleNamespace(
        latest_snapshot_at=NOW, latest_weekly_reading_at=NOW,
        week_end_at=NOW + dt.timedelta(days=3),
    )
    monkeypatch.setattr(tui, "_get_oauth_usage_config", lambda _config: {})
    monkeypatch.setattr(
        sys.modules["cctally"],
        "_freshness_label",
        lambda age, _config: "stale" if age > 3600 else "fresh",
    )

    same = tui._refresh_claude_source_clock(
        state, current_week=current_week, now_utc=NOW, raw_config={},
    )
    stale = tui._refresh_claude_source_clock(
        state,
        current_week=current_week,
        now_utc=NOW + dt.timedelta(hours=2),
        raw_config={},
    )

    assert same is state
    assert stale.freshness == "fresh"
    assert dict(stale.domain_freshness) == {
        "hero": "fresh",
        "quota": "stale",
        "sessions": "fresh",
    }


def test_idle_clock_expiry_degrade_is_byte_identical_to_the_build_degrade(
    tmp_path, monkeypatch,
):
    """The retained expiry guard must reproduce today's degrade exactly (§3.3)."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        state = _codex_state_with_in_cycle_spend(
            cache, stats, source_module, monkeypatch,
            reset=NOW + dt.timedelta(minutes=10),
            captured_at=NOW - dt.timedelta(minutes=10), data_version="expiry-v1",
        )
        assert state.capabilities["hero"].status == "supported"

        refreshed = source_module.refresh_codex_source_clock(
            state, now_utc=NOW + dt.timedelta(minutes=20),
        )

        hero = refreshed.data["hero"]
        for field in (
            "cost_usd", "input_tokens", "cached_input_tokens", "output_tokens",
            "reasoning_output_tokens", "total_tokens", "cycle",
        ):
            assert hero[field] is None, field
        assert refreshed.capabilities["hero"].status == "unavailable"
        assert refreshed.capabilities["hero"].semantics == "missing-or-conflicting-native-cycle"
        assert refreshed.availability == "partial"
        assert [warning.code for warning in refreshed.warnings].count(
            "codex_cycle_unavailable"
        ) == 1
        expiry_warning = next(
            warning for warning in refreshed.warnings
            if warning.code == "codex_cycle_unavailable"
        )
        assert expiry_warning.domain == "hero"
        assert expiry_warning.message == "Codex native reset cycle is unavailable."
        # Clocking again must not duplicate the warning.
        twice = source_module.refresh_codex_source_clock(
            refreshed, now_utc=NOW + dt.timedelta(minutes=25),
        )
        assert [warning.code for warning in twice.warnings].count(
            "codex_cycle_unavailable"
        ) == 1
    finally:
        cache.close()
        stats.close()


def test_same_instant_codex_clocking_is_idempotent(tmp_path, monkeypatch):
    """No 'does not republish' assertion: `remaining_seconds` advances `data`
    every tick, so a NEW object is expected whenever time moves (spec §2.5).
    What must hold is that clocking twice at an IDENTICAL instant agrees."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    idle_now = NOW + dt.timedelta(hours=4)
    try:
        state = _codex_state_with_in_cycle_spend(
            cache, stats, source_module, monkeypatch,
            reset=NOW + dt.timedelta(days=2),
            captured_at=NOW - dt.timedelta(hours=2), data_version="idempotent-v1",
        )

        once = source_module.refresh_codex_source_clock(state, now_utc=idle_now)
        twice = source_module.refresh_codex_source_clock(once, now_utc=idle_now)

        assert twice.data == once.data
        assert twice.availability == once.availability
        assert twice.freshness == once.freshness
        assert twice.warnings == once.warnings
    finally:
        cache.close()
        stats.close()


def test_idle_clock_crossing_a_native_reset_withdraws_the_hero_without_a_cache_read(
    tmp_path, monkeypatch,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(minutes=10)
    try:
        root_key = str(cache.execute(
            "SELECT source_root_key FROM codex_session_entries ORDER BY id LIMIT 1"
        ).fetchone()[0])
        _install_active_native_cycle(monkeypatch, source_module, reset=reset, root=root_key)
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="clock-reset-v1",
        )
        assert state.capabilities["hero"].status == "supported"

        refreshed = source_module.refresh_codex_source_clock(
            state, now_utc=NOW + dt.timedelta(minutes=20),
        )

        assert refreshed.availability == "partial"
        assert refreshed.freshness == "fresh"
        assert refreshed.data["quota"]["summary"]["active_window_count"] == 1
        assert refreshed.data["quota"]["summary"]["freshness"] == "fresh"
        assert refreshed.capabilities["hero"].status == "unavailable"
        assert refreshed.data["hero"]["cycle"] is None
        assert refreshed.data["hero"]["total_tokens"] is None
    finally:
        cache.close()
        stats.close()


def test_cycle_accounting_excludes_a_non_supporting_root(tmp_path, monkeypatch):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)
    cycle_start = reset - dt.timedelta(days=7)
    try:
        root_a = str(cache.execute(
            "SELECT source_root_key FROM codex_session_entries ORDER BY id LIMIT 1"
        ).fetchone()[0])
        cache.execute(
            "UPDATE codex_session_entries SET timestamp_utc=?",
            ((cycle_start + dt.timedelta(hours=1)).isoformat(),),
        )
        _insert_incomplete_accounting_row(
            cache,
            source_path="/cached/root-b/outside-cycle-proof.jsonl",
            line_offset=31_001,
            session_id="root-b-outside-cycle-proof",
            source_root_key="root-b-without-boundary",
            timestamp=cycle_start + dt.timedelta(hours=2),
        )
        cache.commit()
        expected = cache.execute(
            "SELECT SUM(total_tokens) FROM codex_session_entries WHERE source_root_key=?",
            (root_a,),
        ).fetchone()[0]
        _install_active_native_cycle(monkeypatch, source_module, reset=reset, root=root_a)

        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="root-qualified-v1",
        )

        assert state.data["hero"]["total_tokens"] == expected
        assert "root-b-without-boundary" not in repr(state.data)
    finally:
        cache.close()
        stats.close()


def test_cycle_accounting_uses_only_the_selected_full_identity_root(tmp_path, monkeypatch):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)
    cycle_start = reset - dt.timedelta(days=7)
    try:
        root_a = str(cache.execute(
            "SELECT source_root_key FROM codex_session_entries ORDER BY id LIMIT 1"
        ).fetchone()[0])
        root_b = "root-b-supporting-boundary"
        root_c = "root-c-without-boundary"
        cache.execute(
            "UPDATE codex_session_entries SET timestamp_utc=?",
            ((cycle_start + dt.timedelta(hours=1)).isoformat(),),
        )
        for root_key, line_offset in ((root_b, 31_002), (root_c, 31_003)):
            _insert_incomplete_accounting_row(
                cache,
                source_path=f"/cached/{root_key}.jsonl",
                line_offset=line_offset,
                session_id=root_key,
                source_root_key=root_key,
                timestamp=cycle_start + dt.timedelta(hours=2),
            )
        cache.commit()
        expected = cache.execute(
            "SELECT SUM(total_tokens) FROM codex_session_entries WHERE source_root_key=?",
            (root_b,),
        ).fetchone()[0]
        monkeypatch.setattr(
            source_module,
            "load_codex_quota_observations",
            lambda **_kwargs: (
                _quota_observation(
                    root=root_a, window_minutes=10_080, resets_at=reset,
                    used_percent=25.0,
                ),
                _quota_observation(
                    root=root_b, window_minutes=10_080, resets_at=reset,
                    used_percent=61.0,
                ),
            ),
        )

        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="duplicate-root-cycle-v1",
        )

        assert state.data["hero"]["total_tokens"] == expected
        assert root_a not in repr(state.data)
        assert root_b not in repr(state.data)
        assert root_c not in repr(state.data)
    finally:
        cache.close()
        stats.close()


def test_missing_cycle_fails_closed_for_accounting_outside_the_visible_range(
    tmp_path, monkeypatch,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        cache.execute(
            "UPDATE codex_session_entries SET timestamp_utc=?",
            ((NOW - dt.timedelta(days=60)).isoformat(),),
        )
        cache.commit()

        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats,
                range_start=NOW - dt.timedelta(days=1), now_utc=NOW,
                display_tz_name="UTC",
            ),
            data_version="outside-range-cycle-v1",
        )

        assert state.availability == "partial"
        assert state.capabilities["hero"].status == "unavailable"
        assert state.data["hero"]["cycle"] is None
        assert state.data["hero"]["total_tokens"] is None
    finally:
        cache.close()
        stats.close()


def test_codex_cycle_only_metadata_is_excluded_from_project_health_but_not_hero(
    tmp_path, monkeypatch,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    reset = NOW + dt.timedelta(days=2)
    cycle_start = reset - dt.timedelta(days=7)
    try:
        _insert_incomplete_accounting_row(
            cache,
            source_path="/cached/cycle-only-missing-project.jsonl",
            line_offset=20_006,
            session_id="cycle-only-missing-project",
            timestamp=cycle_start,
        )
        cache.commit()
        _install_active_native_cycle(
            monkeypatch, source_module, reset=reset, root=_cache_root_key(cache),
        )

        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache,
                stats_conn=stats,
                range_start=NOW - dt.timedelta(days=1),
                now_utc=NOW,
                display_tz_name="UTC",
            ),
            data_version="cycle-only-metadata-v1",
        )

        assert state.capabilities["projects"].status == "supported"
        assert state.data["hero"]["total_tokens"] == 1_600
    finally:
        cache.close()
        stats.close()


def _seeded_context(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    root = tmp_path / "provider"
    rollout = root / "sessions" / "2026" / "07" / "16" / "rollout.jsonl"
    rollout.parent.mkdir(parents=True)
    shutil.copyfile(CORPUS / "modern-full.jsonl", rollout)
    monkeypatch.setenv("CODEX_HOME", str(root))
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    ns["sync_codex_cache"](cache)
    conversations = ns["open_conversations_db"]()
    try:
        ns["sync_codex_conversations"](conversations)
    finally:
        conversations.close()
    return ns, cache, stats


def test_future_start_boundary_does_not_break_repeated_source_builds(
    tmp_path, monkeypatch,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    root_key = _cache_root_key(cache)
    viable_reset = NOW + dt.timedelta(days=1)
    monkeypatch.setattr(
        source_module,
        "load_codex_quota_observations",
        lambda **_kwargs: (
            _quota_observation(
                root=root_key, window_minutes=10_080,
                resets_at=NOW + dt.timedelta(days=8),
                logical_limit_key="limit-anomalous",
            ),
            _stale_weekly_observation(
                root=root_key, resets_at=viable_reset,
                logical_limit_key="limit-viable",
            ),
        ),
    )
    context = DashboardReadContext(
        cache_conn=cache, stats_conn=stats, range_start=START,
        now_utc=NOW, display_tz_name="UTC",
    )
    try:
        states = tuple(
            source_module.build_codex_source_state(
                context, data_version=f"future-start-{generation}",
            )
            for generation in range(2)
        )

        assert [state.data["hero"]["cycle"]["resets_at"] for state in states] == [
            viable_reset.isoformat(), viable_reset.isoformat(),
        ]
        assert all(state.data["hero"]["total_tokens"] > 0 for state in states)
    finally:
        cache.close()
        stats.close()


def test_codex_session_name_stays_private_normalized_and_out_of_source_rows(
    tmp_path, monkeypatch,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    provider_root = tmp_path / "provider"
    raw_title = "\x1b[31m  Fix   dashboard " + ("x" * 130) + "\x1b[0m"
    expected_title = "Fix dashboard " + ("x" * 106) + "…"
    native_thread_id = cache.execute(
        "SELECT native_thread_id FROM codex_conversation_threads LIMIT 1"
    ).fetchone()[0]
    cache.execute(
        "UPDATE codex_conversation_rollups SET title=?",
        ("This is the beginning of the user's prompt, not the task name",),
    )
    cache.commit()
    state_db = sqlite3.connect(provider_root / "state_5.sqlite")
    try:
        state_db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT NOT NULL)")
        state_db.execute(
            "INSERT INTO threads(id, title) VALUES (?, ?)",
            (native_thread_id, raw_title),
        )
        state_db.commit()
    finally:
        state_db.close()

    try:
        metadata = source_module._codex_conversation_metadata(cache).metadata
        assert expected_title in {
            row["title"] for row in metadata.values()
        }, metadata
        _install_active_native_cycle(
            monkeypatch, source_module,
            reset=NOW + dt.timedelta(days=2),
            root=_cache_root_key(cache),
        )
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="short-name-v1",
        )

        rows = state.data["sessions"]["rows"]
        assert rows
        assert all("label" not in row for row in rows)
        assert expected_title in set(
            getattr(state, "private_session_labels", {}).values()
        )
        assert "beginning of the user's prompt" not in repr(state.data["sessions"])
    finally:
        cache.close()
        stats.close()



def _state_titles(root, titles: dict) -> None:
    root.mkdir(parents=True, exist_ok=True)
    state_db = sqlite3.connect(root / "state_5.sqlite")
    try:
        state_db.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT NOT NULL)")
        state_db.executemany("INSERT INTO threads(id, title) VALUES (?, ?)",
                             titles.items())
        state_db.commit()
    finally:
        state_db.close()


def _linear_session_row_metadata(row, metadata):
    """The session-row path-map rule as one linear search (the oracle): the
    row's own ``(root, path)``, else the FIRST entry in the map's order
    naming its session as a native id or an accounting session, or its
    path, under its root (by key or by root path) when the row has one."""
    found = metadata.get((str(row.codex_root or ""), str(row.session_id_path)))
    if found is not None:
        return found
    session = str(row.session_id or "")
    for (root_key, source_path), value in metadata.items():
        if not (str(value.get("native_thread_id") or "") == session
                or str(value.get("accounting_session_id") or "") == session
                or source_path == str(row.session_id_path)):
            continue
        if (not row.codex_root or str(row.codex_root) in (
                root_key, str(value.get("root_path") or ""))):
            return value
    return None


class _CountingMetadata(Mapping):
    """A path map that counts every whole-map iteration."""

    def __init__(self, data):
        self._data = data
        self.scans = 0

    def __getitem__(self, key):
        return self._data[key]

    def __iter__(self):
        self.scans += 1
        return iter(self._data)

    def __len__(self):
        return len(self._data)


def test_codex_session_metadata_lookup_keeps_the_scan_rule_without_scanning():
    """#862 §1 F3.3 (D-TC3 Q3/Q6): a session row whose own ``(root, path)``
    misses the path map was resolved by a linear search of the whole map,
    twice per row (title prefetch and wire assembly), on every changed Codex
    version: the fold cost 9.5 s at current size. The capture-scoped lookup
    must answer exactly what that search answered (the root and path
    preference, the first eligible fallback in the map's order, two roots
    with one native id, a rootless row, an empty session id) while
    iterating the map at most once for the whole capture. Detects: a lookup
    that changes which entry a row falls back to, or a per-row search of the
    map."""
    import random
    module = sys.modules["_cctally_dashboard_sources"]
    entries = {
        ("root-a", "/a/one.jsonl"): {"native_thread_id": "shared",
                                     "root_path": "/home-a",
                                     "accounting_session_id": "acct-1"},
        ("root-b", "/b/one.jsonl"): {"native_thread_id": "shared",
                                     "root_path": "/home-b",
                                     "accounting_session_id": "acct-2"},
        ("root-b", "/b/two.jsonl"): {"native_thread_id": None,
                                     "root_path": "/home-b",
                                     "accounting_session_id": "acct-1"},
        ("root-a", "/a/three.jsonl"): {"native_thread_id": "",
                                       "root_path": "/home-a",
                                       "accounting_session_id": None},
    }
    rng = random.Random(862)
    roots = ["root-a", "root-b", "root-c"]
    homes = {"root-a": "/home-a", "root-b": "/home-b", "root-c": "/home-c"}
    sessions = ["shared", "acct-1", "acct-2", "s-3", "s-4", "", None]
    paths = [f"/p/{n}.jsonl" for n in range(6)] + [
        "/a/one.jsonl", "/b/one.jsonl", "/b/two.jsonl"]
    for _ in range(40):
        root = rng.choice(roots)
        key = (root, rng.choice(paths))
        entries.setdefault(key, {
            "native_thread_id": rng.choice(sessions),
            "accounting_session_id": rng.choice(sessions),
            "root_path": homes[root]})
    rows = [SimpleNamespace(codex_root=root, session_id_path=path,
                            session_id=session)
            for root in (None, "", "root-a", "root-b", "/home-b", "root-z")
            for path in paths + ["/missing.jsonl"]
            for session in sessions]
    expected = [_linear_session_row_metadata(row, entries) for row in rows]
    assert any(value is None for value in expected) and any(
        value is not None and (str(row.codex_root or ""),
                               row.session_id_path) not in entries
        for row, value in zip(rows, expected)), (
            "non-vacuity: some rows miss and some fall back")
    # Two roots, one native id: each root's row keeps its own entry.
    shared = [_linear_session_row_metadata(SimpleNamespace(
        codex_root=root, session_id_path="/x.jsonl", session_id="shared"),
        entries) for root in ("root-b", "/home-a", None)]
    assert shared == [entries[("root-b", "/b/one.jsonl")],
                      entries[("root-a", "/a/one.jsonl")],
                      entries[("root-a", "/a/one.jsonl")]]

    counting = _CountingMetadata(entries)
    metadata = module._TitledCodexMetadata(counting, module._CodexTaskTitles())
    got = [module._session_row_metadata(row, metadata) for row in rows]
    wrong = [(row, a, b) for row, a, b in zip(rows, got, expected)
             if a is not b]
    assert not wrong, wrong[:3]
    assert counting.scans <= 1, (
        f"{counting.scans} whole-map scans resolved {len(rows)} rows")


def test_codex_titles_are_keyed_by_root_and_native_id(tmp_path, monkeypatch):
    """#862 §7.3 / §5.10: Codex task names come from each root's own
    ``state_5.sqlite`` and are keyed ``(root_key, native_id)``. Two roots
    whose threads share one native id each keep their own title, directly
    and for a child rollout that inherits through its file alias. Detects
    the unqualified ``short_names`` map, under which both roots showed the
    last root's title."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        for key, title in (("root-one", "Task in one"),
                           ("root-two", "Task in two")):
            root = tmp_path / key
            _state_titles(root, {"shared-native": title})
            cache.execute(
                "INSERT INTO codex_source_roots (source_root_key,"
                " canonical_root_path, first_seen_utc, last_seen_utc)"
                " VALUES (?, ?, ?, ?)",
                (key, str(root), NOW.isoformat(), NOW.isoformat()))
            cache.execute(
                "INSERT INTO codex_conversation_threads (conversation_key,"
                " source_root_key, native_thread_id, root_thread_id,"
                " source_path, cwd, last_seen_utc)"
                " VALUES (?, ?, 'shared-native', 'shared-native', ?, ?, ?)",
                (f"conv-{key}", key, f"/{key}/rollout.jsonl",
                 f"/work/{key}", NOW.isoformat()))
            cache.execute(
                "INSERT INTO codex_session_files (path, size_bytes, mtime_ns,"
                " last_byte_offset, last_ingested_at, source_root_key,"
                " last_native_thread_id) VALUES (?, 0, 0, 0, ?, ?,"
                " 'shared-native')",
                (f"/{key}/child.jsonl", NOW.isoformat(), key))
        cache.commit()
        metadata = source_module._codex_conversation_metadata(cache).metadata
    finally:
        cache.close()
        stats.close()
    assert [metadata[(key, f"/{key}/{name}.jsonl")]["title"]
            for key in ("root-one", "root-two")
            for name in ("rollout", "child")] == [
        "Task in one", "Task in one", "Task in two", "Task in two"]

def test_codex_session_start_comes_from_accounting_not_rebuild_observation(
    tmp_path, monkeypatch,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    root_key = _cache_root_key(cache)
    try:
        source_path, expected_started_at = cache.execute(
            "SELECT source_path, MIN(timestamp_utc) "
            "FROM codex_session_entries WHERE source_root_key=?",
            (root_key,),
        ).fetchone()
        rebuild_at = NOW.isoformat()
        cache.execute(
            "UPDATE codex_conversation_threads "
            "SET first_seen_utc=?, last_seen_utc=? "
            "WHERE source_root_key=? AND source_path=?",
            (rebuild_at, rebuild_at, root_key, source_path),
        )

        mcp_path = "/cached/mcp-rollout.jsonl"
        mcp_started_at = (NOW - dt.timedelta(hours=2)).isoformat()
        cache.execute(
            "INSERT INTO codex_session_files "
            "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at, "
            "last_session_id, source_root_key, last_native_thread_id) "
            "VALUES (?, 1, 1, 1, ?, ?, ?, ?)",
            (
                mcp_path, rebuild_at, "mcp-accounting-session", root_key,
                "mcp-native-thread",
            ),
        )
        _insert_incomplete_accounting_row(
            cache,
            source_path=mcp_path,
            line_offset=11_000,
            session_id="mcp-accounting-session",
            conversation_key=None,
            source_root_key=root_key,
            timestamp=NOW - dt.timedelta(hours=2),
        )
        cache.commit()

        metadata = source_module._codex_conversation_metadata(cache).metadata

        assert metadata[(root_key, source_path)]["started_at"] == expected_started_at
        assert metadata[(root_key, mcp_path)]["started_at"] == mcp_started_at
    finally:
        cache.close()
        stats.close()


def test_codex_subagent_accounting_inherits_root_task_and_project_metadata(
    tmp_path, monkeypatch,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    provider_root = tmp_path / "provider"
    root_row = cache.execute(
        "SELECT source_root_key, native_thread_id, cwd, conversation_key "
        "FROM codex_conversation_threads LIMIT 1"
    ).fetchone()
    assert root_row is not None
    root_key, native_thread_id, _cwd, _conversation_key = root_row
    child_path = "/cached/subagent-rollout.jsonl"
    child_session_id = "native-subagent-session"
    child_conversation_key = "v1.child-without-own-thread-row"
    cache.execute(
        "INSERT INTO codex_session_files "
        "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at, "
        "last_session_id, source_root_key, last_native_thread_id, "
        "last_root_thread_id, last_conversation_key) "
        "VALUES (?, 1, 1, 1, ?, ?, ?, ?, ?, ?)",
        (
            child_path, NOW.isoformat(), child_session_id, root_key,
            native_thread_id, native_thread_id, child_conversation_key,
        ),
    )
    _insert_incomplete_accounting_row(
        cache,
        source_path=child_path,
        line_offset=11_001,
        session_id=child_session_id,
        conversation_key=child_conversation_key,
        source_root_key=str(root_key),
    )
    cache.commit()
    state_db = sqlite3.connect(provider_root / "state_5.sqlite")
    try:
        state_db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT NOT NULL)")
        state_db.execute(
            "INSERT INTO threads(id, title) VALUES (?, ?)",
            (native_thread_id, "Inherited root task name"),
        )
        state_db.commit()
    finally:
        state_db.close()

    try:
        health = sys.modules["_cctally_source_analytics"].load_codex_project_metadata_health(
            cache_conn=cache, start=START, end=NOW + dt.timedelta(microseconds=1),
        )
        assert health.incomplete_rows == 0
        metadata = source_module._codex_conversation_metadata(cache).metadata
        inherited = metadata[(str(root_key), child_path)]
        assert inherited["title"] == "Inherited root task name"
        assert inherited["project_label"] == "project-red"
    finally:
        cache.close()
        stats.close()


def _cache_root_key(cache: sqlite3.Connection) -> str:
    row = cache.execute(
        "SELECT source_root_key FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()
    assert row is not None
    return str(row[0])


def test_codex_nonconversation_panels_never_open_conversation_store(
    tmp_path, monkeypatch,
):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    _insert_incomplete_accounting_row(
        cache,
        source_path="/cached/active-cycle.jsonl",
        line_offset=12_001,
        session_id="active-cycle",
        timestamp=NOW - dt.timedelta(hours=1),
    )
    cache.commit()
    conversation_path = ns["_cctally_core"].CONVERSATIONS_DB_PATH
    for suffix in ("", "-wal", "-shm"):
        pathlib.Path(str(conversation_path) + suffix).unlink(missing_ok=True)
    store = sys.modules["_cctally_store"]
    real_connect = store.sqlite3.connect

    reached: list[str] = []

    def guarded_connect(database, *args, **kwargs):
        reached.append(str(database))
        if "conversations.db" in str(database):
            raise AssertionError("non-conversation source model opened transcript store")
        return real_connect(database, *args, **kwargs)

    # #630 S2: rebind the module name on the IMPORTING module. Every
    # store open — cache, conversations and stats alike — connects
    # through `_cctally_store`, so a rebind there is the whole
    # chokepoint, and `sqlite3.connect` itself is never mutated, so no
    # unrelated caller of the stdlib module sees this at all. The residual
    # is stated rather than implied: `_cctally_store.sqlite3` is shared by
    # every thread in this worker, so a concurrent STORE open inside the
    # window still reaches this trap. Narrower than patching
    # `sqlite3.connect`, not closure.
    _iso_sqlite3 = types.SimpleNamespace(**vars(store.sqlite3))
    _iso_sqlite3.connect = guarded_connect
    monkeypatch.setattr(store, "sqlite3", _iso_sqlite3)
    try:
        _install_active_native_cycle(
            monkeypatch,
            source_module,
            reset=NOW + dt.timedelta(days=2),
            root=_cache_root_key(cache),
        )
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache,
                stats_conn=stats,
                range_start=START,
                now_utc=NOW,
                display_tz_name="UTC",
            ),
            data_version="conversation-store-missing-v1",
        )
        assert state.data["hero"]["total_tokens"] > 0
        assert state.data["periods"]["weekly"]["rows"]
        assert state.data["projects"]["rows"]
        assert state.data["sessions"]["rows"]
    finally:
        cache.close()
        stats.close()
    # A positive control, because `reached` cannot supply one here.
    # `build_codex_source_state` reads the connections it was handed and opens
    # no store of its own, so `reached` stays empty on the healthy path and
    # cannot tell an armed trap from a rebind that reaches nothing. Driving the
    # production opener this test forbids proves the trap is installed where
    # that opener resolves `sqlite3`, which is what makes the assertions above
    # non-vacuous. It runs last because it leaves the trap tripped.
    with pytest.raises(AssertionError, match="opened transcript store"):
        ns["open_conversations_db"]()
    assert reached, (
        "the guarded connect never fired even for the control open; the "
        "rebind missed the opener")


def _insert_incomplete_accounting_row(
    cache: sqlite3.Connection,
    *,
    source_path: str,
    line_offset: int,
    session_id: str,
    conversation_key: str | None = None,
    source_root_key: str | None = None,
    timestamp: dt.datetime | None = None,
) -> tuple[str, str]:
    """Clone known-good accounting while withholding only project metadata."""
    row = cache.execute(
        "SELECT source_root_key, model, input_tokens, cached_input_tokens, "
        "output_tokens, reasoning_output_tokens, total_tokens "
        "FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()
    assert row is not None
    root_key = source_root_key or str(row[0])
    cache.execute(
        "INSERT INTO codex_session_entries "
        "(source_path, line_offset, timestamp_utc, session_id, model, "
        "input_tokens, cached_input_tokens, output_tokens, reasoning_output_tokens, "
        "total_tokens, source_root_key, conversation_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            source_path, line_offset,
            (timestamp or (NOW - dt.timedelta(hours=1))).isoformat(),
            session_id, row[1], row[2], row[3], row[4], row[5], row[6],
            root_key, conversation_key,
        ),
    )
    return root_key, str(row[1])


def _mixed_metadata_context(tmp_path, monkeypatch):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    _insert_incomplete_accounting_row(
        cache,
        source_path="/cached/root-a/missing-project-metadata.jsonl",
        line_offset=10_001,
        session_id="native-missing-project-metadata",
    )
    cache.commit()
    return ns, cache, stats, DashboardReadContext(
        cache_conn=cache,
        stats_conn=stats,
        range_start=START,
        now_utc=NOW,
        display_tz_name="UTC",
    )


def test_mixed_codex_metadata_preserves_accounting_and_keeps_qualified_projects(
    tmp_path, monkeypatch,
):
    ns, cache, stats, context = _mixed_metadata_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        _install_active_native_cycle(
            monkeypatch, source_module, reset=NOW + dt.timedelta(days=2), root=_cache_root_key(cache),
        )
        state = source_module.build_codex_source_state(context, data_version="mixed-v1")

        assert state.availability == "partial"
        assert state.freshness == "fresh"
        assert state.warnings[0].code == "codex_metadata_incomplete"
        assert state.warnings[0].domain == "projects"
        assert state.capabilities["projects"].status == "supported"
        assert state.capabilities["projects"].semantics == "conversation-metadata-partial"
        assert state.data["hero"]["total_tokens"] > 0
        assert state.data["sessions"]["total_sessions"] == 2
        assert [row["label"] for row in state.data["projects"]["rows"]] == ["project-red"]
        assert any(row["project"] == "project-red" for row in state.data["sessions"]["rows"])
        assert all("label" not in row for row in state.data["sessions"]["rows"])
        assert ns["iter_codex_entries"](cache, START, NOW)
    finally:
        cache.close()
        stats.close()


def test_partial_projects_disambiguate_duplicate_labels_without_identity_leaks():
    source_module = sys.modules["_cctally_dashboard_sources"]
    entries = (
        SimpleNamespace(
            timestamp=NOW - dt.timedelta(hours=2), source_root_key="root-secret-b",
            source_path="/Users/secret/work/repo/rollout-b.jsonl", session_id="native-b",
            model="gpt-5", cost_usd=2.0, input_tokens=20, cached_input_tokens=5,
            output_tokens=8, reasoning_output_tokens=2, total_tokens=28,
        ),
        SimpleNamespace(
            timestamp=NOW - dt.timedelta(hours=1), source_root_key="root-secret-a",
            source_path="/Users/secret/personal/repo/rollout-a.jsonl", session_id="native-a",
            model="gpt-5", cost_usd=3.0, input_tokens=30, cached_input_tokens=7,
            output_tokens=12, reasoning_output_tokens=3, total_tokens=42,
        ),
    )
    # #845 §4.4: the fold looks entries up by ACCOUNTING IDENTITY, the
    # `(source_root_key, conversation_key or "", source_path)` triple, because
    # one rollout path can host a healthy conversation and a malformed one.
    metadata = {
        ("root-secret-a", "", "/Users/secret/personal/repo/rollout-a.jsonl"): {
            "project_key": "project:" + "a" * 24, "project_label": "repo", "title": "A",
        },
        ("root-secret-b", "", "/Users/secret/work/repo/rollout-b.jsonl"): {
            "project_key": "project:" + "b" * 24, "project_label": "repo", "title": "B",
        },
    }

    first = source_module._partial_projects_wire(entries, metadata)
    second = source_module._partial_projects_wire(reversed(entries), metadata)

    assert {row["label"] for row in first["rows"]} == {"repo (1)", "repo (2)"}
    assert [(row["key"], row["label"]) for row in first["rows"]] == [
        (row["key"], row["label"]) for row in second["rows"]
    ]
    assert len({row["key"] for row in first["rows"]}) == 2
    public = repr(first)
    assert {
        session["label"]
        for row in first["rows"]
        for session in row["sessions"]
    } == {"Session"}
    assert "'A'" not in public and "'B'" not in public
    for secret in (
        "root-secret-a", "root-secret-b", "/Users/secret", "rollout-a.jsonl",
        "rollout-b.jsonl", "project:" + "a" * 24, "project:" + "b" * 24,
    ):
        assert secret not in public


@pytest.mark.parametrize("metadata_kind", ("all-unqualified", "missing-join", "wrong-root-join"))
def test_incomplete_codex_metadata_keeps_nonproject_dashboard_data(
    tmp_path, monkeypatch, metadata_kind,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        if metadata_kind == "all-unqualified":
            cache.execute("UPDATE codex_session_entries SET conversation_key=NULL")
        else:
            key = f"{metadata_kind}-key"
            root_key, _model = _insert_incomplete_accounting_row(
                cache,
                source_path=f"/cached/{metadata_kind}.jsonl",
                line_offset=10_002,
                session_id=f"native-{metadata_kind}",
                conversation_key=key,
            )
            if metadata_kind == "wrong-root-join":
                other_root = root_key + "-other"
                cache.execute(
                    "INSERT INTO codex_conversation_threads "
                    "(conversation_key, source_root_key, native_thread_id, root_thread_id, source_path) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (key, other_root, "native", "root", "/cached/other.jsonl"),
                )
        cache.commit()
        _install_active_native_cycle(
            monkeypatch, source_module, reset=NOW + dt.timedelta(days=2), root=_cache_root_key(cache),
        )
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version=f"{metadata_kind}-v1",
        )

        assert state.availability == "partial"
        assert state.freshness == "fresh"
        assert state.data["hero"]["cycle"]["window_minutes"] == 10_080
        assert state.data["hero"]["total_tokens"] >= 0
        # #845 §4.4. An entry with an empty conversation key is REFUSED by the
        # accounting-identity map, exactly as `_require_joined_metadata`
        # refuses it and exactly as the health aggregate counts it under
        # `missing_conversation_key_rows`. Attributing it through its path's
        # alias winner would publish a project for a row the reader refuses.
        # The `all-unqualified` case strips every key, so no entry survives to
        # carry a project; the other two strip one row beside healthy ones.
        assert [row["label"] for row in state.data["projects"]["rows"]] == (
            [] if metadata_kind == "all-unqualified" else ["project-red"]
        )

        # A deterministically unqualifiable row inside the accounting window is
        # the ONE state whose remedy IS the cache rebuild, so this message must
        # keep naming it — and must NOT promise a retry, which would be false:
        # rebuilding is the only thing that clears a malformed row. The count
        # is not pinned here because `metadata_kind` varies how many rows are
        # unqualified; the count itself is covered by the probe's own tests.
        metadata_warnings = [
            warning for warning in state.warnings
            if warning.code == "codex_metadata_incomplete"
        ]
        assert len(metadata_warnings) == 1
        assert "lack project metadata" in metadata_warnings[0].message
        assert "cache-sync --source codex --rebuild" in (
            metadata_warnings[0].message)
        assert "retry" not in metadata_warnings[0].message
    finally:
        cache.close()
        stats.close()


def test_budget_only_incomplete_metadata_makes_the_visible_source_partial(
    tmp_path, monkeypatch,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    now = dt.datetime(2026, 7, 31, 12, tzinfo=UTC)
    visible_start = now - dt.timedelta(days=2)
    try:
        _insert_incomplete_accounting_row(
            cache,
            source_path="/cached/budget-only-incomplete.jsonl",
            line_offset=10_003,
            session_id="native-budget-only-incomplete",
            timestamp=now - dt.timedelta(days=20),
        )
        cache.commit()
        state = build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=visible_start,
                now_utc=now, display_tz_name="UTC", codex_budget={
                    "amount_usd": 10.0, "period": "calendar-month", "alert_thresholds": (80, 100),
                },
            ),
            data_version="budget-only-incomplete-v1",
        )

        assert state.availability == "partial"
        assert state.data["projects"]["rows"] == ()
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("name", ("_codex_session_roots", "_codex_home_roots"))
def test_rooted_fallback_sessions_never_discover_filesystem(tmp_path, monkeypatch, name):
    ns, cache, stats, context = _mixed_metadata_context(tmp_path, monkeypatch)
    try:
        cache.execute(
            "UPDATE codex_session_entries SET session_id=? WHERE session_id=?",
            ("same-native-session", "native-missing-project-metadata"),
        )
        _insert_incomplete_accounting_row(
            cache,
            source_path="/cached/root-a/second-session-file.jsonl",
            line_offset=10_004,
            session_id="same-native-session",
        )
        cache.commit()
        monkeypatch.setitem(
            ns, name, lambda: (_ for _ in ()).throw(AssertionError(name)),
        )
        monkeypatch.setattr(
            pathlib.Path, "is_dir", lambda *_: (_ for _ in ()).throw(AssertionError("is_dir")),
        )

        state = build_codex_source_state(context, data_version=f"rooted-{name}")

        assert state.data["sessions"]["total_sessions"] == 3
        assert len({row["key"] for row in state.data["sessions"]["rows"]}) == 3

        # #1108 T5: a supplied read scope withholds a retired root's rows on
        # the same filesystem-free path, discovery and recognition included.
        cache_mod = sys.modules["_cctally_cache"]
        current = frozenset(
            row[0] for row in cache.execute(
                "SELECT DISTINCT source_root_key FROM codex_session_entries"))
        _insert_incomplete_accounting_row(
            cache,
            source_path="/cached/retired-root/retired-session.jsonl",
            line_offset=10_006,
            session_id="retired-native-session",
            source_root_key="retired-root",
        )
        cache.commit()
        for probe in ("_discover_codex_files_with_roots",
                      "_codex_file_is_recognizable"):
            monkeypatch.setattr(
                cache_mod, probe,
                lambda *_a, _probe=probe, **_k: (_ for _ in ()).throw(
                    AssertionError(_probe)))
        unscoped = build_codex_source_state(
            context, data_version=f"rooted-{name}-unscoped")
        assert unscoped.data["sessions"]["total_sessions"] == 4
        scoped = build_codex_source_state(
            dataclasses.replace(context, codex_root_scope=cache_mod._CodexPruneScope(
                configured_root_keys=current, recognized_root_keys=current)),
            data_version=f"rooted-{name}-scoped")
        assert scoped.data["sessions"]["total_sessions"] == 3
    finally:
        cache.close()
        stats.close()


def test_rooted_fallback_keeps_same_file_and_native_id_separate_across_roots(
    tmp_path, monkeypatch,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    try:
        original = cache.execute(
            "SELECT id, source_root_key FROM codex_session_entries ORDER BY id LIMIT 1"
        ).fetchone()
        assert original is not None
        original_id, first_root = original
        cache.execute("DELETE FROM codex_session_entries WHERE id != ?", (original_id,))
        cache.execute(
            "UPDATE codex_session_entries SET source_path=?, session_id=?, "
            "conversation_key=NULL, input_tokens=?, cached_input_tokens=?, "
            "output_tokens=?, reasoning_output_tokens=?, total_tokens=? WHERE id=?",
            (
                "/cached/shared/rollout.jsonl", "same-native-session",
                10, 2, 4, 0, 14, original_id,
            ),
        )
        second_root = f"{first_root}-second"
        _insert_incomplete_accounting_row(
            cache,
            source_path="/cached/shared/rollout.jsonl",
            line_offset=10_005,
            session_id="same-native-session",
            source_root_key=second_root,
        )
        cache.execute(
            "UPDATE codex_session_entries SET input_tokens=?, cached_input_tokens=?, "
            "output_tokens=?, reasoning_output_tokens=?, total_tokens=? "
            "WHERE source_root_key=?",
            (20, 3, 7, 1, 27, second_root),
        )
        cache.commit()

        state = build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="rooted-cross-root-v1",
        )

        rows = state.data["sessions"]["rows"]
        assert state.availability == "partial"
        assert state.data["sessions"]["total_sessions"] == 2
        assert {row["total_tokens"] for row in rows} == {14, 27}
        assert len({row["key"] for row in rows}) == 2
        assert all(row["key"].startswith("session:") for row in rows)
        assert all("/cached/shared/rollout.jsonl" not in row["key"] for row in rows)
        assert all("same-native-session" not in row["key"] for row in rows)
    finally:
        cache.close()
        stats.close()


def test_complete_metadata_defensively_falls_back_once_when_qualified_read_fails(
    tmp_path, monkeypatch,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        monkeypatch.setattr(
            source_module,
            "load_qualified_codex_entries",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                sys.modules["_cctally_source_analytics"].QualifiedMetadataUnavailable("race")
            ),
        )
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="defensive-fallback-v1",
        )

        assert state.availability == "partial"
        assert state.freshness == "fresh"
        assert state.warnings[0].code == "codex_metadata_incomplete"
        # #834 S2 (#829) CHANGED this expectation deliberately. The raise above
        # carries the constructor's default `transient=True`, so this is a
        # failure of the READ, and the published carrier is overridden to
        # `transient_read_failure` with `retryable` true. Advising the cache
        # rebuild here named a remedy for a problem the reader does not have,
        # while the detail note beside it said the build would retry — the
        # exact conflation the typed health result exists to end. The message
        # now matches the carrier.
        assert state.warnings[0].message == (
            "Codex project metadata could not be read for this build; it will "
            "retry on the next refresh."
        )
        assert "0 Codex accounting row(s)" not in state.warnings[0].message
        assert "--rebuild" not in state.warnings[0].message
        # #846 §4.6 rule 1 CHANGED this expectation again, and states the
        # change plainly: a transient generation publishes NO Codex project
        # rows on any path. A build whose own metadata read raised has
        # established nothing about the rows, so publishing them through the
        # partial fold showed a ranking the read never qualified. The route's
        # disclosure moves to the malformed generation, which is the
        # reproducible degraded state.
        assert state.data["projects"]["rows"] == ()
        assert state.metadata_health == {
            "state": "transient_read_failure", "incomplete_rows": None,
            "retryable": True,
        }
    finally:
        cache.close()
        stats.close()


def test_metadata_health_and_accounting_share_one_read_snapshot(tmp_path, monkeypatch):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    try:
        root_key, _model = _insert_incomplete_accounting_row(
            cache,
            source_path="/cached/snapshot-race.jsonl",
            line_offset=10_006,
            session_id="native-snapshot-race",
            conversation_key="snapshot-race-key",
        )
        cache.commit()
        cache.execute("BEGIN")
        before = sys.modules["_cctally_source_analytics"].load_codex_project_metadata_health(
            cache_conn=cache, start=START, end=NOW + dt.timedelta(microseconds=1),
        )
        writer = ns["open_cache_db"]()
        try:
            writer.execute(
                "INSERT INTO codex_conversation_threads "
                "(conversation_key, source_root_key, native_thread_id, root_thread_id, source_path) "
                "VALUES (?, ?, ?, ?, ?)",
                ("snapshot-race-key", root_key, "native", "root", "/cached/snapshot-race.jsonl"),
            )
            writer.commit()
            current = build_codex_source_state(
                DashboardReadContext(
                    cache_conn=cache, stats_conn=stats, range_start=START,
                    now_utc=NOW, display_tz_name="UTC",
                ),
                data_version="snapshot-race-current",
            )
        finally:
            writer.close()
        cache.rollback()
        next_generation = build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="snapshot-race-next",
        )

        assert before.incomplete_rows == 1
        assert current.availability == "partial"
        assert next_generation.capabilities["projects"].status == "supported"
    finally:
        cache.close()
        stats.close()


def test_codex_read_model_reuses_shipped_view_kernels_with_safe_native_vocabulary(
    tmp_path, monkeypatch,
):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        context = DashboardReadContext(
            cache_conn=cache,
            stats_conn=stats,
            range_start=START,
            now_utc=NOW,
            display_tz_name="UTC",
            week_start_idx=0,
            speed="standard",
        )
        _install_active_native_cycle(
            monkeypatch, source_module, reset=NOW + dt.timedelta(days=2), root=_cache_root_key(cache),
        )
        state = source_module.build_codex_source_state(context, data_version="codex-v1")
        entries = ns["iter_codex_entries"](cache, START, NOW)
        expected_daily = ns["build_codex_daily_view"](entries, now_utc=NOW, tz_name="UTC")
        expected_monthly = ns["build_codex_monthly_view"](entries, now_utc=NOW, tz_name="UTC")
        expected_sessions = ns["build_codex_session_view"](entries, now_utc=NOW, tz_name="UTC")

        assert state.source == "codex"
        assert state.availability == "ok"
        assert state.data["hero"]["cycle"]["window_minutes"] == 10_080
        assert state.data["hero"]["cost_usd"] == 0.0
        assert state.data["hero"]["total_tokens"] == 0
        assert state.data["periods"]["daily"]["total_cost_usd"] == expected_daily.total_cost_usd
        assert state.data["periods"]["monthly"]["total_tokens"] == expected_monthly.total_tokens
        assert state.data["periods"]["weekly"]["total_cost_usd"] == 0.0
        assert state.capabilities["weekly"].status == "derived"
        assert state.capabilities["weekly"].semantics == "native-reset-cycles"
        assert state.data["periods"]["daily"]["rows"][0]["model_breakdowns"] == tuple(
            dict(row) for row in expected_daily.rows[0].model_breakdowns
        )
        assert state.data["sessions"]["total_cost_usd"] == expected_sessions.total_cost_usd
        assert state.data["sessions"]["total_tokens"] == expected_sessions.total_tokens
        assert state.capabilities["projects"].status == "supported"
        assert state.data["projects"]["rows"]
        assert all(row["key"].startswith("project:") for row in state.data["projects"]["rows"])
        qualified = sys.modules["_cctally_dashboard_sources"].load_qualified_codex_entries(
            START, NOW, speed="standard", sync=False,
        )
        assert qualified
        assert {
            row["key"] for row in state.data["projects"]["rows"]
        }.isdisjoint({entry.project_key for entry in qualified})
        assert {"summary", "blocks", "histories", "milestones"} <= set(state.data["quota"])
        assert {"milestones", "projected"} <= set(state.data["budget"])
        assert state.data["alerts"]["rows"] == ()
        assert {"quota", "budget", "alerts"} <= set(state.data["hero"])
        assert state.capabilities["forensics"].semantics == "inclusive-input-token-reuse"
        assert "cache_hit_pct" not in state.data["hero"]
        assert all(row["key"].startswith("session:") for row in state.data["sessions"]["rows"])
        assert all(row["source"] == "codex" for row in state.data["sessions"]["rows"])
        assert all(row["source"] == "codex" for row in state.data["projects"]["rows"])
        assert all(row["source"] == "codex" for row in state.data["quota"]["blocks"])
        assert all(row["source"] == "codex" for row in state.data["quota"]["histories"])
        assert all(row["source"] == "codex" for row in state.data["quota"]["milestones"])

        raw_root = cache.execute("SELECT source_root_key FROM codex_source_roots").fetchone()[0]
        raw_session = cache.execute("SELECT session_id FROM codex_session_entries").fetchone()[0]
        public = repr(state.data)
        assert raw_root not in public
        assert raw_session not in public
    finally:
        cache.close()
        stats.close()


def test_dashboard_source_semantics_ignore_fast_preference_and_use_week_start(
    tmp_path, monkeypatch,
):
    ns, _cache, _stats = _seeded_context(tmp_path, monkeypatch)
    try:
        (tmp_path / "provider" / "config.toml").write_text(
            'service_tier = "fast"\n', encoding="utf-8",
        )

        semantics = resolve_dashboard_source_semantics(
            {"collector": {"week_start": "sunday"}},
            display_tz_name="UTC",
        )

        assert semantics.speed == ns["_resolve_codex_speed"]("auto") == "auto"
        assert semantics.week_start_idx == ns["WEEKDAY_MAP"]["sunday"]
        assert semantics.week_start_name == "sunday"
    finally:
        _cache.close()
        _stats.close()


def test_codex_hero_budget_uses_configured_calendar_status_and_pace_kernels(
    tmp_path, monkeypatch,
):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    config = {
        "collector": {"week_start": "sunday"},
        "budget": {
            "codex": {
                "amount_usd": 10.0,
                "period": "calendar-month",
                "alert_thresholds": [80, 100],
            },
        },
    }
    try:
        budget_cfg = ns["_get_budget_config"](config)["codex"]
        context = DashboardReadContext(
            cache_conn=cache,
            stats_conn=stats,
            range_start=START,
            now_utc=NOW,
            display_tz_name="UTC",
            week_start_idx=6,
            week_start_name="sunday",
            codex_budget=budget_cfg,
        )
        state = build_codex_source_state(context, data_version="budget-v1")
        expected_inputs = ns["_build_vendor_budget_inputs"](
            vendor="codex",
            period="calendar-month",
            target_usd=10.0,
            alert_thresholds=(80, 100),
            now_utc=NOW,
            config=config,
            tz=dt.timezone.utc,
            skip_sync=True,
        )
        expected = ns["compute_budget_status"](expected_inputs)

        budget = state.data["hero"]["budget"]
        assert budget["period"] == "calendar-month"
        assert budget["spent_usd"] == pytest.approx(expected.spent_usd)
        assert budget["verdict"] == expected.verdict
        assert budget["pace"]["daily_usd"] == pytest.approx(expected.daily_pace_usd)
        refreshed = refresh_codex_source_clock(
            state, now_utc=NOW + dt.timedelta(hours=6),
        )
        assert refreshed.data_version == state.data_version
        assert refreshed.last_success_at == state.last_success_at
        assert refreshed.data["hero"]["budget"]["spent_usd"] == budget["spent_usd"]
        assert refreshed.data["hero"]["budget"]["pace"] != budget["pace"]
    finally:
        cache.close()
        stats.close()


def test_idle_budget_refresh_recomputes_trailing_24_hour_pace_from_frozen_cost_events(
    tmp_path, monkeypatch,
):
    """An entry that ages out on idle must match a fresh canonical build."""
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    config = {
        "collector": {"week_start": "sunday"},
        "budget": {
            "codex": {
                "amount_usd": 10.0,
                "period": "calendar-month",
                "alert_thresholds": [80, 100],
            },
        },
    }
    initial_now = NOW
    idle_now = NOW + dt.timedelta(hours=2)
    try:
        # The first row is in the original 24h numerator but is outside it at
        # the idle instant.  A second row remains, so the expected value is
        # non-zero and this cannot pass by merely zeroing the pace.
        row_id = cache.execute(
            "SELECT id FROM codex_session_entries ORDER BY id LIMIT 1"
        ).fetchone()[0]
        cache.execute(
            "UPDATE codex_session_entries SET timestamp_utc=? WHERE id=?",
            ((initial_now - dt.timedelta(hours=23)).isoformat(), row_id),
        )
        cache.execute(
            "INSERT INTO codex_session_entries "
            "(source_path, line_offset, timestamp_utc, session_id, model, "
            "input_tokens, cached_input_tokens, output_tokens, reasoning_output_tokens, "
            "total_tokens, source_root_key, conversation_key) "
            "SELECT ?, ?, ?, session_id, model, input_tokens, cached_input_tokens, "
            "output_tokens, reasoning_output_tokens, total_tokens, source_root_key, "
            "conversation_key FROM codex_session_entries WHERE id=?",
            ("/private/idle-recent.jsonl", 2,
             (initial_now - dt.timedelta(hours=1)).isoformat(), row_id),
        )
        cache.commit()
        budget_cfg = ns["_get_budget_config"](config)["codex"]

        def build(now):
            return build_codex_source_state(
                DashboardReadContext(
                    cache_conn=cache,
                    stats_conn=stats,
                    range_start=START,
                    now_utc=now,
                    display_tz_name="UTC",
                    week_start_idx=6,
                    week_start_name="sunday",
                    codex_budget=budget_cfg,
                ),
                data_version="budget-clock-v1",
            )

        initial = build(initial_now)
        refreshed = refresh_codex_source_clock(initial, now_utc=idle_now)
        expected = build(idle_now)
        initial_budget = initial.data["hero"]["budget"]
        refreshed_budget = refreshed.data["hero"]["budget"]
        expected_budget = expected.data["hero"]["budget"]

        assert initial_budget["recent_24h_usd"] > expected_budget["recent_24h_usd"] > 0
        assert refreshed_budget["recent_24h_usd"] == pytest.approx(
            expected_budget["recent_24h_usd"], abs=1e-12,
        )
        assert refreshed_budget["pace"] == pytest.approx(expected_budget["pace"])
        assert refreshed_budget["verdict"] == expected_budget["verdict"]
        assert refreshed.data_version == initial.data_version
    finally:
        cache.close()
        stats.close()


def test_retained_codex_source_keeps_private_clock_data_for_idle_budget_refresh(
    tmp_path, monkeypatch,
):
    """A contention-retained source keeps its clock kernel without publishing it."""
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    config = {
        "collector": {"week_start": "sunday"},
        "budget": {
            "codex": {
                "amount_usd": 10.0,
                "period": "calendar-month",
                "alert_thresholds": [80, 100],
            },
        },
    }
    initial_now = NOW
    idle_now = NOW + dt.timedelta(hours=2)
    try:
        # One cost is in the original trailing-24h window only; the second
        # remains at the idle instant.  This makes stale clock retention
        # observably wrong without relying on an all-zero outcome.
        row_id = cache.execute(
            "SELECT id FROM codex_session_entries ORDER BY id LIMIT 1"
        ).fetchone()[0]
        cache.execute(
            "UPDATE codex_session_entries SET timestamp_utc=? WHERE id=?",
            ((initial_now - dt.timedelta(hours=23)).isoformat(), row_id),
        )
        cache.execute(
            "INSERT INTO codex_session_entries "
            "(source_path, line_offset, timestamp_utc, session_id, model, "
            "input_tokens, cached_input_tokens, output_tokens, reasoning_output_tokens, "
            "total_tokens, source_root_key, conversation_key) "
            "SELECT ?, ?, ?, session_id, model, input_tokens, cached_input_tokens, "
            "output_tokens, reasoning_output_tokens, total_tokens, source_root_key, "
            "conversation_key FROM codex_session_entries WHERE id=?",
            ("/private/retained-idle-recent.jsonl", 2,
             (initial_now - dt.timedelta(hours=1)).isoformat(), row_id),
        )
        cache.commit()
        _install_active_native_cycle(
            monkeypatch,
            source_module,
            reset=initial_now + dt.timedelta(days=2),
            now_utc=initial_now,
            root=_cache_root_key(cache),
        )
        tui = ns["_cctally_tui"]
        initial_bundle = tui._tui_build_source_bundle(
            claude_input_identity=tui._tui_read_claude_input_identity(stats),
            stats_conn=stats,
            now_utc=initial_now,
            display_tz_name="UTC",
            codex_ingest_contended=False,
            claude_cost_usd=0.0,
            claude_total_tokens=0,
            raw_config=config,
        )
        initial = initial_bundle.sources["codex"]
        assert initial.availability == "ok"
        assert initial.data["hero"]["budget"]["recent_24h_usd"] > 0
        assert initial.clock_data is not None

        # Exercise the production retained-source path, rather than a hand
        # constructed partial state.
        degraded_bundle = tui._tui_build_source_bundle(
            claude_input_identity=tui._tui_read_claude_input_identity(stats),
            stats_conn=stats,
            now_utc=initial_now,
            display_tz_name="UTC",
            codex_ingest_contended=True,
            claude_cost_usd=0.0,
            claude_total_tokens=0,
            prior_bundle=initial_bundle,
            raw_config=config,
        )
        degraded = degraded_bundle.sources["codex"]
        assert degraded.availability == "partial"
        assert degraded.freshness == "stale"
        assert degraded.data_version == initial.data_version

        budget_cfg = ns["_get_budget_config"](config)["codex"]
        expected = build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache,
                stats_conn=stats,
                range_start=idle_now - dt.timedelta(days=30),
                now_utc=idle_now,
                display_tz_name="UTC",
                week_start_idx=6,
                week_start_name="sunday",
                codex_budget=budget_cfg,
            ),
            data_version=degraded.data_version,
        )
        refreshed = refresh_codex_source_clock(degraded, now_utc=idle_now)
        refreshed_budget = refreshed.data["hero"]["budget"]
        expected_budget = expected.data["hero"]["budget"]

        assert refreshed_budget["recent_24h_usd"] == pytest.approx(
            expected_budget["recent_24h_usd"], abs=1e-12,
        )
        assert refreshed_budget["pace"] == pytest.approx(expected_budget["pace"])
        assert refreshed_budget["verdict"] == expected_budget["verdict"]
        assert refreshed.data_version == degraded.data_version

        wire = importlib.import_module("_cctally_dashboard_envelope")._source_state_to_wire(degraded)
        assert "clock_data" not in wire
        assert "/private/retained-idle-recent.jsonl" not in repr(wire)
    finally:
        cache.close()
        stats.close()


def test_calendar_month_budget_reads_the_exact_31_day_window_without_widening_visible_rows(
    tmp_path, monkeypatch,
):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    now = dt.datetime(2026, 7, 31, 23, 30, tzinfo=UTC)
    visible_start = now - dt.timedelta(days=30)
    config = {
        "collector": {"week_start": "monday"},
        "budget": {
            "codex": {
                "amount_usd": 10.0,
                "period": "calendar-month",
                "alert_thresholds": [80, 100],
            },
        },
    }
    try:
        cache.execute(
            "UPDATE codex_session_entries SET timestamp_utc=?",
            (dt.datetime(2026, 7, 1, 1, tzinfo=UTC).isoformat(),),
        )
        cache.commit()
        budget_cfg = ns["_get_budget_config"](config)["codex"]
        _install_active_native_cycle(
            monkeypatch,
            source_module,
            reset=now + dt.timedelta(days=2),
            now_utc=now,
            root=_cache_root_key(cache),
        )
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache,
                stats_conn=stats,
                range_start=visible_start,
                now_utc=now,
                display_tz_name="UTC",
                week_start_idx=0,
                week_start_name="monday",
                codex_budget=budget_cfg,
            ),
            data_version="calendar-month-31d",
        )
        expected_inputs = ns["_build_vendor_budget_inputs"](
            vendor="codex",
            period="calendar-month",
            target_usd=10.0,
            alert_thresholds=(80, 100),
            now_utc=now,
            config=config,
            tz=dt.timezone.utc,
            skip_sync=True,
        )
        expected = ns["compute_budget_status"](expected_inputs)

        budget = state.data["hero"]["budget"]
        assert budget["spent_usd"] == pytest.approx(expected.spent_usd)
        assert budget["pace"]["daily_usd"] == pytest.approx(expected.daily_pace_usd)
        assert budget["verdict"] == expected.verdict
        assert budget["spent_usd"] > 0
        assert state.data["hero"]["cost_usd"] == 0.0
        assert state.data["periods"]["daily"]["rows"] == ()
    finally:
        cache.close()
        stats.close()


def test_dashboard_quota_loader_bounds_history_but_retains_active_boundary_evidence(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    quota_module = sys.modules["_cctally_quota"]
    cache = ns["open_cache_db"]()
    now = dt.datetime(2026, 7, 31, 12, tzinfo=UTC)
    old_active = now - dt.timedelta(days=20)
    recent_cutoff = now - dt.timedelta(days=2)
    rows = []
    for index in range(600):
        captured = now - dt.timedelta(days=40) + dt.timedelta(hours=index)
        rows.append((
            "codex", "root-history", "/private/history.jsonl", index,
            captured.isoformat(), "primary", "limit-history", "History", 10080,
            float(index % 100), (captured + dt.timedelta(days=7)).isoformat(),
        ))
    rows.append((
        "codex", "root-active", "/private/active.jsonl", 9999,
        old_active.isoformat(), "primary", "limit-active", "Active", 10080,
        42.0, (now + dt.timedelta(days=1)).isoformat(),
    ))
    try:
        cache.executemany(
            "INSERT INTO quota_window_snapshots "
            "(source, source_root_key, source_path, line_offset, captured_at_utc, "
            "observed_slot, logical_limit_key, limit_name, window_minutes, "
            "used_percent, resets_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        cache.commit()

        unbounded = quota_module.load_codex_quota_observations(cache_conn=cache)
        signatures = {}
        traced_sql = []
        cache.set_trace_callback(traced_sql.append)
        bounded = quota_module.load_codex_quota_observations(
            source_root_keys=("root-history", "root-active"),
            cache_conn=cache,
            captured_at_or_after=recent_cutoff,
            active_at=now,
            max_rows=25,
            physical_signatures=signatures,
        )
        cache.set_trace_callback(None)

        assert len(unbounded) == 601
        assert len(bounded) <= 25
        assert any(row.identity.source_root_key == "root-active" for row in bounded)
        assert all(
            row.captured_at >= recent_cutoff or row.resets_at > now
            for row in bounded
        )
        assert signatures == {
            root_key: quota_module._signature(unbounded, root_key)
            for root_key in ("root-history", "root-active")
        }
        assert any(
            "LIMIT 25" in statement and "unixepoch(captured_at_utc)" in statement
            for statement in traced_sql
        )
    finally:
        cache.close()


def test_codex_source_build_bounds_quota_reads_with_retained_history_and_exact_projection(
    tmp_path, monkeypatch,
):
    """A real source build must not materialize stale quota history to validate it."""
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    root_key = cache.execute(
        "SELECT source_root_key FROM codex_source_roots ORDER BY source_root_key LIMIT 1"
    ).fetchone()[0]
    stale = NOW - dt.timedelta(days=730)
    try:
        cache.executemany(
            "INSERT INTO quota_window_snapshots "
            "(source, source_root_key, source_path, line_offset, captured_at_utc, "
            "observed_slot, logical_limit_key, limit_name, window_minutes, "
            "used_percent, resets_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    "codex", root_key, f"/private/retained/{index}.jsonl", index,
                    stale.isoformat(), f"stale-{index}", f"stale-limit-{index}",
                    "Retained quota", 300, 10.0,
                    (stale + dt.timedelta(hours=5)).isoformat(),
                )
                for index in range(5_000)
            ),
        )
        cache.commit()
        # Reconciliation is the production post-ingest writer; the dashboard
        # source build itself is the bounded reader under test.
        ns["reconcile_codex_quota_projection"](now=NOW)
        sql: list[str] = []
        cache.set_trace_callback(sql.append)
        state = build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache,
                stats_conn=stats,
                range_start=START,
                now_utc=NOW,
                display_tz_name="UTC",
            ),
            data_version="quota-scale-v1",
        )
        cache.set_trace_callback(None)

        quota_queries = [
            " ".join(statement.split()) for statement in sql
            if "FROM quota_window_snapshots" in statement
        ]
        assert quota_queries
        # Each read is bounded by the capture cutoff or by active-at-now (the
        # #862 recent read takes the active rows in their own statement), and
        # by the observation cap.
        for statement in quota_queries:
            assert ("unixepoch(captured_at_utc) >=" in statement
                    or "unixepoch(resets_at_utc) > unixepoch(" in statement), statement
            limit = re.search(r"\bLIMIT (\d+)\b", statement)
            assert limit and int(limit.group(1)) <= 1000, statement
        assert state.data["quota"]["summary"]["active_window_count"] > 0
        assert len(state.data["quota"]["histories"]) <= 250
    finally:
        cache.set_trace_callback(None)
        cache.close()
        stats.close()


def test_codex_session_resource_keys_include_the_root_qualified_grouping_id():
    source_module = sys.modules["_cctally_dashboard_sources"]
    shared = {
        "session_id": "same-inner-session",
        "session_id_path": "2026/07/16/rollout-shared",
        "session_file": "rollout-shared",
        "directory": "2026/07/16",
        "input_tokens": 1,
        "cached_input_tokens": 0,
        "output_tokens": 1,
        "reasoning_output_tokens": 0,
        "total_tokens": 2,
        "cost_usd": 0.1,
        "models": ("gpt-5",),
        "last_activity": NOW,
    }
    view = SimpleNamespace(
        rows=(
            SimpleNamespace(**shared, codex_root="/private/root-a"),
            SimpleNamespace(**shared, codex_root="/private/root-b"),
        ),
        total_sessions=2,
        total_cost_usd=0.2,
        total_tokens=4,
    )

    wire = source_module._session_wire(view)

    keys = [row["key"] for row in wire["rows"]]
    assert len(set(keys)) == 2
    assert "/private/root-a" not in repr(wire)
    assert "/private/root-b" not in repr(wire)


def test_codex_session_resource_key_honors_oracle_path_alias():
    """A fixture realpath spelling must not leak into the opaque row key."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    from _lib_source_identity import identity_path_alias

    shared = {
        "session_id": "same-inner-session",
        "session_id_path": "2026/08/19/rollout-shared",
        "session_file": "rollout-shared",
        "directory": "2026/08/19",
        "input_tokens": 1,
        "cached_input_tokens": 0,
        "output_tokens": 1,
        "reasoning_output_tokens": 0,
        "total_tokens": 2,
        "cost_usd": 0.1,
        "models": ("gpt-5",),
        "last_activity": NOW,
    }

    def key_for(root: str) -> str:
        view = SimpleNamespace(
            rows=(SimpleNamespace(**shared, codex_root=root),),
            total_sessions=1,
            total_cost_usd=0.1,
            total_tokens=2,
        )
        return source_module._session_wire(view)["rows"][0]["key"]

    logical_root = "/tmp/cctally-oracle-small-seed42/codex-0"
    physical_root = "/private" + logical_root
    with identity_path_alias("/private/tmp/cctally-oracle-small-seed42",
                             "/tmp/cctally-oracle-small-seed42"):
        assert key_for(physical_root) == key_for(logical_root)


def test_quota_hero_summary_uses_the_active_baseline_not_a_historical_high_watermark():
    source_module = sys.modules["_cctally_dashboard_sources"]
    cache = sqlite3.connect(":memory:")
    stats = sqlite3.connect(":memory:")
    now = dt.datetime(2026, 7, 20, 12, tzinfo=UTC)
    identity = QuotaWindowIdentity(
        source="codex", source_root_key="root", logical_limit_key="limit",
        observed_slot="primary", window_minutes=300,
    )
    observations = (
        QuotaObservation(
            identity=identity, captured_at=now - dt.timedelta(hours=6),
            used_percent=98.0, resets_at=now - dt.timedelta(hours=1),
            source_path="/private/historical.jsonl", line_offset=1,
        ),
        QuotaObservation(
            identity=identity, captured_at=now - dt.timedelta(minutes=10),
            used_percent=20.0, resets_at=now + dt.timedelta(hours=4),
            source_path="/private/active.jsonl", line_offset=2,
        ),
    )
    try:
        quota = source_module._quota_read_model(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=now, display_tz_name="UTC",
            ),
            observations,
            decorated=False,
        )

        assert quota["summary"]["latest_percent"] == 20.0
        assert quota["summary"]["freshness"] == "fresh"
    finally:
        cache.close()
        stats.close()


def test_dashboard_quota_read_model_caps_histories_active_rows_and_milestones():
    source_module = sys.modules["_cctally_dashboard_sources"]
    cache = sqlite3.connect(":memory:")
    stats = sqlite3.connect(":memory:")
    now = dt.datetime(2026, 7, 20, 12, tzinfo=UTC)
    observations = []
    for index in range(300):
        identity = QuotaWindowIdentity(
            source="codex", source_root_key=f"root-{index}",
            logical_limit_key=f"limit-{index}", observed_slot="primary",
            window_minutes=300,
        )
        observations.extend((
            QuotaObservation(
                identity=identity, captured_at=now - dt.timedelta(minutes=20),
                used_percent=10.0, resets_at=now + dt.timedelta(hours=4),
                source_path=f"/private/{index}.jsonl", line_offset=1,
            ),
            QuotaObservation(
                identity=identity, captured_at=now - dt.timedelta(minutes=5),
                used_percent=11.0, resets_at=now + dt.timedelta(hours=4),
                source_path=f"/private/{index}.jsonl", line_offset=2,
            ),
        ))
    try:
        quota = source_module._quota_read_model(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=now, display_tz_name="UTC",
            ),
            observations,
            decorated=False,
        )

        assert len(quota["histories"]) <= source_module.SOURCE_HISTORY_LIMIT
        assert len(quota["summary"]["active"]) <= source_module.SOURCE_HISTORY_LIMIT
        assert len(quota["milestones"]) <= source_module.SOURCE_HISTORY_LIMIT
    finally:
        cache.close()
        stats.close()


def test_dashboard_quota_cap_reserves_freshest_model_scoped_history(monkeypatch):
    """After active account rows, capped history retains the most recently
    captured independent-pool fact.  Resource-key order is deliberately made
    adverse so the asserted rule is recency, not an incidental digest order."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    monkeypatch.setattr(source_module, "SOURCE_HISTORY_LIMIT", 4)
    cache = sqlite3.connect(":memory:")
    stats = sqlite3.connect(":memory:")
    now = dt.datetime(2026, 7, 20, 12, tzinfo=UTC)

    active = [
        _quota_observation(
            root=f"active-{index}",
            window_minutes=10_080,
            resets_at=now + dt.timedelta(days=7),
            captured_at=now - dt.timedelta(minutes=index + 1),
            logical_limit_key=f"active-limit-{index}",
            used_percent=20.0 + index,
        )
        for index in range(3)
    ]
    inactive_standard = [
        _quota_observation(
            root=f"inactive-{index}",
            window_minutes=10_080,
            resets_at=now - dt.timedelta(days=1),
            captured_at=now - dt.timedelta(days=index + 1),
            logical_limit_key=f"inactive-limit-{index}",
        )
        for index in range(2)
    ]

    model_specs = []
    for index in range(4):
        root = f"pool-{index}"
        logical_limit_key = f"pool-limit-{index}"
        key = source_module.dashboard_resource_key(
            "quota", "codex", root, logical_limit_key, "primary", 10_080,
        )
        model_specs.append((key, root, logical_limit_key))
    model_specs.sort()
    model_scoped = [
        _quota_observation(
            root=root,
            window_minutes=10_080,
            resets_at=now + dt.timedelta(days=3),
            # The old digest-order cap chooses model_specs[0], which is oldest.
            captured_at=now - dt.timedelta(hours=len(model_specs) - index),
            limit_name="GPT-5.3-Codex-Spark",
            logical_limit_key=logical_limit_key,
            used_percent=90.0 + index,
        )
        for index, (_key, root, logical_limit_key) in enumerate(model_specs)
    ]
    freshest_at = max(row.captured_at for row in model_scoped)

    try:
        quota = source_module._quota_read_model(
            DashboardReadContext(
                cache_conn=cache,
                stats_conn=stats,
                range_start=START,
                now_utc=now,
                display_tz_name="UTC",
            ),
            (*active, *inactive_standard, *model_scoped),
            decorated=False,
        )
    finally:
        cache.close()
        stats.close()

    assert len(quota["histories"]) == 4
    assert quota["summary"]["active_window_count"] == 3
    assert quota["summary"]["latest_percent"] == 22.0
    retained_pools = [
        row for row in quota["histories"] if row.get("model_scoped")
    ]
    assert len(retained_pools) == 1
    assert retained_pools[0]["captured_at"] == freshest_at.isoformat()
    assert retained_pools[0]["current_percent"] > quota["summary"]["latest_percent"]

    from _lib_dashboard_sources import SourceDashboardState
    refreshed = source_module.refresh_codex_source_clock(
        SourceDashboardState(
            source="codex",
            availability="ok",
            freshness="fresh",
            warnings=(),
            data_version="issue-412-cap",
            last_success_at=now,
            capabilities={},
            data={"quota": quota},
        ),
        now_utc=now + dt.timedelta(minutes=5),
    )
    refreshed_quota = refreshed.data["quota"]
    assert [
        (row["key"], row.get("model_scoped"), row["captured_at"])
        for row in refreshed_quota["histories"]
    ] == [
        (row["key"], row.get("model_scoped"), row["captured_at"])
        for row in quota["histories"]
    ]
    assert refreshed_quota["summary"]["active_window_count"] == 3
    assert refreshed_quota["summary"]["latest_percent"] == 22.0
    assert refreshed_quota["summary"]["freshness"] == "fresh"


def test_dashboard_quota_milestones_include_native_window_and_accounting_costs():
    source_module = sys.modules["_cctally_dashboard_sources"]
    cache = sqlite3.connect(":memory:")
    stats = sqlite3.connect(":memory:")
    now = dt.datetime(2026, 7, 20, 12, tzinfo=UTC)
    reset = now + dt.timedelta(days=2)
    identity = QuotaWindowIdentity(
        source="codex", source_root_key="root-a", logical_limit_key="weekly",
        observed_slot="primary", window_minutes=10_080,
    )
    observations = (
        QuotaObservation(
            identity=identity, captured_at=now - dt.timedelta(hours=2),
            used_percent=5.0, resets_at=reset,
            source_path="/private/a.jsonl", line_offset=1,
        ),
        QuotaObservation(
            identity=identity, captured_at=now - dt.timedelta(hours=1),
            used_percent=6.0, resets_at=reset,
            source_path="/private/a.jsonl", line_offset=2,
        ),
    )
    accounting_entries = (
        SimpleNamespace(
            source_root_key="root-a", timestamp=now - dt.timedelta(hours=3),
            cost_usd=1.25,
        ),
        SimpleNamespace(
            source_root_key="root-a", timestamp=now - dt.timedelta(hours=1),
            cost_usd=2.75,
        ),
    )
    try:
        quota = source_module._quota_read_model(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=now, display_tz_name="UTC",
            ),
            observations,
            accounting_entries=accounting_entries,
            decorated=False,
        )

        milestone = quota["milestones"][0]
        assert milestone["quota_key"] == quota["histories"][0]["key"]
        assert milestone["window_minutes"] == 10_080
        assert milestone["resets_at"] == reset.isoformat()
        assert milestone["cumulative_usd"] == pytest.approx(4.0)
        assert milestone["marginal_usd"] == pytest.approx(4.0)
    finally:
        cache.close()
        stats.close()


def test_dashboard_current_cycle_uses_complete_durable_quota_breakdown():
    """The hero modal must not rebuild milestones from its capped read tail.

    The dashboard observation slice starts at 5%, while the durable projection
    retains the complete 1-6% block derived from the rollout JSONLs.  The modal
    contract is the canonical durable breakdown, not only the late 6% crossing.
    """
    load_script()
    source_module = sys.modules["_cctally_dashboard_sources"]
    cache = sqlite3.connect(":memory:")
    stats = sqlite3.connect(":memory:")
    now = dt.datetime(2026, 7, 20, 12, tzinfo=UTC)
    reset = now + dt.timedelta(days=2)
    identity = QuotaWindowIdentity(
        source="codex", source_root_key="root-a", logical_limit_key="weekly",
        observed_slot="primary", window_minutes=10_080,
    )
    cache.executescript("""
        CREATE TABLE quota_window_snapshots (
            source TEXT, source_root_key TEXT, source_path TEXT,
            line_offset INTEGER, captured_at_utc TEXT, observed_slot TEXT,
            logical_limit_key TEXT, limit_id TEXT, limit_name TEXT,
            window_minutes INTEGER, used_percent REAL, resets_at_utc TEXT,
            plan_type TEXT, individual_limit_json TEXT, reached_type TEXT
        );
        PRAGMA user_version=60;
        CREATE TABLE schema_migrations(name TEXT PRIMARY KEY);
        INSERT INTO schema_migrations VALUES ('060_codex_service_tier');
        CREATE TABLE schema_migrations_skipped(name TEXT PRIMARY KEY);
        CREATE TABLE codex_session_files (
            last_service_tier TEXT, service_tier_state INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE cache_meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE codex_session_entries (
            timestamp_utc TEXT, source_path TEXT, line_offset INTEGER,
            model TEXT, input_tokens INTEGER, cached_input_tokens INTEGER,
            output_tokens INTEGER, reasoning_output_tokens INTEGER,
            total_tokens INTEGER, source_root_key TEXT, service_tier TEXT
        );
    """)
    stats.executescript("""
        CREATE TABLE quota_percent_milestones (
            source TEXT, source_root_key TEXT, logical_limit_key TEXT,
            observed_slot TEXT, window_minutes INTEGER, resets_at_utc TEXT,
            percent_threshold INTEGER, captured_at_utc TEXT,
            source_path TEXT, line_offset INTEGER, orphaned_at TEXT,
            account_key TEXT
        );
    """)
    path = "/private/a.jsonl"
    for percent in range(7):
        captured = now - dt.timedelta(hours=7 - percent)
        cache.execute(
            "INSERT INTO quota_window_snapshots VALUES "
            "('codex', 'root-a', ?, ?, ?, 'primary', 'weekly', NULL, NULL, "
            "10080, ?, ?, NULL, NULL, NULL)",
            (path, percent, captured.isoformat(), float(percent), reset.isoformat()),
        )
        cache.execute(
            "INSERT INTO quota_window_snapshots VALUES "
            "('codex', 'root-a', ?, ?, ?, 'primary', 'five-hour', NULL, NULL, "
            "300, ?, ?, NULL, NULL, NULL)",
            (
                path, 100 + percent, captured.isoformat(), float(percent * 2),
                (captured + dt.timedelta(hours=4)).isoformat(),
            ),
        )
        if percent:
            stats.execute(
                "INSERT INTO quota_percent_milestones VALUES "
                "('codex', 'root-a', 'weekly', 'primary', 10080, ?, ?, ?, ?, ?, NULL, "
                "'unattributed')",
                (reset.isoformat(), percent, captured.isoformat(), path, percent),
            )
            cache.execute(
                "INSERT INTO codex_session_entries VALUES "
                "(?, ?, ?, 'gpt-5', 1000, 500, 100, 25, 1100, 'root-a', NULL)",
                (captured.isoformat(), path, percent),
            )
    cache.commit()
    stats.commit()
    # Simulate the dashboard's capped tail: the complete 1-4% crossings are
    # absent here but remain available in the durable projection above.
    observations = (
        QuotaObservation(
            identity=identity, captured_at=now - dt.timedelta(hours=2),
            used_percent=5.0, resets_at=reset,
            source_path=path, line_offset=5,
        ),
        QuotaObservation(
            identity=identity, captured_at=now - dt.timedelta(hours=1),
            used_percent=6.0, resets_at=reset,
            source_path=path, line_offset=6,
        ),
    )
    try:
        quota = source_module._quota_read_model(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=now, display_tz_name="UTC", speed="standard",
            ),
            observations,
            decorated=False,
        )

        weekly = [
            row for row in quota["milestones"]
            if row["window_minutes"] == 10_080
        ]
        assert [row["percent"] for row in weekly] == [6, 5, 4, 3, 2, 1]
        assert weekly[0]["cumulative_usd"] > weekly[-1]["cumulative_usd"]
        assert all(row["marginal_usd"] > 0 for row in weekly)
        assert [row["five_hour_percent"] for row in weekly] == [12, 10, 8, 6, 4, 2]
    finally:
        cache.close()
        stats.close()


def test_source_retained_history_wires_are_bounded_newest_first():
    source_module = sys.modules["_cctally_dashboard_sources"]
    stats = sqlite3.connect(":memory:")
    try:
        stats.executescript("""
            CREATE TABLE quota_window_blocks (
                source TEXT, source_root_key TEXT, logical_limit_key TEXT,
                observed_slot TEXT, window_minutes INTEGER, limit_name TEXT,
                resets_at_utc TEXT, current_percent REAL, orphaned_at TEXT
            );
            CREATE TABLE budget_milestones (
                vendor TEXT, period_start_at TEXT, period TEXT, threshold INTEGER,
                budget_usd REAL, spent_usd REAL, consumption_pct REAL,
                crossed_at_utc TEXT, alerted_at TEXT
            );
            CREATE TABLE projected_milestones (
                metric TEXT, period TEXT, threshold INTEGER, projected_value REAL,
                denominator REAL, crossed_at_utc TEXT, alerted_at TEXT
            );
            CREATE TABLE quota_threshold_events (
                source TEXT, source_root_key TEXT, logical_limit_key TEXT,
                observed_slot TEXT, window_minutes INTEGER, resets_at_utc TEXT,
                threshold INTEGER, severity TEXT, created_at_utc TEXT,
                disposition TEXT, orphaned_at TEXT
            );
        """)
        for index in range(251):
            stamp = f"2026-07-20T{index:04d}Z"
            stats.execute(
                "INSERT INTO quota_window_blocks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("codex", "root", "limit", "slot", 300, "Quota", stamp, index, None),
            )
            stats.execute(
                "INSERT INTO budget_milestones VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("codex", stamp, "calendar-week", index, 100, index, index, stamp, stamp),
            )
            stats.execute(
                "INSERT INTO projected_milestones VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("codex_budget_usd", "calendar-week", index, index, 100, stamp, stamp),
            )
            stats.execute(
                "INSERT INTO quota_threshold_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("codex", "root", "limit", "slot", 300, stamp, index, "warn", stamp, "alerted", None),
            )

        assert len(source_module._quota_wire(stats)) <= 250
        assert len(source_module._budget_wire(stats)) <= 250
        assert len(source_module._projected_budget_wire(stats)) <= 250
        assert len(source_module._alerts_wire(stats)) <= 250
    finally:
        stats.close()


def test_codex_source_builder_loads_quota_and_projects_once_from_context(
    tmp_path, monkeypatch,
):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    quota_loader = source_module.load_codex_quota_observations
    observations = quota_loader()
    calls: dict[str, list[object]] = {"quota": [], "projects": []}

    def quota_from_context(
        *, source_root_keys=None, cache_conn=None, captured_at_or_after=None,
        active_at=None, max_rows=None, physical_signatures=None,
        withhold_during_recovery=None,
        selection_deadline=None, withheld_reason_out=None,
    ):
        calls["quota"].append(cache_conn)
        # #973 A2-4: a dashboard read is a presentation read; FR1 (I11 b):
        # it asks why it was withheld.
        assert withhold_during_recovery is True
        assert withheld_reason_out == []
        assert source_root_keys
        assert captured_at_or_after == NOW - dt.timedelta(days=35)
        assert active_at == NOW
        assert max_rows == source_module.DASHBOARD_QUOTA_OBSERVATION_LIMIT
        assert physical_signatures is None
        # #888 S2 item 3: the same one read also dates its next change.
        assert selection_deadline is not None
        return observations

    def projects_from_context(
        start, end, *, speed, sync, group="git-root", cache_conn=None,
        inventory=None, project_resolver_cache=None, root_scope=None,
    ):
        # §4.3: the build hands the reader its ONE inventory.
        assert inventory is not None
        assert root_scope is None
        assert start == START
        assert end == NOW + dt.timedelta(microseconds=1)
        assert speed == "auto"
        assert sync is False
        calls["projects"].append(cache_conn)
        return ()

    monkeypatch.setattr(source_module, "load_codex_quota_observations", quota_from_context)
    monkeypatch.setattr(source_module, "load_qualified_codex_entries", projects_from_context)

    assert not hasattr(source_module, "iter_codex_entries")
    try:
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache,
                stats_conn=stats,
                range_start=START,
                now_utc=NOW,
                display_tz_name="UTC",
            ),
            data_version="context-v1",
        )

        assert state.source == "codex"
        assert calls == {"quota": [cache], "projects": [cache]}
    finally:
        cache.close()
        stats.close()


def test_codex_source_builder_never_opens_an_independent_cache_connection(
    tmp_path, monkeypatch,
):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    quota_module = sys.modules["_cctally_quota"]
    source_module = sys.modules["_cctally_dashboard_sources"]

    def forbidden_open(*_args, **_kwargs):
        raise AssertionError("source builder must use DashboardReadContext.cache_conn")

    monkeypatch.setattr(quota_module, "_cache_connection", forbidden_open)
    monkeypatch.setitem(ns, "open_cache_db", forbidden_open)
    try:
        _install_active_native_cycle(
            monkeypatch, source_module, reset=NOW + dt.timedelta(days=2), root=_cache_root_key(cache),
        )
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache,
                stats_conn=stats,
                range_start=START,
                now_utc=NOW,
                display_tz_name="UTC",
            ),
            data_version="context-v1",
        )

        assert state.availability == "ok"
        assert cache.execute("SELECT COUNT(*) FROM codex_session_entries").fetchone()[0] > 0
    finally:
        cache.close()
        stats.close()


def test_empty_codex_read_model_is_available_empty_data_not_unavailable(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache,
                stats_conn=stats,
                range_start=START,
                now_utc=NOW,
                display_tz_name="UTC",
                week_start_idx=0,
            ),
            data_version="empty-v1",
        )

        assert state.availability == "empty"
        assert state.freshness == "fresh"
        assert state.data is not None
        assert state.capabilities["hero"].status == "supported"
        assert state.data["hero"]["cycle"] is None
        assert state.data["hero"]["total_tokens"] == 0
        assert state.data["sessions"]["rows"] == ()
        assert state.data["periods"]["daily"]["rows"] == ()
    finally:
        cache.close()
        stats.close()


def test_codex_projection_coherence_requires_each_active_root_state(tmp_path, monkeypatch):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    try:
        context = DashboardReadContext(
            cache_conn=cache,
            stats_conn=stats,
            range_start=START,
            now_utc=NOW,
            display_tz_name="UTC",
        )

        coherence = codex_projection_coherence(context)

        assert coherence.coherent is True, coherence.reason
    finally:
        cache.close()
        stats.close()


def test_codex_projection_incoherence_is_scoped_to_the_current_hero_generation(
    tmp_path, monkeypatch,
):
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        stats.execute("UPDATE quota_projection_state SET physical_signature='not-the-cache'")
        _install_active_native_cycle(
            monkeypatch,
            source_module,
            reset=NOW + dt.timedelta(days=2),
            root=_cache_root_key(cache),
        )
        context = DashboardReadContext(
            cache_conn=cache,
            stats_conn=stats,
            range_start=START,
            now_utc=NOW,
            display_tz_name="UTC",
        )

        state = source_module.build_codex_source_state(context, data_version="codex-v1")

        assert state.availability == "partial"
        assert state.freshness == "fresh"
        assert state.capabilities["hero"].status == "unavailable"
        assert state.capabilities["hero"].semantics == "projection-incoherent"
        assert state.data["hero"]["cycle"] is None
        assert state.data["hero"]["total_tokens"] is None
        assert any(
            warning.code == "codex_projection_incoherent" and warning.domain == "hero"
            for warning in state.warnings
        )
        assert state.data["periods"]["daily"]["rows"]
        assert state.data["sessions"]["rows"]
        assert state.data["quota"]["histories"]
        assert "root" not in repr(state.data["hero"])
    finally:
        cache.close()
        stats.close()


# =========================================================================
# #350 — the tick honors the decision deadline (spec §3.3, §5.4).
#
# A clock-only fix survives exactly one tick: `_tui_source_bundle_can_idle`
# requires `availability in ("ok","empty")` AND `freshness == "fresh"`, so any
# degraded result forces the full source-bundle path — which then re-nulls
# through the build-time site. And `reuse_coherent_source_state` returns the
# EXACT prior object for a coherent provider, bypassing the clock entirely
# (§2.5). Both holes are closed here: a passed deadline forces an authoritative
# rebuild, and every path is clocked before `compose_all_state`.
# =========================================================================

_TICK_CONFIG = {"collector": {"week_start": "sunday"}}


def _install_observations(monkeypatch, source_module, observations):
    monkeypatch.setattr(
        source_module, "load_codex_quota_observations", lambda **_kwargs: observations,
    )


def _build_tick_bundle(tui, stats, *, now_utc, prior_bundle=None, raw_config=None):
    return tui._tui_build_source_bundle(
        claude_input_identity=tui._tui_read_claude_input_identity(stats),
        stats_conn=stats,
        now_utc=now_utc,
        display_tz_name="UTC",
        codex_ingest_contended=False,
        claude_cost_usd=0.0,
        claude_total_tokens=0,
        # Resolved through the production helper rather than as a raw
        # `now - 30 days`. Every production producer of this bound floors it to
        # display-day midnight, and the resolved start is folded into each
        # provider's version material at the exact granularity
        # `compose_all_aggregates` compares it (#556 S2 §3.6). A bound that
        # moved by thirty minutes between two ticks would therefore rebuild
        # every provider on every tick, which is the opposite of the reuse
        # these tests assert.
        common_range_start=tui._tui_common_source_range_start(
            (), now_utc=now_utc, display_tz=dt.timezone.utc,
        ),
        prior_bundle=prior_bundle,
        raw_config=_TICK_CONFIG if raw_config is None else raw_config,
    )


def test_a_passed_deadline_forces_an_authoritative_codex_rebuild(tmp_path, monkeypatch):
    """A fresh cycle that goes stale while idle acquires the marker at the
    crossing. Without the deadline, `reuse_coherent_source_state` would hand back
    the EXACT prior object and the hero would never learn its evidence aged."""
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    tui = ns["_cctally_tui"]
    reset = NOW + dt.timedelta(days=2)
    captured_at = NOW - dt.timedelta(minutes=10)
    try:
        _copy_accounting_row_at(
            cache, timestamp=NOW - dt.timedelta(days=1),
            source_path="/private/350-tick-deadline.jsonl",
        )
        _install_observations(monkeypatch, source_module, (
            _quota_observation(
                root=_cache_root_key(cache), window_minutes=10_080,
                resets_at=reset, captured_at=captured_at,
            ),
            _quota_observation(
                root=_cache_root_key(cache), window_minutes=300,
                resets_at=NOW + dt.timedelta(hours=4), captured_at=captured_at,
                logical_limit_key="five-hour-limit", line_offset=2,
            ),
        ))
        initial_bundle = _build_tick_bundle(tui, stats, now_utc=NOW)
        initial = initial_bundle.sources["codex"]
        assert initial.capabilities["hero"].status == "supported"
        assert "cycle_freshness" not in initial.data["hero"]
        assert dict(initial.domain_freshness) == {
            "hero": "fresh",
            "quota": "fresh",
            "sessions": "fresh",
        }
        assert initial.clock_data["codex_next_decision_at"] == (
            captured_at + dt.timedelta(seconds=3601)
        )

        # Before the deadline: the coherent prior is reused verbatim (only the
        # clock's time-derived fields move), so no marker yet.
        #
        # The guard is what makes this half of the test discriminating. Every
        # assertion below (`data_version`, absent marker, equal `cost_usd`) also
        # holds under a REBUILD, so without it the test would still pass if the
        # deadline check regressed into rebuilding on every tick — which is
        # precisely the per-tick rebuild storm AC5 forbids.
        with monkeypatch.context() as no_rebuild:
            no_rebuild.setattr(
                tui, "build_codex_source_state",
                lambda *_a, **_k: pytest.fail(
                    "a pre-deadline tick must reuse the prior state, not rebuild"
                ),
            )
            before_bundle = _build_tick_bundle(
                tui, stats, now_utc=NOW + dt.timedelta(minutes=30),
                prior_bundle=initial_bundle,
            )
        before = before_bundle.sources["codex"]
        assert before.data_version == initial.data_version
        assert "cycle_freshness" not in before.data["hero"]
        assert before.data["hero"]["cost_usd"] == initial.data["hero"]["cost_usd"]
        assert before.freshness == "fresh"
        assert dict(before.domain_freshness) == {
            "hero": "fresh",
            "quota": "stale",
            "sessions": "fresh",
        }
        assert before_bundle.sources["all"].data["combined"] is not None
        assert before_bundle.sources["all"].warnings == ()
        # All aggregates both providers with `all(... == "fresh")`. This
        # fixture seeds no Claude `weekly_usage_snapshots`, so no subscription
        # week resolves and Claude's accounting axis is stale — All's follows.
        assert dict(before_bundle.sources["all"].domain_freshness) == {
            "hero": "stale",
            "quota": "stale",
            "sessions": "fresh",
        }
        envelope_module = importlib.import_module("_cctally_dashboard_envelope")
        before_envelope = envelope_module._source_bundle_to_envelope(before_bundle)
        before_wire = before_envelope["sources"]["codex"]
        assert before_wire["freshness"] == "fresh"
        assert before_wire["domain_freshness"] == {
            "hero": "fresh",
            "quota": "stale",
            "sessions": "fresh",
        }
        assert "clock_data" not in before_wire
        assert before_envelope["sources"]["all"]["data"]["combined"] is not None
        assert set(
            before_envelope["sources"]["all"]["data"]["providers"]
        ) == {"claude", "codex"}

        # After the deadline: an authoritative rebuild stamps the marker while
        # every backward-looking actual survives.
        after_bundle = _build_tick_bundle(
            tui, stats, now_utc=NOW + dt.timedelta(hours=2),
            prior_bundle=initial_bundle,
        )
        after = after_bundle.sources["codex"]
        assert after.data["hero"]["cycle_freshness"] == "stale"
        assert after.data["hero"]["cost_usd"] == initial.data["hero"]["cost_usd"]
        assert after.data["hero"]["cycle"] == initial.data["hero"]["cycle"]
        assert after.capabilities["hero"].status == "supported"
        assert after.availability == "ok"
        assert after.freshness == "fresh"
        # #556 S1 §4.1: the boundary is stale-but-still-FUTURE, so it stays
        # RESOLVED and the accounting axis stays fresh. The observation age is
        # reported by `quota` and by the hero-local `cycle_freshness` above.
        assert dict(after.domain_freshness) == {
            "hero": "fresh",
            "quota": "stale",
            "sessions": "fresh",
        }

        # #359 published the actuals and marked them with an All-local
        # `combined_totals_stale` warning. #556 S1 §4.2 RETIRES that warning:
        # the counters are backward-looking accounting that a stale percent
        # clock does not invalidate, and the marker was gated on two clocks
        # forty times apart so it was on nearly always. The actuals still
        # publish; nothing qualifies them.
        all_after = after_bundle.sources["all"]
        assert all_after.data["combined"] is not None
        assert [warning.code for warning in all_after.warnings] == []
        # This fixture seeds no Claude accounting, so the only qualification is
        # that empty leg — nothing about the stale Codex boundary.
        assert [q["code"] for q in all_after.data["combined"]["qualifications"]] == [
            "provider_empty",
        ]
        assert all_after.data["combined"]["qualifications"][0]["provider"] == "claude"
        assert (all_after.availability, all_after.freshness) == ("ok", "fresh")
        # Claude has no resolvable week in this fixture, so All's aggregate
        # accounting axis is stale even though Codex's is fresh.
        assert dict(all_after.domain_freshness) == {
            "hero": "stale",
            "quota": "stale",
            "sessions": "fresh",
        }
        after_envelope = envelope_module._source_bundle_to_envelope(after_bundle)
        assert after_envelope["sources"]["codex"]["freshness"] == "fresh"
        assert after_envelope["sources"]["codex"]["domain_freshness"] == {
            "hero": "fresh",
            "quota": "stale",
            "sessions": "fresh",
        }
        assert after_envelope["sources"]["all"]["data"]["combined"] is not None
        assert set(
            after_envelope["sources"]["all"]["data"]["providers"]
        ) == {"claude", "codex"}
    finally:
        cache.close()
        stats.close()


def test_reused_codex_state_is_clocked_before_all_composition(tmp_path, monkeypatch):
    """Spec §2.5's hole: `reuse_coherent_source_state` returns the EXACT prior
    object when `_coherent_provider` holds, so without unconditional clocking an
    expired cycle would be carried forward with no re-check at all."""
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    tui = ns["_cctally_tui"]
    reset = NOW + dt.timedelta(minutes=10)
    try:
        _copy_accounting_row_at(
            cache, timestamp=NOW - dt.timedelta(days=1),
            source_path="/private/350-tick-reuse.jsonl",
        )
        _install_observations(monkeypatch, source_module, (
            _quota_observation(
                root=_cache_root_key(cache), window_minutes=10_080,
                resets_at=reset, captured_at=NOW - dt.timedelta(minutes=10),
            ),
        ))
        initial_bundle = _build_tick_bundle(tui, stats, now_utc=NOW)
        initial = initial_bundle.sources["codex"]
        assert initial.capabilities["hero"].status == "supported"

        # Strip the deadline so ONLY the reuse path can be under test — this is
        # the shape any state without a recorded deadline presents. The #857
        # quota-dependency stamp and accounting provenance token stay: a
        # generation without them names no validated inputs, so exact-version
        # reuse refuses it.
        no_deadline = dataclasses.replace(
            initial, clock_data={
                "codex_budget_cost_events": (),
                "codex_quota_dependency": (
                    initial.clock_data["codex_quota_dependency"]),
                "codex_accounting_provenance": (
                    initial.clock_data["codex_accounting_provenance"]),
            },
        )
        prior_claude = initial_bundle.sources["claude"]
        prior_bundle = tui.SourceDashboardBundle(
            source_schema_version=SOURCE_SCHEMA_VERSION,
            default_source="claude",
            source_order=("claude", "codex", "all"),
            sources={
                "claude": prior_claude,
                "codex": no_deadline,
                "all": tui.compose_all_state(prior_claude, no_deadline),
            },
        )
        monkeypatch.setattr(
            tui, "build_codex_source_state",
            lambda *_a, **_k: pytest.fail("the reuse path must not rebuild here"),
        )

        rebuilt = _build_tick_bundle(
            tui, stats, now_utc=NOW + dt.timedelta(minutes=20),
            prior_bundle=prior_bundle,
        ).sources["codex"]

        assert rebuilt.data["hero"]["cost_usd"] is None
        assert rebuilt.data["hero"]["cycle"] is None
        assert rebuilt.capabilities["hero"].status == "unavailable"
        assert rebuilt.availability == "partial"
        assert any(
            warning.code == "codex_cycle_unavailable" for warning in rebuilt.warnings
        )
    finally:
        cache.close()
        stats.close()


def test_a_baseline_switch_is_picked_up_at_its_deadline(tmp_path, monkeypatch):
    """Spec §2.2: a future-dated capture becomes baseline-eligible purely because
    time passed, switching the selected reset on IDENTICAL frozen evidence."""
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    tui = ns["_cctally_tui"]
    first_reset = NOW + dt.timedelta(days=2)
    second_reset = NOW + dt.timedelta(days=5)
    # Within the 300s clock-skew tolerance, so freshness is "fresh", not "future".
    future_capture = NOW + dt.timedelta(seconds=200)
    try:
        root_key = _cache_root_key(cache)
        _install_observations(monkeypatch, source_module, (
            _quota_observation(
                root=root_key, window_minutes=10_080, resets_at=first_reset,
                captured_at=NOW - dt.timedelta(minutes=10), used_percent=25.0,
            ),
            _quota_observation(
                root=root_key, window_minutes=10_080, resets_at=second_reset,
                captured_at=future_capture, used_percent=30.0, line_offset=2,
            ),
        ))
        initial_bundle = _build_tick_bundle(tui, stats, now_utc=NOW)
        initial = initial_bundle.sources["codex"]
        assert initial.data["hero"]["cycle"]["resets_at"] == first_reset.isoformat()
        assert initial.clock_data["codex_next_decision_at"] == future_capture

        switched = _build_tick_bundle(
            tui, stats, now_utc=NOW + dt.timedelta(seconds=250),
            prior_bundle=initial_bundle,
        ).sources["codex"]

        assert switched.data["hero"]["cycle"]["resets_at"] == second_reset.isoformat()
        assert switched.capabilities["hero"].status == "supported"
    finally:
        cache.close()
        stats.close()


def test_drift_to_two_stale_boundaries_resolves_conflicting(tmp_path, monkeypatch):
    """Spec §2.2's counterexample: one fresh plus one stale boundary resolves
    FRESH now and `conflicting` an hour later on the very same rows."""
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    tui = ns["_cctally_tui"]
    fresh_reset = NOW + dt.timedelta(days=2)
    captured_at = NOW - dt.timedelta(minutes=10)
    try:
        _install_observations(monkeypatch, source_module, (
            _quota_observation(
                root="root-a", window_minutes=10_080, resets_at=fresh_reset,
                captured_at=captured_at, logical_limit_key="limit-a",
            ),
            _quota_observation(
                root="root-b", window_minutes=10_080,
                resets_at=NOW + dt.timedelta(days=5),
                captured_at=NOW - dt.timedelta(hours=2), logical_limit_key="limit-b",
            ),
        ))
        initial_bundle = _build_tick_bundle(tui, stats, now_utc=NOW)
        initial = initial_bundle.sources["codex"]
        assert initial.data["hero"]["cycle"]["resets_at"] == fresh_reset.isoformat()
        assert initial.clock_data["codex_next_decision_at"] == (
            captured_at + dt.timedelta(seconds=3601)
        )

        drifted = _build_tick_bundle(
            tui, stats, now_utc=NOW + dt.timedelta(hours=1),
            prior_bundle=initial_bundle,
        ).sources["codex"]

        assert drifted.data["hero"]["cycle"] is None
        assert drifted.data["hero"]["cost_usd"] is None
        assert drifted.capabilities["hero"].status == "unavailable"
        assert drifted.availability == "partial"
    finally:
        cache.close()
        stats.close()


def test_account_a_expiry_repins_the_hero_to_a_live_sibling(tmp_path, monkeypatch):
    """#341 at-least-one-live-cycle behavior across the crossing: when the
    selected account's cycle expires, a rebuilt dashboard re-pins to the live
    sibling — so an idle one must too, or the two disagree."""
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    tui = ns["_cctally_tui"]
    a_reset = NOW + dt.timedelta(minutes=30)
    b_reset = NOW + dt.timedelta(days=3)
    try:
        _install_observations(monkeypatch, source_module, (
            _quota_observation(
                root="root-a", window_minutes=10_080, resets_at=a_reset,
                captured_at=NOW - dt.timedelta(minutes=10),
                logical_limit_key="limit-a", account_key="acct-a",
            ),
            _quota_observation(
                root="root-b", window_minutes=10_080, resets_at=b_reset,
                captured_at=NOW - dt.timedelta(minutes=10),
                logical_limit_key="limit-b", account_key="acct-b",
            ),
        ))
        initial_bundle = _build_tick_bundle(tui, stats, now_utc=NOW)
        initial = initial_bundle.sources["codex"]
        # Two distinct live cycles resolve; the aggregate hero pins the first.
        assert initial.data["hero"]["cycle"]["resets_at"] == a_reset.isoformat()
        assert initial.clock_data["codex_next_decision_at"] == a_reset
        assert len(
            source_module._resolve_codex_weekly_cycle(
                source_module.load_codex_quota_observations(), NOW,
            )
        ) == 2

        # Both survive idle ticks before the crossing.
        idle = _build_tick_bundle(
            tui, stats, now_utc=NOW + dt.timedelta(minutes=10),
            prior_bundle=initial_bundle,
        ).sources["codex"]
        assert idle.data["hero"]["cycle"]["resets_at"] == a_reset.isoformat()
        assert idle.capabilities["hero"].status == "supported"

        repinned = _build_tick_bundle(
            tui, stats, now_utc=NOW + dt.timedelta(minutes=40),
            prior_bundle=initial_bundle,
        ).sources["codex"]

        assert repinned.data["hero"]["cycle"]["resets_at"] == b_reset.isoformat()
        assert repinned.capabilities["hero"].status == "supported"
        assert repinned.availability == "ok"
        # Undecorated (<=1 REAL registered account): no per-account wire appears.
        assert "accounts" not in repinned.data
        assert "cycles" not in repinned.data["hero"]
    finally:
        cache.close()
        stats.close()


# =========================================================================
# #429 — one quota identity resolves to one `captured_at`, one `freshness`
# and one `stale_after_seconds` everywhere in a single envelope.
# =========================================================================

_429_NOW = dt.datetime(2026, 4, 24, 13, 0, tzinfo=UTC)


def _quota_observations_with_repeated_value(
    now: dt.datetime = _429_NOW,
    *,
    root: str = "429-root",
    logical_limit_key: str = "429-limit",
    account_key: str | None = None,
) -> tuple[QuotaObservation, ...]:
    """One weekly identity whose newest PHYSICAL capture repeats the value.

    `build_history` collapses consecutive equal `logical_value_tuple`
    observations, so the retained INTERPRETED baseline is the first capture
    while `quota_freshness` reads the last PHYSICAL one — the exact idle case
    where the build's `baseline.captured_at` and the row's own evidence
    timestamp disagree. Three captures: a distinct earlier value so the block
    has a real interpreted run, then a repeated value across two captures.
    """
    reset = now + dt.timedelta(days=3)
    return (
        _quota_observation(
            root=root, window_minutes=10_080, resets_at=reset,
            captured_at=now - dt.timedelta(minutes=50),
            logical_limit_key=logical_limit_key, used_percent=9.0,
            line_offset=1, account_key=account_key,
        ),
        _quota_observation(
            root=root, window_minutes=10_080, resets_at=reset,
            captured_at=now - dt.timedelta(minutes=40),
            logical_limit_key=logical_limit_key, used_percent=12.0,
            line_offset=2, account_key=account_key,
        ),
        _quota_observation(
            root=root, window_minutes=10_080, resets_at=reset,
            captured_at=now - dt.timedelta(minutes=5),
            logical_limit_key=logical_limit_key, used_percent=12.0,
            line_offset=3, account_key=account_key,
        ),
    )


def test_forecast_baseline_matches_build_baseline():
    """#429: the shared active-row helper reads forecast.current_percent, which
    re-derives its baseline from physical observations. If that ever diverged
    from the build's own select_baseline, active rows would change value
    silently — not just their timestamp."""
    from _lib_quota import build_history, forecast_quota, select_baseline

    now = _429_NOW
    observations = _quota_observations_with_repeated_value(now)
    histories = build_history(observations)
    assert len(histories) == 1
    history = histories[0]
    baseline = select_baseline(history.observations, now)
    forecast = forecast_quota(history.physical_observations, now)
    assert baseline is not None
    assert forecast.current_percent == baseline.used_percent
    assert forecast.resets_at == baseline.canonical_resets_at


def _build_codex_state_from(
    observations,
    *,
    now_utc,
    tmp_path,
    monkeypatch,
    data_version="429-v1",
):
    """Build a real Codex source state over exactly ``observations``.

    Uses the production builder rather than a hand-assembled state, because the
    #429 defect lives in the disagreement between that builder and the idle
    clock — a hand-built state would beg the question.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    source_module = sys.modules["_cctally_dashboard_sources"]
    monkeypatch.setattr(
        source_module, "load_codex_quota_observations",
        lambda **_kwargs: tuple(observations),
    )
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    try:
        return source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats,
                range_start=now_utc - dt.timedelta(days=30),
                now_utc=now_utc, display_tz_name="UTC", week_start_idx=0,
            ),
            data_version=data_version,
        )
    finally:
        cache.close()
        stats.close()


def test_clock_at_build_instant_is_a_noop(tmp_path, monkeypatch):
    """#429 §5.1: refresh_codex_source_clock claims same-instant identity
    (_cctally_tui.py:2799). It is false today — the build fills
    active[].captured_at from the interpreted baseline while the clock refills
    it from the latest physical observation."""
    from _lib_quota import build_history, quota_freshness, select_baseline

    now = _429_NOW
    # Precondition, asserted rather than assumed: repeated logical value, so the
    # newest PHYSICAL capture is newer than the newest INTERPRETED one.
    observations = _quota_observations_with_repeated_value(now)
    history = build_history(observations)[0]
    baseline = select_baseline(history.observations, now)
    freshness = quota_freshness(history.physical_observations, now)
    assert baseline.captured_at < freshness.captured_at, (
        "fixture does not exercise the defect: baseline and latest physical "
        "resolve to the same capture"
    )

    state = _build_codex_state_from(
        observations, now_utc=now, tmp_path=tmp_path, monkeypatch=monkeypatch,
    )
    clocked = refresh_codex_source_clock(state, now_utc=now)
    assert clocked == state


def _three_hundred_active_identities(
    now: dt.datetime = _429_NOW, *, count: int = 300, peak_on_discarded: bool = False,
) -> tuple[QuotaObservation, ...]:
    """``count`` live 5h identities, deliberately above ``SOURCE_HISTORY_LIMIT``.

    With ``peak_on_discarded`` the highest ``current_percent`` is placed on an
    identity the retention cap DISCARDS, so a summary scalar computed before the
    cap reports a percentage that appears nowhere in the published active set.
    """
    source_module = sys.modules["_cctally_dashboard_sources"]
    specs = []
    for index in range(count):
        root = f"429-root-{index:03d}"
        logical_limit_key = f"429-limit-{index:03d}"
        specs.append((
            source_module.dashboard_resource_key(
                "quota", "codex", root, logical_limit_key, "primary", 300,
            ),
            root,
            logical_limit_key,
        ))
    peak_index: int | None = None
    if peak_on_discarded:
        # Every identity is active, so the retention key ties on its first two
        # components and the cap keeps the SOURCE_HISTORY_LIMIT lowest keys.
        discarded = sorted(specs)[source_module.SOURCE_HISTORY_LIMIT:]
        assert discarded, "precondition: the fixture must exceed the cap"
        peak_index = next(
            index for index, spec in enumerate(specs) if spec[0] == discarded[0][0]
        )
    observations: list[QuotaObservation] = []
    for index, (_key, root, logical_limit_key) in enumerate(specs):
        used = 99.0 if index == peak_index else 10.0 + (index % 7)
        for offset, (minutes, percent) in enumerate(
            ((20, used - 1.0), (5, used)), start=1,
        ):
            observations.append(_quota_observation(
                root=root, window_minutes=300,
                resets_at=now + dt.timedelta(hours=4),
                captured_at=now - dt.timedelta(minutes=minutes),
                logical_limit_key=logical_limit_key, used_percent=percent,
                line_offset=offset,
            ))
    return tuple(observations)


def test_retained_active_rows_all_have_retained_histories(tmp_path, monkeypatch):
    """#429 §4.2: histories and active rows were capped independently and in
    different orders, so above SOURCE_HISTORY_LIMIT the clock — which sees only
    retained histories — could not reproduce the build."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    now = _429_NOW
    observations = _three_hundred_active_identities(now)
    state = _build_codex_state_from(
        observations, now_utc=now, tmp_path=tmp_path, monkeypatch=monkeypatch,
        data_version="429-retention-v1",
    )
    quota = state.data["quota"]
    history_keys = {str(row["key"]) for row in quota["histories"]}
    active_keys = [str(row["key"]) for row in quota["summary"]["active"]]

    assert active_keys, "precondition: the fixture publishes active rows"
    assert len(active_keys) <= source_module.SOURCE_HISTORY_LIMIT
    assert set(active_keys) <= history_keys

    clocked = refresh_codex_source_clock(state, now_utc=now)
    clocked_active = [
        str(row["key"]) for row in clocked.data["quota"]["summary"]["active"]
    ]
    assert clocked_active == active_keys      # membership AND order
    assert clocked == state


def test_summary_scalars_derive_from_retained_active_rows(tmp_path, monkeypatch):
    """#429 §4.2 step 6: latest_percent and freshness were computed pre-cap."""
    now = _429_NOW
    # Highest percentage sits on an identity that the cap discards.
    observations = _three_hundred_active_identities(now, peak_on_discarded=True)
    summary = _build_codex_state_from(
        observations, now_utc=now, tmp_path=tmp_path, monkeypatch=monkeypatch,
        data_version="429-retention-v2",
    ).data["quota"]["summary"]
    retained = summary["active"]
    assert summary["active_window_count"] == len(retained)
    assert summary["latest_percent"] == max(
        float(row["current_percent"]) for row in retained)
    assert summary["latest_percent"] != 99.0, (
        "the discarded identity's peak must not survive as a summary scalar")
    assert summary["freshness"] == "fresh"


def _build_codex_state_with_expiring_cycle_and_budget(
    tmp_path, monkeypatch, *, now_utc=NOW, data_version="429-composite-v1",
):
    """A state whose quota, hero cycle and budget all move on the same tick."""
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    config = {
        "collector": {"week_start": "sunday"},
        "budget": {
            "codex": {
                "amount_usd": 10.0,
                "period": "calendar-month",
                "alert_thresholds": [80, 100],
            },
        },
    }
    _install_weekly_only_cycle(
        monkeypatch, source_module,
        reset=now_utc + dt.timedelta(hours=1),
        root=_cache_root_key(cache),
        captured_at=now_utc - dt.timedelta(minutes=10),
    )
    try:
        return source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=now_utc, display_tz_name="UTC", week_start_idx=6,
                week_start_name="sunday",
                codex_budget=ns["_get_budget_config"](config)["codex"],
            ),
            data_version=data_version,
        )
    finally:
        cache.close()
        stats.close()


def test_hero_quota_tracks_the_clocked_top_level_summary(tmp_path, monkeypatch):
    """#429 §4.5: hero.quota and quota.summary are separate frozen mappings
    after publication; the clock replaced only one of them."""
    now = _429_NOW
    state = _build_codex_state_from(
        _quota_observations_with_repeated_value(now), now_utc=now,
        tmp_path=tmp_path, monkeypatch=monkeypatch, data_version="429-hero-v1",
    )
    assert state.data["hero"]["quota"]["freshness"] == "fresh", (
        "precondition: the build publishes a fresh summary to age")
    later = now + dt.timedelta(hours=2)
    clocked = refresh_codex_source_clock(state, now_utc=later)
    assert clocked.data["hero"]["quota"] == clocked.data["quota"]["summary"]
    assert clocked.data["hero"]["quota"]["freshness"] == "stale"


def test_one_tick_applies_quota_expiry_and_budget_together(tmp_path, monkeypatch):
    """#429 §4.5: three hero mutations compose on ONE hero copy; three
    independent copies would let the last write win."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    state = _build_codex_state_with_expiring_cycle_and_budget(tmp_path, monkeypatch)
    assert state.capabilities["hero"].status == "supported"
    assert isinstance(state.data["hero"]["cycle"], Mapping)
    assert state.data["hero"]["budget"] is not None

    later = NOW + dt.timedelta(hours=2)     # past freshness AND cycle reset
    clocked = refresh_codex_source_clock(state, now_utc=later)
    hero = clocked.data["hero"]
    assert hero["cycle"] is None                  # expiry cleared it
    assert hero["cost_usd"] is None
    assert hero["budget"] == clocked.data["budget"]["status"]   # budget applied
    assert hero["quota"] == clocked.data["quota"]["summary"]    # quota applied
    assert clocked.capabilities["hero"].status == "unavailable"
    assert any(w.code == "codex_cycle_unavailable" for w in clocked.warnings)
    # #849: the clock-expiry candidate never reaches the no-cause retry arm.
    # The same retained evidence records a decision deadline, and expiry makes
    # it true on the tick that publishes the partial state. The adapter therefore
    # forces a rebuild before `_tui_retain_refused_partial` can consult its
    # positive allowlist; no per-tick rebuild regression is introduced by the
    # `NO_STATED_CAUSE` branch.
    assert source_module.codex_decision_deadline_passed(clocked, later) is True
    assert clocked.warnings, "cycle expiry must not manufacture a no-cause partial"


# =========================================================================
# #556 S5 §3.3/§3.5 — the Claude budget status and its five dispositions.
#
# The client must be able to tell the five apart, because rendering
# "No budget set." to a user who has one set is a lie. The wire encodes them as:
#
#   provider_budget_unset   `budget.status` absent, no sibling  (byte-identical)
#   configured              `budget.status` published
#   account_budgets_only    `budget.not_configured.disposition`
#   period_unresolved       `budget.status_unavailable.code`
#   budget_compute_failed   `budget.status_unavailable.code`
# =========================================================================

_S5_BUDGET_NOW = dt.datetime(2026, 7, 20, 12, 0, tzinfo=UTC)


def _s5_claude_config(budget):
    config = {"collector": {"week_start": "sunday"}}
    if budget is not None:
        config["budget"] = budget
    return config


def _s5_seed_claude_spend(ns, cache, *, at, cost_model="claude-sonnet-4-20250514",
                          line_offset=1, input_tokens=200_000, output_tokens=40_000):
    """One priced Claude entry, so a configured budget has real spend."""
    import _fixture_builders as fb

    fb.seed_session_entry(
        cache,
        source_path="/private/556-s5-budget.jsonl",
        line_offset=line_offset,
        timestamp_utc=at.isoformat(),
        model=cost_model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )
    cache.commit()


def _s5_build_claude_budget_domain(tmp_path, monkeypatch, *, budget, seed_spend=True,
                                   now_utc=_S5_BUDGET_NOW, mutate=None):
    """Build one bundle under ``budget`` and return ``(claude_state, domain)``."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    tui = ns["_cctally_tui"]
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    try:
        if seed_spend:
            _s5_seed_claude_spend(ns, cache, at=now_utc - dt.timedelta(hours=3))
        if mutate is not None:
            mutate(ns, cache, stats)
        bundle = tui._tui_build_source_bundle(
            claude_input_identity=tui._tui_read_claude_input_identity(stats),
            stats_conn=stats,
            now_utc=now_utc,
            display_tz_name="UTC",
            codex_ingest_contended=False,
            claude_cost_usd=0.0,
            claude_total_tokens=0,
            # Derived from the zone NAME above, the way production does it, not
            # hard-coded to UTC beside it (Unit 2 review F2, remediation review
            # finding 8). Identical instants while that name is "UTC"; the point
            # is that the helper cannot drift into modelling a pairing no
            # install can have.
            common_range_start=tui._tui_common_source_range_start(
                (), now_utc=now_utc, display_tz=ZoneInfo("UTC"),
            ),
            raw_config=_s5_claude_config(budget),
        )
    finally:
        cache.close()
        stats.close()
    claude = bundle.sources["claude"]
    return claude, claude.data["budget"]


def _s5_build_bundle(ns, tui, *, budget, now_utc, prior_bundle=None,
                     seed=None, display_tz_name="UTC", projects_envelope=None,
                     common_range_start=None):
    """Build one source bundle under ``budget`` at ``now_utc``.

    ``common_range_start`` matters for any test that varies ``now_utc`` across
    two builds. Derived, it comes from `resolve_shared_range`'s empty-panel
    fallback `today_local - (n-1) days`, so it MOVES with `now_utc` and enters
    `claude_version` through `aggregate_scope_identity` at exact-instant
    granularity. Two builds either side of a midnight therefore differ on that
    fragment alone and the provider is rebuilt, which silently defeats a test
    trying to prove some OTHER fragment forced the rebuild. Pass one explicit
    value to both builds to hold it constant.

    ``projects_envelope`` matters for any test about REUSE. Without one the
    Claude aggregate fold fails, `aggregate_scope_failed` forces `claude = None`
    after the version check, and the provider is rebuilt on every tick — so a
    reuse-shaped test silently exercises the rebuild path instead.

    #556 S5 Unit 2 review F2 — the range start is derived from
    ``display_tz_name``, NOT hard-coded to UTC. Production resolves one
    ``ZoneInfo`` and passes it to both legs (`_tui_build_snapshot` sets
    `source_display_tz_name` from `_build_display_tz` and hands that same object
    to `_tui_common_source_range_start`), so a UTC range start beside a non-UTC
    zone name modelled an install that cannot exist — and a fixture in an
    impossible state can manufacture a RED that proves nothing.
    """
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    try:
        if seed is not None:
            seed(ns, cache)
        return tui._tui_build_source_bundle(
            claude_input_identity=tui._tui_read_claude_input_identity(stats),
            stats_conn=stats,
            now_utc=now_utc,
            display_tz_name=display_tz_name,
            codex_ingest_contended=False,
            claude_cost_usd=0.0,
            claude_total_tokens=0,
            common_range_start=(
                common_range_start
                if common_range_start is not None
                else tui._tui_common_source_range_start(
                    (), now_utc=now_utc, display_tz=ZoneInfo(display_tz_name),
                )
            ),
            prior_bundle=prior_bundle,
            projects_envelope=projects_envelope,
            raw_config=_s5_claude_config(budget),
        )
    finally:
        cache.close()
        stats.close()


def test_claude_budget_status_matches_the_budget_cli_value_for_value(
    tmp_path, monkeypatch,
):
    """#556 S5 Unit 1 review R1 — the Claude twin of the Codex parity pins.

    `bin/_cctally_record.py` documents the two projected-alert legs as
    "value-exact by construction" with `budget --json` precisely BECAUSE they
    call `_build_vendor_budget_inputs`. The dashboard's Claude status does not:
    it computes spend by a second independent path (`iter_shared_range_entries`
    plus `_calculate_entry_cost`), so "by construction" does not apply and
    nothing else asserts that the two agree.

    Two entries are seeded at deliberately different ages so `spent_usd` and
    `recent_24h_usd` are DIFFERENT numbers; equal ones would let the two fields
    be swapped and still pass.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    tui = ns["_cctally_tui"]
    budget = {"weekly_usd": 120.0, "period": "calendar-month",
              "alert_thresholds": [90, 100]}

    def _seed(inner_ns, cache):
        _s5_seed_claude_spend(
            inner_ns, cache, at=_S5_BUDGET_NOW - dt.timedelta(hours=3),
            line_offset=1,
        )
        _s5_seed_claude_spend(
            inner_ns, cache, at=_S5_BUDGET_NOW - dt.timedelta(days=5),
            line_offset=2, input_tokens=90_000, output_tokens=15_000,
        )

    bundle = _s5_build_bundle(
        ns, tui, budget=budget, now_utc=_S5_BUDGET_NOW, seed=_seed,
    )
    status = bundle.sources["claude"].data["budget"]["status"]

    expected_inputs = ns["_build_vendor_budget_inputs"](
        vendor="claude",
        period="calendar-month",
        target_usd=120.0,
        alert_thresholds=(90, 100),
        now_utc=_S5_BUDGET_NOW,
        config=_s5_claude_config(budget),
        tz=dt.timezone.utc,
        skip_sync=True,
    )
    expected = ns["compute_budget_status"](expected_inputs)

    assert expected_inputs.spent_usd > 0.0, (
        "precondition: the CLI path must see priced spend, or every equality "
        "below is 0 == 0")
    assert expected_inputs.recent_24h_usd < expected_inputs.spent_usd, (
        "precondition: the two windows must differ, or a swapped pair passes")

    assert status["spent_usd"] == pytest.approx(expected_inputs.spent_usd)
    assert status["recent_24h_usd"] == pytest.approx(
        expected_inputs.recent_24h_usd)
    assert status["budget_usd"] == pytest.approx(expected_inputs.target_usd)
    assert status["remaining_usd"] == pytest.approx(expected.remaining_usd)
    assert status["consumption_pct"] == pytest.approx(expected.consumption_pct)
    assert status["verdict"] == expected.verdict
    assert status["low_confidence"] == expected.low_confidence
    assert status["pace"]["daily_usd"] == pytest.approx(expected.daily_pace_usd)
    assert status["pace"]["projected_low_usd"] == pytest.approx(
        expected.projected_eow_low_usd)
    assert status["pace"]["projected_high_usd"] == pytest.approx(
        expected.projected_eow_high_usd)
    assert status["pace"]["week_avg_projection_usd"] == pytest.approx(
        expected.week_avg_projection_usd)
    assert status["window_start_at"] == _iso_z_or_offset(
        expected_inputs.week_start_at)
    assert status["window_end_at"] == _iso_z_or_offset(
        expected_inputs.week_end_at)


def _iso_z_or_offset(value):
    """The published spelling of a resolved bound, whichever form it takes."""
    return value.isoformat()


def test_claude_budget_cost_event_carrier_is_bounded_to_the_reclock_window(
    tmp_path, monkeypatch,
):
    """#556 S5 Unit 1 review R4 — the retained tuple is bounded.

    `_refresh_budget_status_clock` reads the retained events ONLY to recompute
    `recent_24h_usd` over ``[max(start_at, now - 24h), now)``, and ``now`` is
    monotonic, so every event older than ``build_now - 24h`` is provably
    unreadable for the life of the retained state. Retaining the whole budget
    window — up to 31 days of Claude `session_entries` — therefore buys nothing
    and makes every reclock tick walk the whole set.

    Total spend is summed at BUILD from the full set, so bounding the carrier
    loses no published figure. Both facts are asserted here.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    tui = ns["_cctally_tui"]

    def _seed(inner_ns, cache):
        _s5_seed_claude_spend(
            inner_ns, cache, at=_S5_BUDGET_NOW - dt.timedelta(hours=3),
            line_offset=1,
        )
        # Inside the calendar month, OUTSIDE the trailing-24h reclock window.
        _s5_seed_claude_spend(
            inner_ns, cache, at=_S5_BUDGET_NOW - dt.timedelta(days=5),
            line_offset=2, input_tokens=90_000, output_tokens=15_000,
        )

    bundle = _s5_build_bundle(
        ns, tui,
        budget={"weekly_usd": 120.0, "period": "calendar-month"},
        now_utc=_S5_BUDGET_NOW,
        seed=_seed,
    )
    claude = bundle.sources["claude"]
    status = claude.data["budget"]["status"]
    events = claude.clock_data["claude_budget_cost_events"]

    cutoff = _S5_BUDGET_NOW - dt.timedelta(hours=24)
    assert len(events) == 1, (
        "the carrier must hold only the events a later reclock can read")
    assert all(timestamp >= cutoff for timestamp, _cost in events)
    # Nothing is lost: the published total still covers BOTH entries.
    assert status["spent_usd"] > sum(cost for _ts, cost in events), (
        "precondition: the older entry must contribute real spend, or this "
        "test cannot tell a bounded carrier from a lost one")
    assert status["recent_24h_usd"] == pytest.approx(
        sum(cost for _ts, cost in events))


def test_claude_budget_window_boundary_invalidates_a_reused_generation(
    tmp_path, monkeypatch,
):
    """#556 S5 Unit 1 review R5, kept as a BOUNDARY PIN (Unit 2 review F2).

    `claude_version` carries `_tui_claude_period_identity`, which reads the
    SUBSCRIPTION-WEEK bounds and therefore tracks that period's boundary and no
    other, while `_refresh_claude_budget_clock` deliberately preserves
    `window_start_at` / `window_end_at` / `spent_usd`. This asserts that an idle
    generation crossing a CONFIGURED `calendar-month` boundary republishes the
    new period's window rather than the previous one.

    It is NOT a reproduction of a production defect, and the Unit 1 claim that
    it was is withdrawn. S2's aggregate-range fragment also moves at
    display-timezone midnight — `resolve_shared_range` floors to midnight in the
    resolved display zone and production passes one zone object to both legs —
    so on a real install both fragments move at the same instant. The original
    RED came from `_s5_build_bundle` hard-coding a UTC range start beside
    `display_tz_name="America/New_York"`, which production never constructs;
    that helper now derives its range start from `display_tz_name`.

    Two fixture details are load-bearing, and each defeats this test silently
    rather than loudly when omitted.

    A supplied `projects_envelope`: without one the Claude aggregate fold fails,
    `aggregate_scope_failed` rebuilds the provider on every tick, and the reuse
    branch is never reached at all.

    A pinned `common_range_start`: derived, it moves with `now_utc` and enters
    `claude_version` through `aggregate_scope_identity`, so the two builds would
    differ on THAT fragment and be rebuilt for a reason this test does not name
    — passing while proving nothing about the budget fragment. Holding it
    constant leaves the budget window as the only thing that can differ, which
    is what makes the version comparison below evidence (Unit 2 review F2,
    remediation review finding 1).
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    tui = ns["_cctally_tui"]
    budget = {"weekly_usd": 120.0, "period": "calendar-month"}
    tzname = "America/New_York"
    before = dt.datetime(2026, 8, 1, 1, 0, tzinfo=UTC)   # still July locally
    after = dt.datetime(2026, 8, 1, 5, 0, tzinfo=UTC)    # August locally
    pinned_range_start = tui._tui_common_source_range_start(
        (), now_utc=before, display_tz=ZoneInfo(tzname),
    )

    first = _s5_build_bundle(
        ns, tui, budget=budget, now_utc=before, display_tz_name=tzname,
        projects_envelope={}, common_range_start=pinned_range_start,
        seed=lambda inner_ns, cache: _s5_seed_claude_spend(
            inner_ns, cache, at=before - dt.timedelta(hours=3),
        ),
    )
    assert first.sources["claude"].data["budget"]["status"][
        "window_start_at"] == "2026-07-01T04:00:00+00:00", (
        "precondition: the FIRST build must resolve July's local window, or "
        "the boundary this test crosses was never on the near side")

    second = _s5_build_bundle(
        ns, tui, budget=budget, now_utc=after, display_tz_name=tzname,
        projects_envelope={}, prior_bundle=first,
        common_range_start=pinned_range_start,
    )
    status = second.sources["claude"].data["budget"]["status"]
    assert status["window_start_at"] == "2026-08-01T04:00:00+00:00", (
        "an idle install that crossed its CONFIGURED budget boundary "
        "republished the previous period's window "
        f"({first.sources['claude'].data_version!r} -> "
        f"{second.sources['claude'].data_version!r})")
    assert status["window_end_at"] == "2026-09-01T04:00:00+00:00"

    # The MECHANISM, not just the outcome: strip the budget fragment from both
    # versions and the remainders must be equal. That is what says the budget
    # window is the only reason these two generations differ — so this bundle
    # would have been REUSED without it, which is the failure being pinned.
    # Asserting the republished window alone cannot distinguish that from a
    # rebuild forced by some unrelated fragment.
    def _without_budget_fragment(version):
        head, sep, _tail = version.partition(":b")
        assert sep, f"expected a budget fragment in {version!r}"
        return head

    first_version = first.sources["claude"].data_version
    second_version = second.sources["claude"].data_version
    assert _without_budget_fragment(first_version) == _without_budget_fragment(
        second_version), (
        "something OTHER than the budget window differs between these two "
        f"generations, so this test is not pinning what it claims "
        f"({first_version!r} -> {second_version!r})")
    assert first_version != second_version


def test_claude_budget_version_is_unchanged_without_a_calendar_budget(
    tmp_path, monkeypatch,
):
    """The new version fragment is EMPTY for an unconfigured budget and for
    `subscription-week`, whose boundary `_tui_claude_period_identity` already
    tracks from the same bounds. So no install that had a stable version string
    before this session gets a different one."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    tui = ns["_cctally_tui"]
    now = dt.datetime(2026, 8, 1, 5, 0, tzinfo=UTC)
    for budget in (None, {"weekly_usd": 120.0, "period": "subscription-week"}):
        bundle = _s5_build_bundle(
            ns, tui, budget=budget, now_utc=now,
            display_tz_name="America/New_York", projects_envelope={},
        )
        assert ":b" not in bundle.sources["claude"].data_version, budget
    # ... and NON-VACUOUS: a calendar budget really does add one.
    calendar = _s5_build_bundle(
        ns, tui, budget={"weekly_usd": 120.0, "period": "calendar-month"},
        now_utc=now, display_tz_name="America/New_York", projects_envelope={},
    )
    assert ":b2026-09-01T04:00:00+00:00" in (
        calendar.sources["claude"].data_version)


def test_claude_budget_status_published_when_configured(tmp_path, monkeypatch):
    """A configured Claude budget publishes the same object Codex publishes."""
    claude, domain = _s5_build_claude_budget_domain(
        tmp_path, monkeypatch,
        budget={"weekly_usd": 120.0, "period": "calendar-month",
                "alert_thresholds": [90, 100]},
    )
    status = domain["status"]
    assert status["period"] == "calendar-month"
    assert status["budget_usd"] == 120.0
    assert status["spent_usd"] > 0.0, (
        "precondition: the seeded entry must price above zero, or this test "
        "cannot tell a published status from an empty one")
    assert status["verdict"] in {"ok", "warn", "over"}
    assert set(status["pace"]) == {
        "daily_usd", "projected_low_usd", "projected_high_usd",
        "week_avg_projection_usd",
    }
    assert tuple(status["alert_thresholds"]) == (90, 100)
    assert status["window_start_at"] == "2026-07-01T00:00:00+00:00"
    assert status["window_end_at"] == "2026-08-01T00:00:00+00:00"
    assert "status_unavailable" not in domain
    assert "not_configured" not in domain
    # The cost events that keep the status current are server-private.
    assert "claude_budget_cost_events" in claude.clock_data
    assert claude.clock_data["claude_budget_cost_events"], (
        "precondition: the carrier must actually carry the seeded event")
    _assert_no_cost_events_under_data(claude.data)


@pytest.mark.parametrize("period", ["calendar-month", "calendar-week"])
def test_claude_budget_capability_names_configured_period(
    tmp_path, monkeypatch, period,
):
    """#556 S5 §3.6. Claude advertised a CONSTANT `subscription-week` while
    Codex advertises `calendar-period`. Once the published status can carry
    `calendar-week` or `calendar-month`, the constant contradicts the very
    object beside it in the same envelope.

    Lives here rather than in `tests/test_dashboard_source_kernel.py` as the
    plan named: the record is written by `_tui_build_source_bundle`, which that
    module never calls — it constructs `SourceDashboardState` objects directly.
    """
    claude, _domain = _s5_build_claude_budget_domain(
        tmp_path, monkeypatch,
        budget={"weekly_usd": 120.0, "period": period},
    )
    assert claude.capabilities["budget"] == CapabilityRecord("supported", period)


def test_claude_budget_capability_stays_subscription_week_when_unconfigured(
    tmp_path, monkeypatch,
):
    """The default period is `subscription-week`, so an install with no budget
    configured advertises exactly what it advertised before this session."""
    claude, _domain = _s5_build_claude_budget_domain(
        tmp_path, monkeypatch, budget=None,
    )
    assert claude.capabilities["budget"] == CapabilityRecord(
        "supported", "subscription-week",
    )


def _assert_no_cost_events_under_data(node, path="data"):
    """#556 S5 §3.7: the cost-event carrier is never published."""
    if isinstance(node, Mapping):
        for key, value in node.items():
            assert "cost_events" not in str(key), (
                f"cost events reached the public wire at {path}.{key}")
            _assert_no_cost_events_under_data(value, f"{path}.{key}")
    elif isinstance(node, (list, tuple)):
        for index, value in enumerate(node):
            _assert_no_cost_events_under_data(value, f"{path}[{index}]")


def test_claude_budget_status_omitted_when_unset(tmp_path, monkeypatch):
    """`provider_budget_unset` is the ABSENCE of every budget-status key, so the
    normal payload stays byte-identical."""
    _claude, domain = _s5_build_claude_budget_domain(
        tmp_path, monkeypatch, budget=None,
    )
    assert "status" not in domain
    assert "status_unavailable" not in domain
    assert "not_configured" not in domain


def test_claude_budget_status_account_budgets_only_names_disposition(
    tmp_path, monkeypatch,
):
    """Per-account budgets with no vendor-wide amount is its OWN state. Rendering
    `No budget set.` here would be false."""
    _claude, domain = _s5_build_claude_budget_domain(
        tmp_path, monkeypatch,
        budget={"accounts": {"acct-one": 40.0, "acct-two": 60.0}},
    )
    assert "status" not in domain
    assert domain["not_configured"]["disposition"] == "account_budgets_only"
    assert "status_unavailable" not in domain


def test_claude_budget_status_period_unresolved_names_reason(tmp_path, monkeypatch):
    """A configured subscription-week budget with no usage snapshot cannot
    resolve a window. The CLI calls this `status: "no_data"`."""
    _claude, domain = _s5_build_claude_budget_domain(
        tmp_path, monkeypatch,
        budget={"weekly_usd": 120.0, "period": "subscription-week"},
    )
    assert "status" not in domain
    assert domain["status_unavailable"]["code"] == "period_unresolved"
    assert domain["status_unavailable"]["provider"] == "claude"
    assert domain["status_unavailable"]["message"]
    # #556 S5 §4.6 / Unit 2 review F5 — §4.6 requires the block to render "the
    # configured amount with the window named as unresolved", and it had no
    # amount to render. Both codes are reached ONLY from a configured budget,
    # so both carry what was configured.
    assert domain["status_unavailable"]["budget_usd"] == 120.0
    assert domain["status_unavailable"]["period"] == "subscription-week"


def test_claude_budget_compute_failure_degrades_locally_without_failing_provider(
    tmp_path, monkeypatch,
):
    """The important one. A budget error must degrade the budget domain and
    NOTHING else: today it escapes the Claude build, which has no catch of its
    own at all, and takes the whole bundle down."""
    def _explode(ns, _cache, _stats):
        def _boom(**_kwargs):
            raise RuntimeError("budget kernel exploded")
        monkeypatch.setitem(ns, "budget_status_payload", _boom)

    claude, domain = _s5_build_claude_budget_domain(
        tmp_path, monkeypatch,
        budget={"weekly_usd": 120.0, "period": "calendar-month"},
        mutate=_explode,
    )
    assert domain["status_unavailable"]["code"] == "budget_compute_failed"
    assert domain["status_unavailable"]["provider"] == "claude"
    # The configured amount and period survive the failure — `period` in
    # particular is resolved BEFORE the boundary so this payload can name it
    # even when the raise happened on the first statement inside the `try`.
    assert domain["status_unavailable"]["budget_usd"] == 120.0
    assert domain["status_unavailable"]["period"] == "calendar-month"
    assert "status" not in domain
    # The provider still has its data — this is a LOCAL degradation.
    assert claude.availability != "unavailable"
    assert claude.data is not None
    assert "hero" in claude.data
    assert not any(
        warning.code == "source_build_failed" for warning in claude.warnings
    )


# =========================================================================
# #556 S5 §3.7 — Claude is clocked after EVERY branch, not only pure idle.
# =========================================================================

_S5_RECLOCK_BUDGET = {"weekly_usd": 120.0, "period": "calendar-month"}


def _s5_reclock_env(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    tui = ns["_cctally_tui"]
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    _s5_seed_claude_spend(ns, cache, at=_S5_BUDGET_NOW - dt.timedelta(hours=3))
    return ns, tui, cache, stats


def _s5_build_reclock_bundle(tui, stats, *, now_utc, prior_bundle=None):
    return tui._tui_build_source_bundle(
        claude_input_identity=tui._tui_read_claude_input_identity(stats),
        stats_conn=stats,
        now_utc=now_utc,
        display_tz_name="UTC",
        codex_ingest_contended=False,
        claude_cost_usd=0.0,
        claude_total_tokens=0,
        common_range_start=tui._tui_common_source_range_start(
            (), now_utc=now_utc, display_tz=dt.timezone.utc,
        ),
        # An EMPTY envelope, not `None`. `None` means "the routable population
        # is unknown", which withholds the projects aggregate as a FAILED fold —
        # and `aggregate_scope_failed` then disqualifies the provider from
        # exact-version reuse on the next tick, so the reuse branch these tests
        # exist to reach would never be taken.
        projects_envelope={},
        prior_bundle=prior_bundle,
        raw_config=_s5_claude_config(_S5_RECLOCK_BUDGET),
    )


def test_claude_budget_reclocks_on_pure_idle_tick(tmp_path, monkeypatch):
    """`_refresh_claude_source_clock` is the pure-idle short circuit. Before S5
    it advanced only the two freshness axes, so a budget pace published at build
    time stayed frozen for the whole idle stretch."""
    ns, tui, cache, stats = _s5_reclock_env(tmp_path, monkeypatch)
    try:
        bundle = _s5_build_reclock_bundle(tui, stats, now_utc=_S5_BUDGET_NOW)
    finally:
        cache.close()
        stats.close()
    claude = bundle.sources["claude"]
    built = claude.data["budget"]["status"]
    assert built["pace"]["daily_usd"] > 0.0, (
        "precondition: a zero pace could not be observed to move")

    later = _S5_BUDGET_NOW + dt.timedelta(hours=6)
    clocked = tui._refresh_claude_source_clock(
        claude,
        current_week=SimpleNamespace(week_end_at=None, latest_snapshot_at=None),
        now_utc=later,
        raw_config=_s5_claude_config(_S5_RECLOCK_BUDGET),
    )
    reclocked = clocked.data["budget"]["status"]
    assert reclocked["pace"]["daily_usd"] != built["pace"]["daily_usd"]
    # The reclock advances presentation only: the window and the spend it
    # bounds are frozen evidence.
    assert reclocked["window_start_at"] == built["window_start_at"]
    assert reclocked["spent_usd"] == built["spent_usd"]
    assert clocked.data_version == claude.data_version


def test_claude_budget_stays_current_when_reused_during_a_codex_only_rebuild(
    tmp_path, monkeypatch,
):
    """The one the current code fails.

    Exact-version Claude reuse returns the PRIOR OBJECT unchanged, and after
    every build / reuse / degrade branch only Codex was clocked — with a comment
    saying Claude is deliberately untouched. So any tick another source forced
    left the Claude budget stale.
    """
    ns, tui, cache, stats = _s5_reclock_env(tmp_path, monkeypatch)
    try:
        first = _s5_build_reclock_bundle(tui, stats, now_utc=_S5_BUDGET_NOW)
        later = _S5_BUDGET_NOW + dt.timedelta(hours=6)
        second = _s5_build_reclock_bundle(
            tui, stats, now_utc=later, prior_bundle=first,
        )
    finally:
        cache.close()
        stats.close()

    before = first.sources["claude"]
    after = second.sources["claude"]
    assert after.data_version == before.data_version
    # The load-bearing precondition. Equal versions alone do NOT prove reuse:
    # a rebuild over unmoved evidence produces the same version string AND
    # recomputes the budget at the new `now`, so a test resting on the version
    # would pass without ever reaching the branch it exists to exercise. Reuse
    # hands back the PRIOR frozen objects, so an untouched sibling domain is
    # the same object; a rebuild constructs a new one.
    assert after.data["sessions"] is before.data["sessions"], (
        "precondition: this test must reach the REUSE branch")

    built = before.data["budget"]["status"]
    reused = after.data["budget"]["status"]
    assert reused["pace"]["daily_usd"] != built["pace"]["daily_usd"]
    assert reused["spent_usd"] == built["spent_usd"]
    # #583 S3 §4: composition no longer mirrors the provider data under All.
    # `after` IS the object `sources.claude` publishes, and the All mirror is
    # the null stub — asserted here so this leg cannot go silently vacuous.
    assert second.sources["claude"].data["budget"]["status"] == reused
    assert second.sources["all"].data["providers"] == {
        "claude": None, "codex": None,
    }


# -------------------------------------------------------------------------
# #429 §5.6 — the non-regression oracle. Regenerated goldens accept whatever
# bytes they are given, and no single run can execute both the pre- and
# post-change code, so the comparison is against a COMMITTED pre-change
# artifact captured with `bin/` reverted to the branch point.
# -------------------------------------------------------------------------

# Lives under `tests/golden/`, NOT beside the dashboard harness fixtures: that
# directory is rebuilt IN PLACE by `bin/build-dashboard-fixtures.py` during the
# shell pool, so a pytest reader of it would race the rebuild under the #296
# overlap (`tests/test_test_all_overlap_safety.py` enforces this).
_429_PRE_CHANGE_ENVELOPE = (
    REPO_ROOT / "tests" / "golden" / "429-pre-change-source-envelope.json"
)
ALLOWED_DELTAS = {
    "captured_at", "account_key", "source_schema_version",
}
# #443 S2 and #465 Codex cache-report vocabulary changes. These deltas are
# CODEX-ONLY: the authoritative percent key, retired alias, null inapplicable
# values, metadata, and row-observation fields. Claude remains pinned.
#
# Gated on the PATH, not the leaf name: `observed` and `anomaly_unevaluated`
# ALSO exist on the Claude cache report, so allowing them by bare name would
# blind this oracle to a Claude-side change anywhere the walk reaches it.
# Before #583 S3 that reach included `sources.all.data.providers.claude`, which
# `test_claude_source_state_is_unchanged` does NOT cover because it pins only
# `after["sources"]["claude"]`; the mirror is null now, so the physical entry
# is the only Claude subtree the walk visits and the path gate still matters
# for every leaf under it.
CODEX_SCOPED_DELTAS = {
    "cached_input_percent", "cache_hit_percent", "wasted_usd",
    "fourteen_day_efficiency_ratio", "not_applicable", "anomaly_predicates",
    "anomaly_unevaluated", "observed",
}


# #556 S1 — the v5 combined contract. FULLY-QUALIFIED paths, not bare leaf
# names, for the same reason `CODEX_SCOPED_DELTAS` is path-gated: `legs`,
# `qualifications` and `hero` are not names this oracle should stop watching
# everywhere. Each entry below is one intentional change:
#
#   * `combined.legs` — the required new field (spec §3.5), which is the one
#     place v5 deliberately supersedes normal-payload byte identity.
#   * `combined.qualifications` — this fixture seeds no Claude accounting, so
#     its leg is explicitly empty and says so.
#   * `domain_freshness.hero` on Claude and on All — repointed from
#     percent-observation age to current-cycle accounting resolvability
#     (spec §4.1). No Claude week resolves in this fixture, so the axis is
#     stale; All aggregates it.
#
# NOT listed, and deliberately: Claude's `hero.cost_usd` / `hero.total_tokens`
# changed MEANING in this session, but this oracle cannot witness it. Its
# capture path calls `_tui_build_source_bundle` with no `claude_data`, so the
# Claude hero comes from the synthetic fallback rather than a projected legacy
# envelope. The meaning change is covered by
# `tests/test_556_combined_headline.py` and by the `all-combined` golden.
S1_556_SCOPED_DELTAS = frozenset({
    "sources.all.data.combined.legs",
    "sources.all.data.combined.qualifications",
    "sources.all.domain_freshness.hero",
    "sources.claude.domain_freshness.hero",
})


# #556 S2 — the v6 aggregate contract (spec §3.5.1, §3.9). New REQUIRED fields
# appear on a v6 payload, which supersedes normal-payload byte identity for this
# version exactly as S1's `legs` object did for v5. The set is fully qualified,
# and each entry is a PREFIX because the additions are whole subtrees: an
# `aggregates` object with a range and two outcomes, and two rows-only provider
# siblings. Prefix matching is what keeps every leaf beneath them out of the
# oracle without also un-watching `rows`, `range` or `state` anywhere else.
#
# The two `sources.all.data.providers.claude.*` entries this set carried were
# REMOVED by #583 S3: the All provider mirror publishes null, so no delta can
# ever match them again and a prefix that matches nothing is a permanently
# vacuous widening of the oracle. The physical `sources.claude.*` twins below
# are the surviving — and now only — copies of those subtrees.
S2_556_SCOPED_DELTA_PREFIXES = (
    "sources.all.data.aggregates",
    "sources.claude.data.projects.aggregate",
    "sources.claude.data.periods.daily_aggregate",
)


# #556 S5 — the v8 budget contract (spec §3.6). Fully qualified, and each entry
# is a PREFIX because `status` is a whole subtree. Broad prefixes such as
# `budget` or `status` are FORBIDDEN: they would mask an unrelated change to the
# Codex budget domain or to any other object that happens to have a `status`.
#
#   * the Claude provider's own status. Before #583 S3 this was TWO paths,
#     because composition mirrored the same object under All and the oracle
#     walked both subtrees. The mirror publishes null now, so the second path
#     can never match and was removed rather than left asserting nothing.
#   * the Claude budget capability's `semantics`, which changed from the
#     constant `subscription-week` to the configured period.
#   * the bundle-level version field.
#
# `sources.claude.data.budget.status_unavailable` and `not_configured` are
# deliberately ABSENT from this set. The capture configures a real budget that
# resolves, so neither can appear; admitting them here would widen the oracle
# for states this artifact cannot reach.
S5_556_SCOPED_DELTA_PREFIXES = (
    "sources.claude.data.budget.status",
    "sources.claude.capabilities.budget.semantics",
    "source_schema_version",
)


# #583 S3 — the v10 wire. `sources.all.data.providers` stopped carrying the two
# provider data objects and publishes null for both. EXACT paths, not a prefix:
# `_deep_diff` reports a dict replaced by a scalar as ONE delta at the parent,
# so these two entries are the whole intentional change, and a prefix would
# additionally un-watch anything a later session put back underneath them.
S3_583_SCOPED_DELTAS = frozenset({
    "sources.all.data.providers.claude",
    "sources.all.data.providers.codex",
})


# #834 S2 (#828, #829) — the typed Codex metadata-health carrier. FULLY
# QUALIFIED for the same reason every set above is: `metadata_health` is a new
# key this oracle must keep watching everywhere ELSE it could appear, and
# admitting the bare leaf name would stop it seeing one inside `data`.
#
# All three provider entries are listed, and each is a different intentional
# change. Codex publishes the result its probe observed. Claude publishes null
# because it has no Codex conversation metadata, and the All source publishes
# null because metadata health is a provider fact and a composition is not a
# provider. Null is exactly what an older server's payload looks like, which is
# why the client normalizes an absent object to unknown rather than to healthy.
S2_834_SCOPED_DELTAS = frozenset({
    "sources.all.metadata_health",
    "sources.claude.metadata_health",
    "sources.codex.metadata_health",
})


def _is_s2_556_delta(path):
    return any(
        path == prefix or path.startswith(prefix + ".")
        or path.startswith(prefix + "[")
        for prefix in S2_556_SCOPED_DELTA_PREFIXES
    )


def _is_s5_556_delta(path):
    return any(
        path == prefix or path.startswith(prefix + ".")
        or path.startswith(prefix + "[")
        for prefix in S5_556_SCOPED_DELTA_PREFIXES
    )


def _is_allowed_delta(path):
    segments = path.split(".")
    if segments[-1] in ALLOWED_DELTAS:
        return True
    if path in S1_556_SCOPED_DELTAS or _is_s2_556_delta(path):
        return True
    if _is_s5_556_delta(path) or path in S3_583_SCOPED_DELTAS:
        return True
    if path in S2_834_SCOPED_DELTAS:
        return True
    return segments[-1] in CODEX_SCOPED_DELTAS and "codex" in segments
# NOT a wire semantic: `data_version` embeds `current_generation()`, a
# process-global counter that advances as other tests run, so the same envelope
# built twice in one pytest session carries two different tokens. It is a
# cache-invalidation key, never rendered, and is excluded from BOTH comparisons.
VOLATILE_FIELDS = {"data_version"}


def _capture_undecorated_codex_envelope(tmp_path, monkeypatch):
    """The full, undecorated source envelope over the #429 repeated-value fixture.

    The fixture must REPEAT a logical value, otherwise the interpreted baseline
    and the latest physical capture coincide and the artifact cannot witness the
    change at all.

    Deliberately does NOT sync the Codex corpus. Every Codex resource key is
    derived from `source_root_key`, which `_seeded_context` roots at the
    per-test `tmp_path` — so a corpus-backed capture re-salts every
    `quota:` / `session:` / `project:` key and its `data_version` on each run,
    and could never be committed as a stable oracle. The observations carry a
    literal root instead, which keeps every emitted key reproducible.
    """
    import json as _json

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    tui = sys.modules["_cctally_tui"]
    source_module = sys.modules["_cctally_dashboard_sources"]
    _install_observations(
        monkeypatch, source_module, _quota_observations_with_repeated_value(NOW),
    )
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    try:
        bundle = _build_tick_bundle(tui, stats, now_utc=NOW)
        envelope = importlib.import_module("_cctally_dashboard_envelope")._source_bundle_to_envelope(bundle)
        return _json.loads(_json.dumps(envelope, sort_keys=True, default=str))
    finally:
        cache.close()
        stats.close()


def _deep_diff(before, after, path=""):
    """Yield ``(path, old, new)`` for every leaf that differs."""
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            child = f"{path}.{key}" if path else str(key)
            if key not in before:
                yield (child, None, after[key])
            elif key not in after:
                yield (child, before[key], None)
            else:
                yield from _deep_diff(before[key], after[key], child)
    elif isinstance(before, list) and isinstance(after, list):
        for index in range(max(len(before), len(after))):
            child = f"{path}[{index}]"
            if index >= len(before):
                yield (child, None, after[index])
            elif index >= len(after):
                yield (child, before[index], None)
            else:
                yield from _deep_diff(before[index], after[index], child)
    elif before != after:
        yield (path, before, after)


def test_undecorated_envelope_changes_only_in_allowed_fields(tmp_path, monkeypatch):
    """#429 §5.6: goldens accept whatever bytes they are given. This compares
    against a committed PRE-change artifact and allows exactly three fields."""
    import json as _json

    before = _json.loads(_429_PRE_CHANGE_ENVELOPE.read_text())
    after = _capture_undecorated_codex_envelope(tmp_path, monkeypatch)
    diffs = [
        (path, old, new) for path, old, new in _deep_diff(before, after)
        if path.split(".")[-1] not in VOLATILE_FIELDS
    ]
    unexpected = [
        (path, old, new) for path, old, new in diffs
        if not _is_allowed_delta(path)
    ]
    assert unexpected == [], f"unintended envelope changes: {unexpected}"
    assert any(p.endswith("captured_at") for p, _, _ in diffs), (
        "fixture does not exercise the change at all")
    assert not any(p.endswith("account_key") for p, _, _ in diffs), (
        "R8: an undecorated install must gain no account_key")


def test_claude_source_state_is_unchanged(tmp_path, monkeypatch):
    """#429 AC4: the Claude side must not move outside a stated change.

    This was raw equality, because #429 touched only Codex. #556 S1 repoints
    `domain_freshness.hero` on BOTH providers, so exactly one Claude delta is
    admitted — the fully-qualified path in `S1_556_SCOPED_DELTAS`. #834 S2 adds
    a second: every source state now publishes `metadata_health`, null on
    Claude because it has no Codex conversation metadata to describe.

    It deliberately does NOT reuse `_is_allowed_delta`. That predicate also
    admits the bare leaf names in `ALLOWED_DELTAS`, none of which #429 or #556
    intends on the Claude side, so reusing it would quietly widen this
    assertion from "one named path" to "one named path plus three leaf names
    anywhere in the Claude subtree".
    """
    import json as _json

    before = _json.loads(_429_PRE_CHANGE_ENVELOPE.read_text())
    after = _capture_undecorated_codex_envelope(tmp_path, monkeypatch)
    unexpected = _unexpected_claude_deltas(
        before["sources"]["claude"], after["sources"]["claude"],
    )
    assert unexpected == [], f"unintended Claude envelope changes: {unexpected}"


def _unexpected_claude_deltas(before_claude, after_claude):
    """Every Claude-subtree delta this oracle does not admit."""
    return [
        (path, old, new)
        for path, old, new in _deep_diff(
            before_claude, after_claude, "sources.claude",
        )
        if path.split(".")[-1] not in VOLATILE_FIELDS
        and path not in S1_556_SCOPED_DELTAS
        and path not in S2_834_SCOPED_DELTAS
        and not _is_s2_556_delta(path)
        and not _is_s5_556_delta(path)
    ]


def test_claude_delta_oracle_reports_an_injected_change():
    """The tightened predicate REJECTS something — passing does not show that.

    `test_claude_source_state_is_unchanged` gained `path not in
    S1_556_SCOPED_DELTAS` in this session and was verified only by continuing to
    pass, which a predicate that admitted everything would also do. This mutates
    the Claude subtree and asserts each mutation is reported, and separately
    that the one exempt path is NOT — so the exemption is shown to be exactly as
    wide as it claims.
    """
    import copy
    import json as _json

    before = _json.loads(_429_PRE_CHANGE_ENVELOPE.read_text())["sources"]["claude"]

    ordinary = copy.deepcopy(before)
    ordinary["availability"] = "__mutated__"
    assert _unexpected_claude_deltas(before, ordinary) == [
        ("sources.claude.availability", before["availability"], "__mutated__"),
    ]

    # A leaf whose BARE NAME sits in `ALLOWED_DELTAS`. This oracle deliberately
    # does not reuse `_is_allowed_delta`, so the leaf-name amnesty must not
    # reach the Claude subtree; without that property the assertion above would
    # be blind to any Claude change named `captured_at`.
    named = copy.deepcopy(before)
    named["data"]["hero"]["captured_at"] = "__mutated__"
    assert _unexpected_claude_deltas(before, named) == [
        ("sources.claude.data.hero.captured_at", None, "__mutated__"),
    ]

    # A leaf REMOVED, not changed: a field that disappears is a wire break too.
    removed = copy.deepcopy(before)
    del removed["freshness"]
    assert _unexpected_claude_deltas(before, removed) == [
        ("sources.claude.freshness", before["freshness"], None),
    ]

    # And the exempt path stays exempt, so the two assertions above are not
    # simply "any difference is reported".
    exempt = copy.deepcopy(before)
    exempt["domain_freshness"]["hero"] = "__mutated__"
    assert _unexpected_claude_deltas(before, exempt) == []


# #556 S5 §3.6 — the oracle prefixes must actually match something.


_S5_ORACLE_BUDGET_CONFIG = {
    "collector": {"week_start": "sunday"},
    "budget": {"weekly_usd": 150.0, "period": "calendar-month"},
}

# The prefix whose whole purpose is to admit a published budget status. The
# capability-detail and version prefixes are deliberately excluded: the
# capture's configured period is the DEFAULT, so the capability value does not
# move, and the version is a scalar the general check already admits by name.
# #583 S3 removed the `sources.all.data.providers.claude.budget.status` twin
# along with the mirror that carried it.
_S5_STATUS_PREFIXES = (
    "sources.claude.data.budget.status",
)


def _capture_envelope_with_a_claude_budget(tmp_path, monkeypatch):
    """The same capture path, with a budget the Claude provider can compute."""
    import json as _json

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    tui = ns["_cctally_tui"]
    source_module = sys.modules["_cctally_dashboard_sources"]
    _install_observations(
        monkeypatch, source_module, _quota_observations_with_repeated_value(NOW),
    )
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    try:
        bundle = _build_tick_bundle(
            tui, stats, now_utc=NOW, raw_config=_S5_ORACLE_BUDGET_CONFIG,
        )
        envelope = importlib.import_module("_cctally_dashboard_envelope")._source_bundle_to_envelope(bundle)
        return _json.loads(_json.dumps(envelope, sort_keys=True, default=str))
    finally:
        cache.close()
        stats.close()


def test_s5_delta_prefixes_are_non_vacuous(tmp_path, monkeypatch):
    """MANDATORY (spec §3.6, §6.7). The committed capture configures NO budget,
    so under it these prefixes admit nothing and would assert nothing at all —
    a permanently vacuous widening of the oracle that no failing run could
    reveal. This captures WITH a budget configured and requires each prefix to
    have real descendants."""
    import json as _json

    before = _json.loads(_429_PRE_CHANGE_ENVELOPE.read_text())
    after = _capture_envelope_with_a_claude_budget(tmp_path, monkeypatch)
    diffs = [
        (path, old, new) for path, old, new in _deep_diff(before, after)
        if path.split(".")[-1] not in VOLATILE_FIELDS
    ]
    for prefix in _S5_STATUS_PREFIXES:
        matched = [
            (path, old, new) for path, old, new in diffs
            if path == prefix or path.startswith(prefix + ".")
        ]
        assert matched, f"{prefix} matched no delta — the prefix asserts nothing"
        # A real status OBJECT, not just the container key appearing. A wholly
        # new subtree is reported by `_deep_diff` as one delta AT the prefix
        # carrying the whole object, so "has descendants" is the wrong shape of
        # check here; naming the fields is the right one.
        published = [
            new for path, old, new in matched
            if path == prefix and isinstance(new, dict)
        ]
        assert published, f"{prefix} matched no published status object"
        assert {"budget_usd", "verdict", "pace"} <= set(published[0]), (
            f"{prefix} matched something that is not a budget status")
        assert published[0]["budget_usd"] == 150.0
    # And the widening is exactly as wide as it claims: with a budget
    # configured, every delta is still an admitted one.
    unexpected = [
        (path, old, new) for path, old, new in diffs
        if not _is_allowed_delta(path)
    ]
    assert unexpected == [], f"unintended envelope changes: {unexpected}"


def test_s3_583_delta_set_admits_only_the_two_nulled_members():
    """#583 S3 §4. The set REJECTS something — admitting the mirror's parent or
    any descendant would un-watch a subtree the oracle still has to see."""
    assert _is_allowed_delta("sources.all.data.providers.claude")
    assert _is_allowed_delta("sources.all.data.providers.codex")
    assert not _is_allowed_delta("sources.all.data.providers")
    assert not _is_allowed_delta("sources.all.data.providers.claude.hero")
    assert not _is_allowed_delta("sources.claude.data.hero")


def test_s5_delta_predicate_reports_a_path_it_does_not_name():
    """The matcher REJECTS something — the test above passing does not show
    that, since a predicate admitting everything would also pass it."""
    assert _is_s5_556_delta("sources.claude.data.budget.status")
    assert _is_s5_556_delta("sources.claude.data.budget.status.verdict")
    assert _is_s5_556_delta("sources.claude.data.budget.status.pace.daily_usd")
    assert _is_s5_556_delta("sources.claude.capabilities.budget.semantics")
    assert _is_s5_556_delta("source_schema_version")
    # Neighbours that must NOT be admitted. A broad `budget` or `status` prefix
    # would swallow every one of these.
    assert not _is_s5_556_delta("sources.claude.data.budget.settings")
    assert not _is_s5_556_delta("sources.claude.data.budget.forecast.verdict")
    assert not _is_s5_556_delta("sources.codex.data.budget.status")
    # #583 S3 nulled the All provider mirror, so its budget status is no longer
    # an admitted path in EITHER direction. The Claude twin went with it.
    assert not _is_s5_556_delta("sources.all.data.providers.codex.budget.status")
    assert not _is_s5_556_delta("sources.all.data.providers.claude.budget.status")
    assert not _is_s5_556_delta("sources.claude.capabilities.budget.status")
    assert not _is_s5_556_delta("sources.claude.capabilities.quota.semantics")


# ── #769 S4 #782 — the ordering-dependent cache-report failure ───────────────
#
# `_codex_cache_report_wire`'s incremental path keeps three pieces of state per
# `cache_key`: the wrapped rows, a per-day `groups` index of cache entry ids,
# and the frozen day rows. A day is only re-frozen when it lands in
# `affected_days`, and an id is only removed from a day's group when it lands
# in `old_ids`. Replacing a row whose day MOVED updated neither for the
# previous day, so the id stayed filed under it. Re-freezing that day then fed
# `_aggregate_cache_by_day` two dates and it raised
# "one cache-report day produced multiple rows"; when the day was not
# re-frozen, the stale row was published under a day it no longer belonged to.
#
# The condition is reachable in one process because the memo's signature
# carries no store identity — it is
# `(semantic_signature, speed, window_days, display_tz_name)` under the
# literal key `("parent",)` — so two corpora that share a range start and a
# timezone share the state, and deterministic fixture builders reuse
# `cache_entry_id` values across them.

_CR_UTC = dt.timezone.utc
_CR_NOW = dt.datetime(2026, 7, 20, 12, 0, tzinfo=_CR_UTC)
_CR_DAY_ONE = dt.datetime(2026, 7, 18, 9, 0, tzinfo=_CR_UTC)
_CR_DAY_TWO = dt.datetime(2026, 7, 19, 9, 0, tzinfo=_CR_UTC)
_CR_SIGNATURE = ("codex-accounting-v1",
                 dt.datetime(2026, 7, 1, tzinfo=_CR_UTC), False)
_CR_KEY = ("parent",)


def _cache_report_entry(cache_entry_id, timestamp, *, source_path):
    return SimpleNamespace(
        timestamp=timestamp,
        source_root_key="root-a",
        source_path=source_path,
        conversation_key=f"v1.conv-{cache_entry_id}",
        project_label="corpus",
        model="gpt-5",
        input_tokens=100,
        cached_input_tokens=80,
        output_tokens=10,
        reasoning_output_tokens=2,
        total_tokens=110,
        cost_usd=0.01,
        cache_entry_id=cache_entry_id,
    )


@pytest.fixture
def cache_report_memo():
    """Own the module global for the case, in both directions.

    Leaving state behind would report this defect against whichever test ran
    next, and inheriting state from an earlier test would make the case's own
    warm build depend on collection order. The producer reads
    `sys.modules["cctally"]`, so the fixture loads it rather than relying on
    an earlier test in the same worker having done so (#888 S2: an xdist
    split that ran these cases first failed them with `KeyError: 'cctally'`).
    """
    load_script()
    source_module = sys.modules["_cctally_dashboard_sources"]
    source_module._CODEX_CACHE_REPORT_ROWS.clear()
    try:
        yield source_module
    finally:
        source_module._CODEX_CACHE_REPORT_ROWS.clear()


def _cache_report_call(source_module, entries, *, changed_new=()):
    return source_module._codex_cache_report_wire(
        tuple(entries), metadata={}, now_utc=_CR_NOW, display_tz_name="UTC",
        speed="standard", cache_key=_CR_KEY,
        semantic_signature=_CR_SIGNATURE, changed_new=changed_new,
    )


def test_a_replaced_cache_report_row_retires_the_day_it_moved_off(
    cache_report_memo,
):
    """One process, no xdist dependence: warming then moving a row's day."""
    source_module = cache_report_memo
    first = [
        _cache_report_entry(1, _CR_DAY_ONE, source_path="/private/a.jsonl"),
        _cache_report_entry(2, _CR_DAY_ONE, source_path="/private/a.jsonl"),
    ]
    _cache_report_call(source_module, first)
    assert _CR_KEY in source_module._CODEX_CACHE_REPORT_ROWS

    # The second corpus reuses both ids. Id 2 now falls on the following day,
    # and id 1 changed in place on the first day, so the first day is
    # re-frozen while its group still names id 2.
    moved = [
        _cache_report_entry(1, _CR_DAY_ONE, source_path="/private/b.jsonl"),
        _cache_report_entry(2, _CR_DAY_TWO, source_path="/private/b.jsonl"),
    ]
    report = _cache_report_call(source_module, moved, changed_new=moved)

    observed = [row["date"] for row in report["days"] if row["observed"]]
    assert observed == ["2026-07-19", "2026-07-18"], observed


def test_a_warm_cache_report_equals_a_cold_build_after_a_day_move(
    cache_report_memo,
):
    """The stronger statement: no observable difference, not merely no raise."""
    source_module = cache_report_memo
    first = [
        _cache_report_entry(1, _CR_DAY_ONE, source_path="/private/a.jsonl"),
        _cache_report_entry(2, _CR_DAY_ONE, source_path="/private/a.jsonl"),
    ]
    moved = [
        _cache_report_entry(1, _CR_DAY_ONE, source_path="/private/b.jsonl"),
        _cache_report_entry(2, _CR_DAY_TWO, source_path="/private/b.jsonl"),
    ]

    cold = _cache_report_call(source_module, moved)
    source_module._CODEX_CACHE_REPORT_ROWS.clear()
    _cache_report_call(source_module, first)
    warm = _cache_report_call(source_module, moved, changed_new=moved)

    assert warm == cold


def test_a_cache_report_row_that_ages_out_of_the_window_leaves_its_group(
    cache_report_memo,
):
    """The same retirement, for a replacement the wrapper drops entirely.

    A row replaced by one older than the fourteen-day cutoff wraps to None.
    Without retiring its previous day the id stays in `groups` while
    `cached_rows` no longer holds it, and the next re-freeze of that day
    raises KeyError while sorting the group.
    """
    source_module = cache_report_memo
    first = [
        _cache_report_entry(1, _CR_DAY_ONE, source_path="/private/a.jsonl"),
        _cache_report_entry(2, _CR_DAY_ONE, source_path="/private/a.jsonl"),
    ]
    _cache_report_call(source_module, first)

    aged = _cache_report_entry(
        2, _CR_NOW - dt.timedelta(days=30), source_path="/private/b.jsonl")
    still_here = _cache_report_entry(
        1, _CR_DAY_ONE, source_path="/private/b.jsonl")
    report = _cache_report_call(
        source_module, [still_here], changed_new=[still_here, aged])

    observed = [row["date"] for row in report["days"] if row["observed"]]
    assert observed == ["2026-07-18"], observed


# ── #769 S6 #809 — store identity in the accounting memo signature ───────────
#
# `_CODEX_CACHE_REPORT_ROWS` and six sibling memos are validated by
# `(semantic_signature, speed, window_days, display_tz_name)`, whose
# `semantic_signature` was `("codex-accounting-v1", range_start,
# metadata_incomplete)`. Two stores built in one process that agree on those
# values shared one memo entry, and because the incremental path evicts a
# cached row only when it ages past the cutoff or appears in `changed_old` /
# `changed_new`, a row simply ABSENT from the second corpus survived into that
# corpus's published rows.
#
# The sibling `("codex-visible-population-v1", _cache_database_identity(...),
# …)` already folds store identity in. The accounting signature was the
# outlier in its own family.


def _cr_store(tmp_path, name):
    """A real file-backed cache.db, because identity is device and inode."""
    path = tmp_path / name
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE marker (id INTEGER PRIMARY KEY)")
    conn.commit()
    return conn


def test_two_stores_do_not_share_one_accounting_memo_signature(tmp_path):
    """D3: a second corpus misses the memo and builds cold."""
    source_module = sys.modules["_cctally_dashboard_sources"]
    a = _cr_store(tmp_path, "a.db")
    b = _cr_store(tmp_path, "b.db")
    try:
        sig_a = source_module._codex_accounting_period_signature(
            a, _CR_SIGNATURE[1], False)
        sig_b = source_module._codex_accounting_period_signature(
            b, _CR_SIGNATURE[1], False)
        again_a = source_module._codex_accounting_period_signature(
            a, _CR_SIGNATURE[1], False)
    finally:
        a.close()
        b.close()
    assert sig_a != sig_b, (
        "two distinct stores produced the same accounting memo signature"
    )
    assert sig_a == again_a, (
        "the same store produced two signatures, which would miss every tick"
    )


@pytest.fixture
def loaded_cache_report_memo(monkeypatch, tmp_path):
    """`cache_report_memo`, but with `sys.modules['cctally']` established.

    `_codex_cache_report_wire` reaches the shared cache-report kernel through
    `sys.modules["cctally"]`, and `load_script` re-binds that module while
    dropping every cached `_cctally_*` sibling. It therefore has to run BEFORE
    the source module is captured, which is why this does not compose with
    `cache_report_memo` as a second fixture.
    """
    import importlib

    load_script()
    redirect_paths(sys.modules["cctally"].__dict__, monkeypatch, tmp_path)
    source_module = importlib.import_module("_cctally_dashboard_sources")
    source_module._CODEX_CACHE_REPORT_ROWS.clear()
    try:
        yield source_module
    finally:
        source_module._CODEX_CACHE_REPORT_ROWS.clear()


def test_a_second_corpus_does_not_inherit_the_first_corpus_rows(
    loaded_cache_report_memo, tmp_path,
):
    """The issue's reproduction sketch.

    Corpus A holds one cache-report row at a fixed non-zero `cache_entry_id`.
    Corpus B is a DIFFERENT store built in the same process with the module
    globals left alone, and it is driven with empty `changed_old` and
    `changed_new` — the incremental path's steady state. B's warm result must
    equal a cold build of B, and must carry no A-only row.
    """
    source_module = loaded_cache_report_memo
    a = _cr_store(tmp_path, "corpus-a.db")
    b = _cr_store(tmp_path, "corpus-b.db")
    try:
        sig_a = source_module._codex_accounting_period_signature(
            a, _CR_SIGNATURE[1], False)
        sig_b = source_module._codex_accounting_period_signature(
            b, _CR_SIGNATURE[1], False)

        a_only = _cache_report_entry(
            41, _CR_DAY_ONE, source_path="/private/corpus-a.jsonl")
        b_rows = [
            _cache_report_entry(
                42, _CR_DAY_TWO, source_path="/private/corpus-b.jsonl"),
        ]

        def call(signature, entries):
            return source_module._codex_cache_report_wire(
                tuple(entries), metadata={}, now_utc=_CR_NOW,
                display_tz_name="UTC", speed="standard", cache_key=_CR_KEY,
                semantic_signature=signature, changed_new=(),
            )

        # A cold build of B alone, taken first and with the memo cleared, is
        # the oracle the warm build must equal.
        cold = call(sig_b, b_rows)
        source_module._CODEX_CACHE_REPORT_ROWS.clear()

        call(sig_a, [a_only])
        warm = call(sig_b, b_rows)
    finally:
        a.close()
        b.close()

    assert warm == cold, "corpus B's warm build differs from its cold build"
    observed = [row["date"] for row in warm["days"] if row["observed"]]
    assert observed == ["2026-07-19"], observed


def test_an_in_memory_store_identity_is_not_a_reusable_integer():
    """`id()` is handed back to the next allocation of the same size.

    Without a handle-lifetime token, a new in-memory corpus opened after the
    previous handle was released matches the stale process memo — exactly the
    collision #809 exists to close, moved from file-backed stores to in-memory
    ones.
    """
    import gc

    source_module = sys.modules["_cctally_dashboard_sources"]
    identities = []
    addresses = []
    for _ in range(8):
        conn = sqlite3.connect(":memory:")
        identities.append(source_module._cache_database_identity(conn))
        addresses.append(id(conn))
        conn.close()
        del conn
        gc.collect()

    # Measured on CPython 3.14: a create/close/drop cycle hands the released
    # address straight back, so nineteen of twenty sequential allocations share
    # one `id()`. The precondition is asserted rather than assumed, because a
    # future allocator that stopped reusing addresses would make this case pass
    # for a reason that has nothing to do with the fix.
    assert len(set(addresses)) < len(addresses), (
        "precondition: CPython did not hand any released address back"
    )
    assert len(set(identities)) == len(identities), (
        "distinct in-memory stores shared an identity: "
        f"{len(set(identities))} distinct of {len(identities)}"
    )


def test_a_live_in_memory_store_keeps_one_stable_identity():
    """The token is bound to the handle, so it must not churn per call.

    A per-call token would fail closed but would also make every in-memory
    build cold on every tick, which is a different defect.
    """
    source_module = sys.modules["_cctally_dashboard_sources"]
    conn = sqlite3.connect(":memory:")
    try:
        assert (source_module._cache_database_identity(conn)
                == source_module._cache_database_identity(conn))
    finally:
        conn.close()


def test_two_live_in_memory_stores_have_distinct_identities():
    source_module = sys.modules["_cctally_dashboard_sources"]
    first = sqlite3.connect(":memory:")
    second = sqlite3.connect(":memory:")
    try:
        assert (source_module._cache_database_identity(first)
                != source_module._cache_database_identity(second))
    finally:
        first.close()
        second.close()


# === #846 §4.6 — the combined verdict over four metadata legs ==============


_A9_LEGS = ("accounting_health", "detail_probe", "qualified_accounting",
            "conversation_metadata")


def _a9_force_leg_failure(monkeypatch, source_module, leg):
    """Make exactly one metadata leg raise a genuine `sqlite3.Error`."""
    analytics = sys.modules["_cctally_source_analytics"]

    def _raise(*_args, **_kwargs):
        raise sqlite3.OperationalError(f"{leg} is unavailable")

    if leg == "accounting_health":
        monkeypatch.setattr(
            source_module, "load_codex_project_metadata_health", _raise)
    elif leg == "detail_probe":
        monkeypatch.setattr(
            source_module, "probe_codex_detail_metadata_health", _raise)
    elif leg == "qualified_accounting":
        monkeypatch.setattr(
            source_module, "load_qualified_codex_entries",
            lambda *_a, **_k: (_ for _ in ()).throw(
                analytics.QualifiedMetadataUnavailable("read failed")),
        )
    else:
        original = source_module._codex_conversation_metadata

        def _failed(*args, **kwargs):
            # The real read still runs, so the fixture fails the leg over a
            # store whose read would otherwise have SUCCEEDED. Asserting that
            # is what keeps a genuine failure of this read from being masked by
            # the forced one.
            assert original(*args, **kwargs).error is None
            return source_module._CodexConversationMetadataRead(
                {}, {}, sqlite3.OperationalError("conversation metadata"))

        monkeypatch.setattr(
            source_module, "_codex_conversation_metadata", _failed)


@pytest.mark.parametrize("leg", _A9_LEGS)
def test_846_a9_any_failed_metadata_leg_publishes_a_transient_generation(
    tmp_path, monkeypatch, leg,
):
    """A9's builder half. Each of the four legs in turn: the carrier is
    `transient_read_failure`, `failed_legs` names the leg, the project rows are
    empty on the parent, and the chip carries the retry sentence rather than
    the rebuild remedy."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        _a9_force_leg_failure(monkeypatch, source_module, leg)
        # The handler is attached to the dashboard logger itself rather than
        # through `caplog`: `_lib_log.get_logger` configures that logger on
        # FIRST use in the process, and the configuration it installs is not
        # observable through the root logger's handlers.
        import logging as _logging
        import _lib_log

        captured: list[str] = []

        class _Collect(_logging.Handler):
            def emit(self, record):
                captured.append(record.getMessage())

        logger = _lib_log.get_logger("dashboard")
        handler = _Collect()
        logger.addHandler(handler)
        try:
            state = source_module.build_codex_source_state(
                DashboardReadContext(
                    cache_conn=cache, stats_conn=stats, range_start=START,
                    now_utc=NOW, display_tz_name="UTC",
                ),
                data_version=f"a9-{leg}-v1",
            )
        finally:
            logger.removeHandler(handler)
        assert state.metadata_health == {
            "state": "transient_read_failure", "incomplete_rows": None,
            "retryable": True,
        }, leg
        assert state.data["projects"]["rows"] == (), leg
        assert state.availability == "partial"
        metadata_warnings = [
            warning for warning in state.warnings
            if warning.code == "codex_metadata_incomplete"
        ]
        assert len(metadata_warnings) == 1, leg
        assert metadata_warnings[0].message == (
            "Codex project metadata could not be read for this build; it will "
            "retry on the next refresh."
        )
        assert "--rebuild" not in metadata_warnings[0].message
        # ONE line, naming the sorted failed legs and their exception classes.
        lines = [
            message for message in captured
            if "Codex metadata legs failed" in message
        ]
        assert len(lines) == 1, lines
        assert leg in lines[0], lines[0]

        # The degraded generation is never handed back unexamined.
        import _lib_dashboard_sources as lds

        assert lds.reuse_coherent_source_state(
            state, data_version=state.data_version) is None
    finally:
        cache.close()
        stats.close()


def test_846_a11_the_accounting_health_leg_no_longer_escapes(
    tmp_path, monkeypatch,
):
    """A11's first half. `load_codex_project_metadata_health` had no local
    classification `try`, so a SQLite failure there reached
    `capture_codex_source_state`'s broad handler and failed the provider
    outright rather than degrading it."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        _a9_force_leg_failure(monkeypatch, source_module, "accounting_health")
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="a11-v1",
        )
        assert state.metadata_health["state"] == "transient_read_failure"
        assert state.availability == "partial"
        assert state.data is not None
    finally:
        cache.close()
        stats.close()


def test_846_a11_a_failing_alias_pragma_propagates(tmp_path, monkeypatch):
    """A11's second half. `_supports_native_file_aliases` answered `False`
    both for an old schema and for a failed PRAGMA, so a failed read silently
    narrowed the inherited alias population instead of degrading the build."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    analytics = sys.modules["_cctally_source_analytics"]
    try:
        class _PragmaFails:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args, **kwargs):
                if "PRAGMA table_info(codex_session_files)" in sql:
                    raise sqlite3.OperationalError("pragma failed")
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        with pytest.raises(sqlite3.OperationalError):
            analytics._supports_native_file_aliases(_PragmaFails(cache))
    finally:
        cache.close()
        stats.close()


def test_846_a10_a_failed_metadata_read_is_not_an_empty_store(
    tmp_path, monkeypatch,
):
    """A10. Asserting the map is empty is true in both cases, which is why
    that assertion could not have caught this."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    try:
        cache.execute("DELETE FROM codex_conversation_threads")
        cache.execute("DELETE FROM codex_session_files")
        cache.commit()
        empty = source_module._codex_conversation_metadata(cache)
        assert empty.metadata == {}
        assert empty.by_accounting_identity == {}
        assert empty.error is None

        _a9_force_leg_failure(
            monkeypatch, source_module, "conversation_metadata")
        state = source_module.build_codex_source_state(
            DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC",
            ),
            data_version="a10-v1",
        )
        assert state.metadata_health["state"] == "transient_read_failure"
        # Sessions still publish their cache-only accounting rows, without
        # private titles or metadata-derived project fields ...
        assert all(
            row["project"] is None for row in state.data["sessions"]["rows"]
        )
        # ... and cache-report publishes totals, days and models with an EMPTY
        # `by_project` rather than converting every entry to `(unknown)`.
        assert state.data["cache_report"]["by_project"] == ()
        assert state.data["cache_report"]["days"] is not None
    finally:
        cache.close()
        stats.close()


# A13 is verified in `tests/test_846_tui_metadata_ticks.py`. The builder-only
# form that stood here did not satisfy the row: A13's "Not satisfied by" column
# excludes a builder-only test, it covered the transient sequence alone, and it
# called `_tui_reset_partial_retry_state()` immediately before its single
# retention call, so no key was ever armed and "the armed retry key is cleared"
# was never observed. Both sequences now run through real `_tui_build_source_bundle`
# ticks with a key armed before the recovery tick.


def _1108_insert_weekly_boundaries(stats, rows):
    stats.executemany(
        "INSERT INTO quota_window_blocks "
        "(source, source_root_key, logical_limit_key, observed_slot, "
        "window_minutes, limit_name, resets_at_utc, nominal_start_at_utc, "
        "first_observed_at_utc, last_observed_at_utc, first_percent, "
        "current_percent, last_source_path, last_line_offset, generation) "
        "VALUES ('codex', ?, 'weekly', 'primary', 10080, '7-day limit', ?, ?, "
        "?, ?, 0, ?, '/private/weekly.jsonl', 1, 'g')",
        tuple(
            (root, _1108_instant(reset), _1108_instant(start),
             _1108_instant(start, minutes=5), _1108_instant(start, minutes=60),
             percent)
            for root, start, reset, percent in rows
        ),
    )
    stats.commit()


def _1108_instant(value, *, minutes=0):
    """A date (midnight UTC) or a datetime, plus ``minutes``, as stored ISO."""
    if isinstance(value, str):
        value = dt.datetime.fromisoformat(value).replace(tzinfo=UTC)
    return (value + dt.timedelta(minutes=minutes)).isoformat()


def test_1108_displayed_quota_reads_only_current_roots(tmp_path, monkeypatch):
    """#1108 T8 (A13) and the §3.4 root selection. Failure it detects: a
    retired root still registered while its prune debt is pending reaches a
    displayed quota read, so its newer weekly boundary clips the current
    root's period (the native weekly rows move to the retired root's start)
    and its observations share the bounded observation read. With the scope
    every displayed read names only current roots, and the weekly rows equal
    the store that never held the retired root."""
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    cache_mod = sys.modules["_cctally_cache"]
    current = _cache_root_key(cache)
    retired = "retired-root-key"
    _1108_insert_weekly_boundaries(stats, (
        (current, "2026-07-10", "2026-07-17", 40.0),
        (current, "2026-07-17", "2026-07-24", 10.0),
    ))
    reads = {"observations": [], "weekly": []}
    real_observations = source_module._cached_codex_quota_observations
    real_periods = source_module._codex_weekly_periods

    def observed(*args, **kwargs):
        reads["observations"].append(frozenset(kwargs["source_root_keys"]))
        return real_observations(*args, **kwargs)

    def periods(*args, **kwargs):
        reads["weekly"].append(frozenset(kwargs["source_root_keys"]))
        return real_periods(*args, **kwargs)

    monkeypatch.setattr(source_module, "_cached_codex_quota_observations", observed)
    monkeypatch.setattr(source_module, "_codex_weekly_periods", periods)

    def weekly(version, scope=None):
        for value in reads.values():
            value.clear()
        state = source_module.build_codex_source_state(
            source_module.DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC", codex_root_scope=scope,
            ),
            data_version=version,
        )
        return [
            (row["label"], row.get("start_at"), row.get("end_at"),
             row["total_tokens"], row.get("used_pct"))
            for row in state.data["periods"]["weekly"]["rows"]
        ]

    try:
        drained = weekly("drained")
        assert drained and drained[0][0].startswith("07-10")
        cache.execute(
            "INSERT INTO codex_source_roots VALUES (?, '/retired/codex-home', "
            "'2026-07-01T00:00:00+00:00', '2026-07-01T00:00:00+00:00')",
            (retired,))
        cache.commit()
        # More than the read's row cap of NEWER retired boundaries beside the
        # current ones: a weekly read that selected roots after its `LIMIT`
        # would keep only retired rows and lose the current periods.
        newest_current = dt.datetime(2026, 7, 17, tzinfo=UTC)
        _1108_insert_weekly_boundaries(stats, tuple(
            (retired, newest_current + dt.timedelta(minutes=1 + index),
             newest_current + dt.timedelta(days=7, minutes=1 + index), 70.0)
            for index in range(source_module.SOURCE_HISTORY_LIMIT + 10)
        ))
        unscoped = weekly("pending-unscoped")
        assert unscoped != drained, (
            "non-vacuity: the retired boundary must clip the current period")
        assert reads["weekly"] and all(
            retired in roots for roots in reads["weekly"])
        scope = cache_mod._CodexPruneScope(
            configured_root_keys=frozenset({current}),
            recognized_root_keys=frozenset({current}))
        assert weekly("pending-scoped", scope) == drained
        assert reads["observations"] and reads["weekly"]
        for roots in (*reads["observations"], *reads["weekly"]):
            assert roots == {current}, roots

        # The cycle-detail route: its live boundary follows the scope, while
        # its cycle LOOKUP keys stay every retained root.
        for root_scope, expected in ((None, {current, retired}),
                                     (scope, {current})):
            reads["observations"].clear()
            identity = source_module.resolve_codex_cycle_detail_identity(
                cache, source_root_keys=(current, retired), now_utc=NOW,
                stats_conn=stats, root_scope=root_scope)
            assert identity.source_root_keys == (current, retired)
            assert reads["observations"] == [expected]
    finally:
        cache.close()
        stats.close()


def test_1108_the_cycle_rooted_block_wire_read_builds_no_temp_structure(
    tmp_path, monkeypatch,
):
    """#1108 (A13): the 5-hour block wire now binds the cycle's roots ahead
    of its `LIMIT`, a new statement text. Failure it detects: that statement
    building a temp structure no #901 `ALLOWLIST` bound explains (its sorter
    must stay the bounded top-N `LIMIT ?` sort the unrooted read had, now over
    the cycle roots' rows only)."""
    import _cctally_core
    import _sql_plan_guard as guard

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    ns["open_db"]().close()
    source_module = sys.modules["_cctally_dashboard_sources"]
    cycle = source_module.CodexCycleBoundary(
        window_minutes=10_080,
        start_at=dt.datetime(2026, 7, 13, tzinfo=UTC),
        resets_at=dt.datetime(2026, 7, 20, tzinfo=UTC),
        source_root_keys=("root-a", "root-b"),
    )
    # #1074: a full page continues inside its last reset with a second
    # statement, which must keep the same seek and the same bound.
    monkeypatch.setattr(source_module, "SOURCE_HISTORY_LIMIT", 1)
    seeded = ns["open_db"]()
    try:
        _1074_seed_rows(seeded, [_1074_block_row(
            "root-a", key, dt.datetime(2026, 7, 18, 15, tzinfo=UTC), 9.0)
            for key in (_1074_POOL_KEY, _1074_ACCOUNT_KEY)])
    finally:
        seeded.close()
    with guard.capture_sql_plans() as recorder:
        stats = sqlite3.connect(_cctally_core.DB_PATH)
        try:
            source_module._quota_wire(
                stats, cycle=cycle,
                now_utc=dt.datetime(2026, 7, 18, 13, tzinfo=UTC),
                display_tz_name="UTC")
        finally:
            stats.close()
    statements = [statement for statement in recorder.statements
                  if "window_minutes=300" in statement.sql]
    assert len({statement.sql for statement in statements}) == 2, (
        "non-vacuity: the block wire read and its continuation both ran")
    assert all(
        any("source_root_key=?" in step for step in statement.plan)
        for statement in statements), [s.plan for s in statements]
    unexplained, _stale = guard.classify(
        statements, allowlist=guard.ALLOWLIST, pending=())
    assert not unexplained, guard.format_findings(unexplained)
