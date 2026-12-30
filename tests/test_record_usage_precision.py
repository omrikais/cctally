"""Percent-precision regression tests for cmd_record_usage.

Locks down the fix for `5h=7.000000000000001`-style ULP noise leaking
out of `cmd_record_usage` into the HWM files, DB rows, and JSON
exports that downstream consumers (claude-statusline, dashboards,
JSON shells) faithfully render.

Root cause: Anthropic's OAuth API returns `utilization` values
computed as `tokens / cap * 100`, which in IEEE 754 can land one ULP
above the integer answer (`0.07 * 100 == 7.000000000000001`). cctally
took these values verbatim and propagated them via
``hwm_path.write_text(f"{date} {percent}\\n")`` — the float repr
preserves the noise.

Fix: normalize percent floats at the cmd_record_usage ingress
boundary via _normalize_percent (round to 10 decimal places — well
under any meaningful consumer precision but enough to flush ULP
noise). Single chokepoint covers HWM files, DB rows, milestones,
and the five_hour_blocks rollup.
"""
from __future__ import annotations

import argparse
import datetime as dt
import pathlib

import pytest

from conftest import load_script, redirect_paths


# Pinned wall-clock for this whole file. Picked so the test epochs
# below sit inside the issue #112 plausibility band (week ∈ [now-30d,
# now+8d]; 5h ∈ [now-30min, now+6h]).
_AS_OF_ISO = "2026-05-12T00:00:00Z"
_AS_OF_EPOCH = int(
    dt.datetime.fromisoformat(_AS_OF_ISO.replace("Z", "+00:00")).timestamp()
)
_WEEK_RESETS_EPOCH = _AS_OF_EPOCH + 5 * 86400       # +5 days, inside 8d future band
_FIVE_HOUR_RESETS_EPOCH = _AS_OF_EPOCH + 3 * 3600   # +3 hours, inside 6h future band


@pytest.fixture
def ns(monkeypatch, tmp_path):
    """Fresh script namespace with all path constants pinned to tmp_path,
    wall-clock pinned via CCTALLY_AS_OF so the issue #112 plausibility
    guard accepts the test epochs deterministically."""
    n = load_script()
    redirect_paths(n, monkeypatch, tmp_path)
    monkeypatch.setenv("CCTALLY_AS_OF", _AS_OF_ISO)
    return n


def _run_record_usage(
    ns,
    *,
    percent: float,
    resets_at: int,
    five_hour_percent: float | None = None,
    five_hour_resets_at: int | None = None,
) -> int:
    """Invoke cmd_record_usage with a Namespace matching its argparse contract."""
    args = argparse.Namespace(
        percent=percent,
        resets_at=str(resets_at),
        five_hour_percent=five_hour_percent,
        five_hour_resets_at=(
            str(five_hour_resets_at)
            if five_hour_resets_at is not None
            else None
        ),
    )
    return ns["cmd_record_usage"](args)


# 7.000000000000001 is the canonical symptom — `0.07 * 100` in IEEE 754.
# Several other percent values share the same anti-pattern; cover a
# representative sample so the normalizer's contract is clear.
ULP_NOISY_PERCENTS = [
    (0.07 * 100, 7.0),     # canonical: 7.000000000000001 -> 7.0
    (0.29 * 100, 29.0),    # 29.000000000000004 -> 29.0
    (0.58 * 100, 58.0),    # 57.99999999999999 (below) -> 58.0
    (3.14 + 1e-14, 3.14),  # ULP above 3.14
]


@pytest.mark.parametrize("noisy,expected", ULP_NOISY_PERCENTS)
def test_normalize_percent_strips_ulp_noise(ns, noisy, expected):
    """_normalize_percent rounds a single value to 10 decimal places."""
    normalize = ns["_normalize_percent"]
    assert normalize(noisy) == pytest.approx(expected, abs=1e-12)


def test_normalize_percent_none_passes_through(ns):
    """None is the canonical absent-percent sentinel; preserve it."""
    assert ns["_normalize_percent"](None) is None


def test_normalize_percent_preserves_meaningful_decimals(ns):
    """Multi-decimal percent values within 10dp precision survive."""
    normalize = ns["_normalize_percent"]
    # 7.3 is exact in Python's repr because it's a common float.
    assert normalize(7.3) == 7.3
    # 99.5 also exact via repr.
    assert normalize(99.5) == 99.5
    # 7.1234567890 is preserved at full 10-dp precision.
    assert normalize(7.123456789) == 7.123456789


def test_hwm_5h_file_is_clean_after_ulp_noisy_input(ns, tmp_path):
    """5h HWM file must NOT contain `7.000000000000001` — downstream
    statusline tools render verbatim."""
    rc = _run_record_usage(
        ns,
        percent=42.0,
        resets_at=_WEEK_RESETS_EPOCH,   # +5d, inside issue #112 band
        five_hour_percent=0.07 * 100,  # 7.000000000000001
        five_hour_resets_at=_FIVE_HOUR_RESETS_EPOCH,
    )
    assert rc == 0

    hwm5 = (ns["APP_DIR"] / "hwm-5h").read_text().strip()
    key, pct_str = hwm5.split()
    # The file's percent token must round-trip to a clean integer-ish
    # repr — no trailing precision bleed.
    assert pct_str == "7.0", (
        f"hwm-5h leaked ULP noise: got {pct_str!r}, expected '7.0'"
    )
    # Sanity-check the key is unchanged (canonical 5h key).
    assert int(key) > 0


def test_db_row_five_hour_percent_is_normalized(ns):
    """weekly_usage_snapshots.five_hour_percent must equal 7.0 exactly,
    not 7.000000000000001 — JSON exports and dashboards read this."""
    _run_record_usage(
        ns,
        percent=42.0,
        resets_at=_WEEK_RESETS_EPOCH,
        five_hour_percent=0.07 * 100,
        five_hour_resets_at=_FIVE_HOUR_RESETS_EPOCH,
    )
    with ns["open_db"]() as conn:
        row = conn.execute(
            "SELECT weekly_percent, five_hour_percent "
            "FROM weekly_usage_snapshots "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    # Exact float equality is the contract: post-normalization the
    # value is 7.0 and the REAL column stores it bit-identically.
    assert row["five_hour_percent"] == 7.0
    assert row["weekly_percent"] == 42.0


def test_db_row_weekly_percent_is_normalized(ns):
    """weekly_percent column must be clean even when 5h is absent."""
    _run_record_usage(
        ns,
        percent=0.58 * 100,   # 57.99999999999999
        resets_at=_WEEK_RESETS_EPOCH,
    )
    with ns["open_db"]() as conn:
        row = conn.execute(
            "SELECT weekly_percent FROM weekly_usage_snapshots "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert row["weekly_percent"] == 58.0
