import datetime as dt
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import load_script, redirect_paths

REPO = Path(__file__).resolve().parents[1]
BIN = REPO / "bin" / "cctally"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TZ", "Etc/UTC")
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_db"]()
    # One block at 10:30Z + three milestones.
    resets_iso = "2026-04-30T15:30:00+00:00"
    start_iso = "2026-04-30T10:30:00+00:00"
    key = ns["_canonical_5h_window_key"](
        int(dt.datetime.fromisoformat(resets_iso).timestamp())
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
        (key, resets_iso, start_iso, start_iso, resets_iso,
         42.0, 35.40, 60.0, 64.2, 0, 1,
         start_iso, resets_iso),
    )
    block_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
    for thr, cum, marg, p7d, ts in [
        (1,  5.67,  None, 60.5, "2026-04-30T10:42:00+00:00"),
        (2, 12.30,  6.63, 61.4, "2026-04-30T11:01:00+00:00"),
        (3, 18.95,  6.65, 62.1, "2026-04-30T11:30:00+00:00"),
    ]:
        conn.execute(
            """
            INSERT INTO five_hour_milestones (
                block_id, five_hour_window_key, percent_threshold,
                captured_at_utc, usage_snapshot_id,
                block_cost_usd, marginal_cost_usd, seven_day_pct_at_crossing
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (block_id, key, thr, ts, 0, cum, marg, p7d),
        )
    conn.commit()
    conn.close()
    return tmp_path


def _run_json(home, *args):
    # Invoke cctally via the test-runner's Python rather than the shebang to
    # avoid PATH-driven version mismatches (the macOS system python3 in
    # /usr/bin is 3.9; cctally requires 3.11+).
    # Suppressor: this fresh env dict omits os.environ, so it does NOT inherit
    # conftest's process-level CCTALLY_DISABLE_DEV_AUTODETECT. Set it here so
    # the subprocess resolves the PROD data-dir layout (…/cctally) and reads
    # the stats.db this fixture seeded, not an empty …/cctally-dev DB.
    env = {"HOME": str(home), "TZ": "Etc/UTC", "PATH": "/usr/bin:/bin",
           "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
           "CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF": "1"}
    out = subprocess.run(
        [sys.executable, str(BIN), "five-hour-breakdown", *args, "--json"],
        check=True, capture_output=True, env=env, text=True,
    )
    return json.loads(out.stdout)


def _run_text(home, *args):
    # Same Python-version rationale as _run_json above.
    # Suppressor: see _run_json — fresh env dict needs it explicitly so the
    # subprocess resolves the prod data-dir layout, not …/cctally-dev.
    env = {"HOME": str(home), "TZ": "Etc/UTC", "PATH": "/usr/bin:/bin",
           "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
           "CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF": "1"}
    out = subprocess.run(
        [sys.executable, str(BIN), "five-hour-breakdown", *args],
        capture_output=True, env=env, text=True,
    )
    return out


def test_default_picks_block_emits_three_milestones(home):
    payload = _run_json(home)
    assert payload["schemaVersion"] == 1
    assert payload["block"]["blockStartAt"] == "2026-04-30T10:30:00+00:00"
    ms = payload["milestones"]
    assert len(ms) == 3
    assert ms[0]["percentThreshold"] == 1
    assert ms[0]["marginalCostUSD"] is None
    assert ms[1]["percentThreshold"] == 2
    assert ms[1]["marginalCostUSD"] == pytest.approx(6.63)
    assert ms[0]["sevenDayPctAtCrossing"] == pytest.approx(60.5)


def test_block_start_selects_explicitly(home):
    payload = _run_json(home, "--block-start", "2026-04-30T10:30")
    assert payload["block"]["blockStartAt"] == "2026-04-30T10:30:00+00:00"


@pytest.fixture
def home_with_credit(tmp_path, monkeypatch):
    """Block with 2 pre-credit milestones, 1 credit event, 2 post-credit
    milestones (one at the same human threshold as a pre-credit row).

    Exercises Spec §5.2's merged-stream render: text mode interleaves
    the ⚡ CREDIT divider between pre- and post-credit milestones; JSON
    envelope carries ``credits[]`` and per-milestone ``resetEventId``
    discriminating segment cohorts.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TZ", "Etc/UTC")
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_db"]()
    resets_iso = "2026-04-30T15:30:00+00:00"
    start_iso = "2026-04-30T10:30:00+00:00"
    credit_iso = "2026-04-30T12:00:00+00:00"
    key = ns["_canonical_5h_window_key"](
        int(dt.datetime.fromisoformat(resets_iso).timestamp())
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
        (key, resets_iso, start_iso, start_iso, resets_iso,
         15.0, 10.50, 60.0, 64.0, 0, 1,
         start_iso, resets_iso),
    )
    block_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]

    # In-place credit event mid-block: 28% -> 8%.
    cur = conn.execute(
        """
        INSERT INTO five_hour_reset_events (
            detected_at_utc, five_hour_window_key,
            prior_percent, post_percent, effective_reset_at_utc
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (credit_iso, key, 28.0, 8.0, credit_iso),
    )
    event_id = cur.lastrowid

    # Pre-credit milestones (reset_event_id=0, the sentinel).
    pre = [
        (10, 5.00, None, 25.0, "2026-04-30T11:00:00+00:00"),
        (15, 8.00, 0.60, 28.0, "2026-04-30T11:30:00+00:00"),
    ]
    for thr, cum, marg, p7d, ts in pre:
        conn.execute(
            """
            INSERT INTO five_hour_milestones (
                block_id, five_hour_window_key, percent_threshold,
                captured_at_utc, usage_snapshot_id,
                block_cost_usd, marginal_cost_usd, seven_day_pct_at_crossing,
                reset_event_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (block_id, key, thr, ts, 0, cum, marg, p7d),
        )
    # Post-credit milestones (reset_event_id=<event_id>); note the
    # threshold=10 repeats — distinct segment in the schema.
    post = [
        (10, 9.50, None, 30.0, "2026-04-30T13:00:00+00:00"),
        (15, 10.50, 0.20, 32.0, "2026-04-30T13:45:00+00:00"),
    ]
    for thr, cum, marg, p7d, ts in post:
        conn.execute(
            """
            INSERT INTO five_hour_milestones (
                block_id, five_hour_window_key, percent_threshold,
                captured_at_utc, usage_snapshot_id,
                block_cost_usd, marginal_cost_usd, seven_day_pct_at_crossing,
                reset_event_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (block_id, key, thr, ts, 0, cum, marg, p7d, event_id),
        )
    conn.commit()
    conn.close()
    return tmp_path


def test_breakdown_renders_credit_divider_and_credits_array(home_with_credit):
    """Spec §5.2 — JSON envelope carries credits[] + per-milestone
    resetEventId; text mode shows ⚡ CREDIT divider between the
    pre- and post-credit milestone segments.
    """
    payload = _run_json(home_with_credit)
    # credits[] populated.
    assert len(payload["credits"]) == 1
    cred = payload["credits"][0]
    assert cred["priorPercent"] == 28.0
    assert cred["postPercent"] == 8.0
    assert cred["deltaPp"] == -20.0
    assert cred["effectiveResetAtUtc"] == "2026-04-30T12:00:00+00:00"

    # milestones[] preserved AND ordered by captured_at_utc, NOT
    # threshold. Pre-credit then post-credit; threshold=10 appears twice.
    ms = payload["milestones"]
    assert len(ms) == 4
    thresholds = [m["percentThreshold"] for m in ms]
    assert thresholds == [10, 15, 10, 15]
    # resetEventId discriminates: 0 for pre-credit, >0 for post.
    seg_ids = [m["resetEventId"] for m in ms]
    assert seg_ids[0] == 0 and seg_ids[1] == 0
    assert seg_ids[2] > 0 and seg_ids[3] > 0
    assert seg_ids[2] == seg_ids[3]  # both post-credit share event id

    # Text mode: ⚡ CREDIT divider in the table.
    res = _run_text(home_with_credit)
    assert res.returncode == 0
    assert "⚡ CREDIT" in res.stdout
    assert "-20pp" in res.stdout
    assert "@ 12:00" in res.stdout


# ── #834 S1 (#835) Gate A R1, #840: the weekly read's scope and floor ───
#
# The weekly value is the newest row's stored value within its own
# `(week_start_date, account_key)` scope, answering None when that row was
# captured before the latest credit floor. #835's retirement band (skip a
# value within a point of one a credit retired) is removed (#840).

_R1_WEEK = "2026-04-27"
_R1_WS_AT = "2026-04-27T00:00:00+00:00"
_R1_WE_AT = "2026-05-04T00:00:00+00:00"
_R1_PREV_WEEK = "2026-04-20"
_R1_PREV_WS_AT = "2026-04-20T00:00:00+00:00"
_R1_PREV_WE_AT = "2026-04-27T00:00:00+00:00"
_R1_WINDOW_KEY = 1777274400


@pytest.fixture
def walk(tmp_path, monkeypatch):
    """A namespace plus an open store, for direct calls into
    `_latest_seven_day_and_window`."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TZ", "Etc/UTC")
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_db"]()
    yield ns, conn
    conn.close()


def _r1_snapshot(conn, *, captured, weekly_pct, held=0,
                 account_key="unattributed", week_start_date=_R1_WEEK,
                 week_start_at=_R1_WS_AT, week_end_at=_R1_WE_AT,
                 five_hour_pct=10.0, window_key=_R1_WINDOW_KEY):
    conn.execute(
        """
        INSERT INTO weekly_usage_snapshots (
            captured_at_utc, week_start_date, week_end_date,
            week_start_at, week_end_at, weekly_percent, page_url, source,
            payload_json, five_hour_percent, five_hour_resets_at,
            five_hour_window_key, account_key, weekly_observation_held
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (captured, week_start_date, week_end_at[:10], week_start_at,
         week_end_at, weekly_pct, None, "userscript", "{}", five_hour_pct,
         None, window_key, account_key, held),
    )
    conn.commit()


def _r1_manual_floor(conn, *, effective_at, retired,
                     account_key="unattributed", week_start_date=_R1_WEEK):
    """A `record-credit` floor. Its band is STRICT (`< 1.0`)."""
    conn.execute(
        "INSERT INTO weekly_credit_floors "
        "(week_start_date, effective_at_utc, observed_pre_credit_pct, "
        " applied_at_utc, account_key) VALUES (?, ?, ?, ?, ?)",
        (week_start_date, effective_at, retired, effective_at, account_key),
    )
    conn.commit()


def _r1_auto_credit(conn, *, effective_at, retired,
                    account_key="unattributed", week_end_at=_R1_WE_AT):
    """An automatic (`record-usage`) in-place credit. Its band is INCLUSIVE, and
    unlike `record-credit` it writes NO post-credit synthetic snapshot, so every
    post-floor row in the week can legitimately be a replica."""
    conn.execute(
        "INSERT INTO week_reset_events "
        "(detected_at_utc, old_week_end_at, new_week_end_at, "
        " effective_reset_at_utc, observed_pre_credit_pct, account_key) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (effective_at, effective_at, week_end_at, effective_at, retired,
         account_key),
    )
    conn.commit()


def test_840_a_post_floor_row_reads_its_stored_value_inside_the_old_band(walk):
    """#840 (spec section 4.8). A sub-one-point credit placed every post-floor
    row inside #835's strict band, and the band made the read answer None. The
    band is removed: the newest row, captured after the floor, states its
    stored value — here the held row's 46.0. A stale replica already in a store
    is corrected by `retract`, not by a percentage heuristic (residual R8)."""
    ns, conn = walk
    _r1_snapshot(conn, captured="2026-04-30T10:00:00Z", weekly_pct=46.0)
    _r1_manual_floor(conn, effective_at="2026-04-30T11:00:00+00:00",
                     retired=46.0)
    _r1_snapshot(conn, captured="2026-04-30T11:01:00Z", weekly_pct=45.5)
    _r1_snapshot(conn, captured="2026-04-30T11:10:00Z", weekly_pct=46.0, held=1)

    pct, key = ns["_latest_seven_day_and_window"](conn)
    assert key == _R1_WINDOW_KEY, (
        "axis 1 is unchanged and stays held-inclusive")
    assert pct == pytest.approx(46.0)


def test_840_an_automatic_credits_post_floor_rows_read_their_stored_value(walk):
    """The same through the AUTOMATIC credit's leg (inclusive band, no
    post-credit synthetic): the newest post-floor row's stored 63.0 is read."""
    ns, conn = walk
    _r1_snapshot(conn, captured="2026-04-30T10:00:00Z", weekly_pct=63.0)
    _r1_auto_credit(conn, effective_at="2026-04-30T11:00:00+00:00",
                    retired=63.0)
    _r1_snapshot(conn, captured="2026-04-30T11:05:00Z", weekly_pct=62.0)
    _r1_snapshot(conn, captured="2026-04-30T11:20:00Z", weekly_pct=63.0, held=1)

    pct, _ = ns["_latest_seven_day_and_window"](conn)
    assert pct == pytest.approx(63.0)


def test_835_r1_the_weekly_value_never_crosses_a_week_boundary(walk):
    """A value belonging to week W-1 is not this week's weekly end under any
    reading: the read takes the newest row of the newest row's own week."""
    ns, conn = walk
    _r1_snapshot(conn, captured="2026-04-26T12:00:00Z", weekly_pct=55.0,
                 week_start_date=_R1_PREV_WEEK, week_start_at=_R1_PREV_WS_AT,
                 week_end_at=_R1_PREV_WE_AT)
    _r1_manual_floor(conn, effective_at="2026-04-30T11:00:00+00:00",
                     retired=63.0)
    _r1_snapshot(conn, captured="2026-04-30T11:30:00Z", weekly_pct=63.0, held=1)

    pct, _ = ns["_latest_seven_day_and_window"](conn)
    assert pct != pytest.approx(55.0), (
        "the read returned week W-1's weekly value")
    assert pct == pytest.approx(63.0)


def test_835_r1_a_merged_read_never_returns_another_accounts_value(walk):
    """`account_key=None` is the merged, byte-stable read; another account's
    weekly percentage is not this account's block's weekly end."""
    ns, conn = walk
    _r1_snapshot(conn, captured="2026-04-30T10:00:00Z", weekly_pct=30.0,
                 account_key="acct-bob")
    _r1_manual_floor(conn, effective_at="2026-04-30T11:00:00+00:00",
                     retired=63.0, account_key="acct-alice")
    _r1_snapshot(conn, captured="2026-04-30T11:30:00Z", weekly_pct=63.0,
                 held=1, account_key="acct-alice")

    pct, _ = ns["_latest_seven_day_and_window"](conn)
    assert pct != pytest.approx(30.0), (
        "a merged read returned a weekly value belonging to a different "
        "account than the newest row's")
    assert pct == pytest.approx(63.0)


def test_840_a_genuine_climb_back_into_the_retired_value_reads_the_true_value(walk):
    """Issue #840, fixed: the retirement band is removed (spec section 4.8).

    A genuine later climb back to within a point of the value a credit retired
    used to be indistinguishable from a replay of the retired reading, so the
    band withheld it and a block's weekly end read the newest out-of-band value
    (40.0) until the true value cleared the band's upper edge. Stale
    contributors are now refused before publication (section 4.4), and values
    already poisoned in a store are corrected by `db rederive`'s `retract`,
    never by a percentage heuristic, so the reader returns the stored value:
    the true 62.5."""
    ns, conn = walk
    _r1_snapshot(conn, captured="2026-04-30T10:00:00Z", weekly_pct=63.0)
    _r1_manual_floor(conn, effective_at="2026-04-30T11:00:00+00:00",
                     retired=63.0)
    # The post-credit synthetic, then a genuine climb: 40.0, then 62.5, within
    # a point of the retired 63.0.
    _r1_snapshot(conn, captured="2026-04-30T11:01:00Z", weekly_pct=20.0)
    _r1_snapshot(conn, captured="2026-04-30T12:00:00Z", weekly_pct=40.0)
    _r1_snapshot(conn, captured="2026-04-30T13:00:00Z", weekly_pct=62.5)

    pct, _ = ns["_latest_seven_day_and_window"](conn)
    assert pct == pytest.approx(62.5), (
        "the genuine climb back to within a point of the retired value is "
        "still withheld as a replay")

    _r1_snapshot(conn, captured="2026-04-30T14:00:00Z", weekly_pct=64.5)
    pct, _ = ns["_latest_seven_day_and_window"](conn)
    assert pct == pytest.approx(64.5)


def test_835_r1_a_null_weekly_value_still_terminates_the_walk(walk, tmp_path):
    """The second preserved contract. A NULL `weekly_percent` on the newest row
    is never skipped over: the read answers None rather than an older row's
    value, which is what it did before #835.

    The live schema declares `weekly_percent REAL NOT NULL`, so the store
    `open_db` builds cannot hold one and an `IntegrityError` is what seeding it
    there earns. The NULL is reachable only on a hand-built or legacy store, and
    that is the shape this defensive branch exists for, so the test builds one.

    THE STORE CARRIES A CREDIT FLOOR, BEFORE both rows, so the floor bound is
    evaluated and passes (neither row is pre-floor) and the None comes from the
    NULL itself; a read that skipped the NULL row would return 40.0.
    `week_reset_events` is absent, which keeps the per-leg tolerance in
    `_credit_retirement_bands` covered."""
    ns, _conn = walk
    legacy = sqlite3.connect(str(tmp_path / "legacy.sqlite"))
    legacy.row_factory = sqlite3.Row
    try:
        legacy.execute(
            "CREATE TABLE weekly_usage_snapshots ("
            " id INTEGER PRIMARY KEY, captured_at_utc TEXT,"
            " week_start_date TEXT, week_start_at TEXT, week_end_at TEXT,"
            " weekly_percent REAL, five_hour_percent REAL,"
            " five_hour_resets_at TEXT, five_hour_window_key INTEGER,"
            " weekly_observation_held INTEGER NOT NULL DEFAULT 0,"
            " account_key TEXT)")
        legacy.execute(
            "CREATE TABLE weekly_credit_floors ("
            " week_start_date TEXT, effective_at_utc TEXT,"
            " observed_pre_credit_pct REAL, applied_at_utc TEXT,"
            " account_key TEXT)")
        legacy.execute(
            "INSERT INTO weekly_credit_floors (week_start_date,"
            " effective_at_utc, observed_pre_credit_pct, applied_at_utc,"
            " account_key) VALUES (?,?,?,?,?)",
            (_R1_WEEK, "2026-04-30T09:00:00+00:00", 80.0,
             "2026-04-30T09:00:00+00:00", "unattributed"))
        legacy.executemany(
            "INSERT INTO weekly_usage_snapshots (captured_at_utc,"
            " week_start_date, week_start_at, week_end_at, weekly_percent,"
            " five_hour_percent, five_hour_window_key, account_key)"
            " VALUES (?,?,?,?,?,?,?,?)",
            [("2026-04-30T10:00:00Z", _R1_WEEK, _R1_WS_AT, _R1_WE_AT, 40.0,
              10.0, _R1_WINDOW_KEY, "unattributed"),
             ("2026-04-30T11:00:00Z", _R1_WEEK, _R1_WS_AT, _R1_WE_AT, None,
              10.0, _R1_WINDOW_KEY, "unattributed")])
        legacy.commit()
        bands = ns["_credit_retirement_bands"](
            legacy, week_start_date=_R1_WEEK, week_start_at=_R1_WS_AT,
            week_end_at=_R1_WE_AT, account_key="unattributed")
        pct, key = ns["_latest_seven_day_and_window"](legacy)
    finally:
        legacy.close()
    assert pct is None, (
        "the walk skipped a NULL weekly value and reported an older row's")
    assert key == _R1_WINDOW_KEY
    assert bands, (
        "non-vacuity: the credit floor must resolve, so the floor bound runs")


# ---- #876: what a block's cost covers ----


@pytest.mark.parametrize("milestones", [True])
@pytest.mark.parametrize("state,line", [
        ("pending", "Final cost not settled yet; last usage reading 13:42."),
    ])
def test_876_breakdown_names_the_last_reading_a_cost_stops_at(
        home, monkeypatch, capsys, state, line, milestones):
    """Detects a breakdown whose cost stops at the last reading, or is not
    final yet, and does not say so, also for a block that crossed nothing."""
    from test_five_hour_blocks_json import COST_STATES, set_cost_basis
    closed, provenance, basis, _status, _marked = COST_STATES[state]
    ns = load_script()
    redirect_paths(ns, monkeypatch, home)
    set_cost_basis(ns, "2026-04-30T10:30:00+00:00", closed=closed,
                   last_reading="2026-04-30T13:42:00Z", provenance=provenance)
    if not milestones:
        conn = ns["open_db"]()
        conn.execute("DELETE FROM five_hour_milestones")
        conn.commit()
        conn.close()
    block = _run_json(home, "--ago", "0")["block"]
    assert (block["costBasis"], block["status"]) == (basis, "closed")
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-05-02T00:00:00Z")
    args = ns["build_parser"]().parse_args(["five-hour-breakdown", "--ago", "0"])
    assert args.func(args) == 0
    out = capsys.readouterr().out.splitlines()
    assert ("No milestones recorded" in "".join(out)) is not milestones
    if line is None:
        assert not [text for text in out if "last usage reading" in text]
    else:
        assert out[1] == line
    assert (f"({'pending' if state == 'pending' else 'closed'}, ended 15:30)"
            in out[0]), out[0]


# ---- #882: a crossing recorded above its block's frozen close ----

_LAST_READING = "the frozen total at its last observation"


@pytest.mark.parametrize("closed,close,provenance,marks,close_is", [
    pytest.param(True, 12.30, None, [False, False, True], _LAST_READING,
                 id="close-at-the-last-reading"),
    pytest.param(True, 12.30, '{"costBasis": "windowEnd"}',
                 [False, False, True], "the frozen total at the window's end",
                 id="close-at-the-window-end"),
    pytest.param(True, 0.0, None, [True, True, True], _LAST_READING,
                 id="zero-close"),
    pytest.param(True, 18.95 - 2e-9, None, [False, False, True], _LAST_READING,
                 id="just-above-the-tolerance"),
    pytest.param(True, 18.95 - 5e-10, None, [False] * 3, None,
                 id="within-the-tolerance"),
    pytest.param(False, 0.0, None, [False] * 3, None, id="no-close-yet"),
])
def test_882_breakdown_marks_a_crossing_above_the_frozen_close(
        home, monkeypatch, capsys, closed, close, provenance, marks, close_is):
    """Detects a crossing that costs more than its whole block with nothing
    that says why, a mark on a crossing that does not, and a changed recorded
    amount."""
    from test_five_hour_blocks_json import set_cost_basis
    ns = load_script()
    redirect_paths(ns, monkeypatch, home)
    set_cost_basis(ns, "2026-04-30T10:30:00+00:00", closed=closed,
                   last_reading="2026-04-30T13:42:00Z", provenance=provenance)
    conn = ns["open_db"]()
    conn.execute("UPDATE five_hour_blocks SET total_cost_usd = ?", (close,))
    conn.commit()
    conn.close()
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-05-02T00:00:00Z")

    def run(*flags):
        args = ns["build_parser"]().parse_args(["five-hour-breakdown", *flags])
        assert args.func(args) == 0
        return capsys.readouterr().out

    sentence = None if close_is is None else (
        "The milestone is the amount observed at the crossing; "
        f"the close is {close_is}.")
    payload = json.loads(run("--json"))
    assert [m["exceedsFrozenClose"] for m in payload["milestones"]] == marks
    assert payload["frozenCloseExplanation"] == sentence
    assert [m["blockCostUSD"] for m in payload["milestones"]] == [
        5.67, 12.30, 18.95]
    assert payload["block"]["totalCost"] == round(close, 9)

    text = run()
    assert [f"{cost}\u2021" in text
            for cost in ("$5.670000", "$12.300000", "$18.950000")] == marks
    if sentence is None:
        assert "\u2021" not in text and "frozen" not in text
    else:
        assert text.splitlines()[-2:] == [
            "\u2021 = recorded above the block's frozen close, "
            f"${close:.6f}", sentence]


def test_882_a_credit_row_stays_aligned_beside_marked_crossings(
        home_with_credit, monkeypatch, capsys):
    """Detects a credit divider that shifts its column, or that stops the
    crossings around it from being marked, in a block with a mark."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, home_with_credit)
    conn = ns["open_db"]()
    conn.execute("UPDATE five_hour_blocks SET total_cost_usd = 9.0")
    conn.commit()
    conn.close()
    args = ns["build_parser"]().parse_args(["five-hour-breakdown"])
    assert args.func(args) == 0
    column = [line.split("\u2502")[3] for line in
              capsys.readouterr().out.splitlines()
              if line.startswith("\u2502")][1:]
    assert [cell.strip() for cell in column] == [
        "$5.000000", "$8.000000", "-20pp", "$9.500000\u2021",
        "$10.500000\u2021"]
    assert len({len(cell.rstrip(" \u2021")) for cell in column}) == 1
