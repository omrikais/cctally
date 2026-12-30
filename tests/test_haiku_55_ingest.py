"""#929 S1 A9, #1231 A10: Claude Haiku 5.5 and the dated Claude 4.6 premium
are priced end to end through the real CLI.

A production-shaped Claude JSONL with three Haiku 5.5 requests is ingested by
`cache-sync`, then read back through `daily --json`, `session --json`,
`cache-report --json` and `cache-report --by-session --json` as subprocesses
against a temporary data dir. Expected values are independent vendor
arithmetic:

  short   50,000 in / 1,000 out                       -> base   $0.0055
  long    40,001 in / 40,000 write (1h 20,000) /
          20,000 read / 1,000 out (prompt 100,001)    -> higher $0.0560005
  edge    60,000 in / 40,000 5m write (prompt 100,000) -> base   $0.011

On the pre-#929 tree every one of them is an unknown model priced at $0.

`daily` and `session` read every retained entry when given no window, so they
do not depend on the wall clock. `cache-report` defaults to a trailing
`--days 7` window anchored at "now", so its calls pin an explicit full-ISO
window around the fixed fixture day; without it the test silently stops
seeing the fixture a week after 2026-10-07.

A second transcript (#1231 A10) holds the last Claude 4.6 requests of the
long-context premium, which ended at 2026-03-13T17:19:01Z, and the first ones
after it, per model:

  before, 1 us before the end   150,000 in / 40,000 write (1h 20,000) /
                                100,000 read / 10,000 out  -> premium
  after, at the end             160,000 in / 100,000 read  -> standard

The two sizes differ, so a comparison turned around changes every total.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

_REPO = pathlib.Path(__file__).resolve().parent.parent
_BIN = _REPO / "bin" / "cctally"
HAIKU = "claude-haiku-5-5"
SESSION_ID = "92900000-0000-4000-8000-000000000001"

SHORT = 50_000 * 1e-07 + 1_000 * 5e-07
LONG = (40_001 * 5e-07 + 1_000 * 2.5e-06 + 20_000 * 6.25e-07
        + 20_000 * (5e-07 * 2.0) + 20_000 * 5e-08)
EDGE = 60_000 * 1e-07 + 40_000 * 1.25e-07
TOTAL = SHORT + LONG + EDGE

SESSION_46 = "12310000-0000-4000-8000-000000000001"
DAY_46 = "2026-03-13"
# model: (cost, saved, wasted) of its two requests, at the $/MTok rates of
# before (10 / 37.50 / 12.50 5m / 20 1h / 1 for Opus; 6 / 22.50 / 7.50 / 12 /
# 0.60 for Sonnet) and after (5 / 0.50; 3 / 0.30 input / read).
CLAUDE_46 = {
    "claude-opus-4-6": (
        (150_000 * 10 + 10_000 * 37.5 + 20_000 * 12.5 + 20_000 * 20
         + 100_000 * 1 + 160_000 * 5 + 100_000 * 0.5) / 1e6,
        (100_000 * (10 - 1) + 100_000 * (5 - 0.5)) / 1e6,
        (20_000 * (12.5 - 10) + 20_000 * (20 - 10)) / 1e6),
    "claude-sonnet-4-6": (
        (150_000 * 6 + 10_000 * 22.5 + 20_000 * 7.5 + 20_000 * 12
         + 100_000 * 0.6 + 160_000 * 3 + 100_000 * 0.3) / 1e6,
        (100_000 * (6 - 0.6) + 100_000 * (3 - 0.3)) / 1e6,
        (20_000 * (7.5 - 6) + 20_000 * (12 - 6)) / 1e6),
}
# Both fixture days in one explicit full-ISO window (equal date-only bounds
# would be an empty window by design).
REPORT_WINDOW = ["--since", "2026-03-13T00:00:00Z",
                 "--until", "2026-10-08T00:00:00Z"]


def _assistant(msg, req, at, *, inp, out, cc, h, cr, model=HAIKU,
               session=SESSION_ID):
    return {
        "type": "assistant",
        "timestamp": at,
        "requestId": req,
        "sessionId": session,
        "cwd": "/fixture",
        "message": {
            "id": msg,
            "model": model,
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_creation_input_tokens": cc,
                "cache_read_input_tokens": cr,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": cc - h,
                    "ephemeral_1h_input_tokens": h,
                },
            },
        },
    }


def _write_corpus(home):
    projects = home / ".claude" / "projects" / "-fixture"
    projects.mkdir(parents=True)
    rows = [
        _assistant("m-short", "r-short", "2026-10-07T10:00:00Z", inp=50_000,
                   out=1_000, cc=0, h=0, cr=0),
        _assistant("m-long", "r-long", "2026-10-07T10:01:00Z", inp=40_001,
                   out=1_000, cc=40_000, h=20_000, cr=20_000),
        _assistant("m-edge", "r-edge", "2026-10-07T10:02:00Z", inp=60_000,
                   out=0, cc=40_000, h=0, cr=0),
    ]
    (projects / f"{SESSION_ID}.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n")
    rows = []
    for model in CLAUDE_46:
        rows.append(_assistant(
            f"m-before-{model}", f"r-before-{model}",
            "2026-03-13T17:19:00.999999Z", inp=150_000, out=10_000,
            cc=40_000, h=20_000, cr=100_000, model=model, session=SESSION_46))
        rows.append(_assistant(
            f"m-after-{model}", f"r-after-{model}", "2026-03-13T17:19:01Z",
            inp=160_000, out=0, cc=0, h=0, cr=100_000, model=model,
            session=SESSION_46))
    (projects / f"{SESSION_46}.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n")


def _run(argv, home):
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["CCTALLY_DISABLE_DEV_AUTODETECT"] = "1"
    env["CCTALLY_DATA_DIR"] = str(home / ".local" / "share" / "cctally")
    env["TZ"] = "Etc/UTC"
    env.pop("CLAUDE_CONFIG_DIR", None)
    return subprocess.run([sys.executable, str(_BIN), *argv],
                          capture_output=True, text=True, env=env)


def _assert_claude_46_models(breakdowns, *, cache_dollars=False):
    """Each model's own amounts, so one model's error cannot hide in another's.
    `cache-report` rows also carry what the cache saved and wasted."""
    got = {b.get("modelName", b.get("model")): b for b in breakdowns}
    assert set(got) == set(CLAUDE_46), breakdowns
    for model, (usd, saved, wasted) in CLAUDE_46.items():
        assert abs(got[model]["cost"] - usd) < 1e-9, got[model]
        if cache_dollars:
            assert abs(got[model]["savedUsd"] - saved) < 1e-9, got[model]
            assert abs(got[model]["wastedUsd"] - wasted) < 1e-9, got[model]


def test_haiku_55_is_priced_through_ingest_and_reports(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    _write_corpus(home)

    sync = _run(["cache-sync"], home)
    assert sync.returncode == 0, sync.stderr
    stderr = sync.stderr

    daily = _run(["daily", "--json"], home)
    assert daily.returncode == 0, daily.stderr
    stderr += daily.stderr
    payload = json.loads(daily.stdout)
    days = {row["date"]: row for row in payload["daily"]}
    assert set(days) == {DAY_46, "2026-10-07"}
    assert abs(days["2026-10-07"]["totalCost"] - TOTAL) < 1e-9, days
    # At one card for both of its requests Opus would read $2.225 or $4.325.
    assert [round(usd, 6) for usd, _s, _w in CLAUDE_46.values()] == [
        3.475, 2.085]
    _assert_claude_46_models(days[DAY_46]["modelBreakdowns"])
    assert abs(TOTAL - 0.0725005) < 1e-12

    session = _run(["session", "--json"], home)
    assert session.returncode == 0, session.stderr
    stderr += session.stderr
    sessions = {s["sessionId"]: s
                for s in json.loads(session.stdout)["sessions"]}
    assert set(sessions) == {SESSION_ID, SESSION_46}
    assert abs(sessions[SESSION_ID]["totalCost"] - TOTAL) < 1e-9, sessions
    _assert_claude_46_models(sessions[SESSION_46]["modelBreakdowns"])

    # cache-report selects the card from the full prompt too: only the long
    # request reads (saved) and its writes carry the higher premium; the edge
    # request's 5m write stays on the base card.
    report = _run(["cache-report", "--json", *REPORT_WINDOW], home)
    assert report.returncode == 0, report.stderr
    stderr += report.stderr
    days = {row["date"]: row for row in json.loads(report.stdout)["days"]}
    totals = days["2026-10-07"]
    saved = 20_000 * (5e-07 - 5e-08)
    wasted = (20_000 * (1e-06 - 5e-07) + 20_000 * (6.25e-07 - 5e-07)
              + 40_000 * (1.25e-07 - 1e-07))
    assert abs(totals["savedUsd"] - saved) < 1e-9, totals
    assert abs(totals["wastedUsd"] - wasted) < 1e-9, totals
    assert abs(totals["netUsd"] - (saved - wasted)) < 1e-9, totals
    _assert_claude_46_models(days[DAY_46]["modelBreakdowns"],
                             cache_dollars=True)

    # The by-session path reads the same store through its own aggregator and
    # must select the same long/short cards per request.
    by_session = _run(["cache-report", "--by-session", "--json",
                       *REPORT_WINDOW], home)
    assert by_session.returncode == 0, by_session.stderr
    stderr += by_session.stderr
    rows = {r["sessionId"]: r
            for r in json.loads(by_session.stdout)["sessions"]}
    assert set(rows) == {SESSION_ID, SESSION_46}, rows
    row = rows[SESSION_ID]
    assert abs(row["savedUsd"] - saved) < 1e-9, row
    assert abs(row["wastedUsd"] - wasted) < 1e-9, row
    assert abs(row["netUsd"] - (saved - wasted)) < 1e-9, row
    _assert_claude_46_models(rows[SESSION_46]["modelBreakdowns"],
                             cache_dollars=True)

    assert "unknown model" not in stderr
