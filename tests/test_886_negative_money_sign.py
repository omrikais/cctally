"""#886 S1 — a negative milestone amount puts its sign outside the `$`.

The CLI convention (`_lib_diff_kernel`, `_lib_share`, source analytics) is an
ASCII hyphen before the currency sign: `-$71.21`, never `$-71.21`. Negative
marginals are legitimate after a rederive (#875 spec §7.2–§7.3), so every
human milestone table must follow it.

Test kinds (spec §5):

* RED — an existing renderer printed the `$-` form on base `6bca5edc2`; the
  expectation is the captured base line with only that substring swapped, so
  the oracle is exact and also proves the column did not move.
* characterization — an output that must not change; the expectation is the
  byte string captured from the base code.
* unit — the new `_fmt_usd_accounting` helper, which does not exist on base.
"""
from __future__ import annotations

import datetime as dt
import subprocess
import sys
import types
from pathlib import Path

import pytest

from conftest import load_script, redirect_paths

REPO = Path(__file__).resolve().parents[1]
BIN = REPO / "bin" / "cctally"

UTC = dt.timezone.utc

# One subscription week holding the weekly population, and one 5h block inside
# it holding the five-hour population.
WEEK_START_DATE = "2026-09-01"
WEEK_END_DATE = "2026-09-08"
WEEK_START_AT = "2026-09-01T00:00:00+00:00"
WEEK_END_AT = "2026-09-08T00:00:00+00:00"
BLOCK_START_ISO = "2026-09-05T01:00:00+00:00"
BLOCK_RESETS_ISO = "2026-09-05T06:00:00+00:00"
WEEKLY_FIRST_AT = "2026-09-02T10:00:00Z"
FIVE_HOUR_FIRST_AT = "2026-09-05T01:42:00Z"
NEGATIVE_AT = "2026-09-05T02:01:00Z"
NEG_6 = ("$-71.207516", "-$71.207516")   # five-hour-breakdown marginal
def _expected_after(base_line: str, swap: "tuple[str, str]") -> str:
    assert base_line.count(swap[0]) == 1, base_line
    return base_line.replace(*swap)


# ── the shared negative store ─────────────────────────────────────────


def _seed_home_negative(ns) -> None:
    """Seed BOTH negative populations into the redirected stats.db.

    Weekly: percent 1 (cumulative 400.00, marginal 400.00), then percent 2
    (cumulative 328.79, marginal −71.21). Five-hour: Block $ 395.05 with no
    marginal, then 323.84 with marginal −71.207516. Every milestone joins its
    own usage snapshot, so the `7d at crossing` / `5h at crossing` columns are
    populated, and no two weekly rows share a snapshot, so no observation-gap
    run is classified.
    """
    conn = ns["open_db"]()
    try:
        key = ns["_canonical_5h_window_key"](
            int(dt.datetime.fromisoformat(BLOCK_RESETS_ISO).timestamp())
        )
        for snap_id, captured, weekly, five_hour, window_key in [
            (1, WEEKLY_FIRST_AT, 1.0, 12.0, None),
            (2, FIVE_HOUR_FIRST_AT, 1.5, 15.0, key),
            (3, NEGATIVE_AT, 2.0, 16.0, key),
        ]:
            conn.execute(
                "INSERT INTO weekly_usage_snapshots "
                "(id, captured_at_utc, week_start_date, week_end_date, "
                " week_start_at, week_end_at, weekly_percent, source, "
                " payload_json, five_hour_percent, five_hour_resets_at, "
                " five_hour_window_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'test', '{}', ?, ?, ?)",
                (snap_id, captured, WEEK_START_DATE, WEEK_END_DATE,
                 WEEK_START_AT, WEEK_END_AT, weekly, five_hour,
                 BLOCK_RESETS_ISO if window_key is not None else None,
                 window_key),
            )
        conn.execute(
            "INSERT INTO weekly_cost_snapshots "
            "(id, captured_at_utc, week_start_date, week_end_date, "
            " week_start_at, week_end_at, cost_usd, mode) "
            "VALUES (1, ?, ?, ?, ?, ?, ?, 'auto')",
            (NEGATIVE_AT, WEEK_START_DATE, WEEK_END_DATE, WEEK_START_AT,
             WEEK_END_AT, 328.79),
        )
        for threshold, captured, cumulative, marginal, snap_id, five_hour in [
            (1, WEEKLY_FIRST_AT, 400.0, 400.0, 1, 12.0),
            (2, NEGATIVE_AT, 328.79, -71.21, 3, 16.0),
        ]:
            conn.execute(
                "INSERT INTO percent_milestones "
                "(captured_at_utc, week_start_date, week_end_date, "
                " week_start_at, week_end_at, percent_threshold, "
                " cumulative_cost_usd, marginal_cost_usd, usage_snapshot_id, "
                " cost_snapshot_id, five_hour_percent_at_crossing, "
                " reset_event_id, account_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0, 'unattributed')",
                (captured, WEEK_START_DATE, WEEK_END_DATE, WEEK_START_AT,
                 WEEK_END_AT, threshold, cumulative, marginal, snap_id,
                 five_hour),
            )
        conn.execute(
            """
            INSERT INTO five_hour_blocks (
                five_hour_window_key, five_hour_resets_at, block_start_at,
                first_observed_at_utc, last_observed_at_utc,
                final_five_hour_percent, total_cost_usd,
                seven_day_pct_at_block_start, seven_day_pct_at_block_end,
                crossed_seven_day_reset, is_closed,
                created_at_utc, last_updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (key, BLOCK_RESETS_ISO, BLOCK_START_ISO, BLOCK_START_ISO,
             NEGATIVE_AT, 16.0, 323.84, 1.0, 2.0, 0, 0, BLOCK_START_ISO,
             NEGATIVE_AT),
        )
        block_id = conn.execute(
            "SELECT last_insert_rowid() AS id").fetchone()["id"]
        for threshold, cumulative, marginal, seven_day, captured, snap_id in [
            (15, 395.05, None, 1.5, FIVE_HOUR_FIRST_AT, 2),
            (16, 323.84, -71.207516, 2.0, NEGATIVE_AT, 3),
        ]:
            conn.execute(
                """
                INSERT INTO five_hour_milestones (
                    block_id, five_hour_window_key, percent_threshold,
                    captured_at_utc, usage_snapshot_id,
                    block_cost_usd, marginal_cost_usd, seven_day_pct_at_crossing
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (block_id, key, threshold, captured, snap_id, cumulative,
                 marginal, seven_day),
            )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def home_negative(tmp_path, monkeypatch):
    """The seeded store: ``.home`` for subprocesses, ``.ns`` for in-process
    reads (the same namespace the store was redirected through)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TZ", "Etc/UTC")
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_home_negative(ns)
    return types.SimpleNamespace(home=tmp_path, ns=ns)


def _env(home: Path) -> dict:
    return {
        "HOME": str(home), "TZ": "Etc/UTC", "PATH": "/usr/bin:/bin",
        "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        "CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF": "1", "NO_COLOR": "1",
        "PYTHONIOENCODING": "utf-8",
    }


def _run(home: Path, *args: str) -> bytes:
    """The raw stdout bytes of one `cctally` invocation over the store."""
    res = subprocess.run(
        [sys.executable, str(BIN), *args], capture_output=True, env=_env(home),
    )
    assert res.returncode == 0, res.stderr.decode("utf-8", "replace")
    return res.stdout


def _table_lines(text: str) -> "tuple[str, str, str]":
    """The header, positive (row 1) and negative (row 2) lines of the FIRST
    boxed table in ``text``."""
    lines = text.splitlines()
    header = next(line for line in lines
                  if line.startswith("│") and "Threshold" in line)
    start = lines.index(header)
    positive = next(line for line in lines[start:] if line.startswith("│ 1 │"))
    negative = next(line for line in lines[start:] if line.startswith("│ 2 │"))
    return header, positive, negative


def _separator_offsets(line: str) -> "list[int]":
    return [i for i, ch in enumerate(line) if ch == "│"]


# ── base captures (base `6bca5edc2`, captured on the remote runner) ───
#
# Each constant is the exact output of the unmodified code over the store
# above. A RED test derives its expectation from it with `_expected_after`.

BASE_FHB_NEG_ROW = (
    "│ 2 │       16% │     $323.840000 │   $-71.207516 │             2% │")

# ── R4: `five-hour-breakdown` ─────────────────────────────────────────


def test_five_hour_breakdown_negative_row_exact(home_negative):
    """RED (R4). The negative crossing's whole row, in an unchanged column."""
    out = _run(home_negative.home, "five-hour-breakdown").decode("utf-8")
    header, _positive, negative = _table_lines(out)
    assert negative == _expected_after(BASE_FHB_NEG_ROW, NEG_6)
    assert _separator_offsets(negative) == _separator_offsets(header)
    assert "$-" not in out


# ── R8: the sign rule and zero behaviour, through existing renderers ──

@pytest.mark.parametrize(
    "value, expected",
    [(-71.207516, "-$71.207516"), (0.0, "$0.000000")],
)
def test_marginal_cell_sign_rule(value, expected):
    """R8 through `observation_gap_marginal_cell` (`.6f`)."""
    ns = load_script()
    assert ns["observation_gap_marginal_cell"](value, withheld=False) == expected


def test_marginal_cell_markers_unchanged():
    """Characterization (R5, I3): the absent and withheld markers."""
    ns = load_script()
    cell = ns["observation_gap_marginal_cell"]
    assert cell(None, withheld=True) == "observation_gap"
    assert cell(None, withheld=False) == "n/a"


# ── unit: the shared CLI/TUI helper (absent on base) ──────────────────


@pytest.mark.parametrize("value, places, expected", [(-71.207516, 2, "-$71.21"), (-0.004, 6, "-$0.004000"), (-0.0, 2, "$0.00")])
def test_fmt_usd_accounting_unit(value, places, expected):
    """Unit (R8). `_fmt_usd_accounting` over the six sign-rule inputs at both
    precisions, reached on the `cctally` namespace the renderers use."""
    ns = load_script()
    assert ns["_fmt_usd_accounting"](value, places) == expected
    import _lib_fmt

    assert _lib_fmt._fmt_usd_accounting(value, places) == expected
