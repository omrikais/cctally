"""Tests for `_select_current_block_for_envelope` (Task 6, plan §"Extend envelope").

The plan's reference test fixture uses `monkeypatch.setenv("HOME", ...)` plus a
top-level `importlib.util.spec_from_file_location("cctally", ...)` to import
the script. That pattern would write to the *real* `~/.local/share/cctally`
because the module-level `DB_PATH` constant is bound at module load and
ignores subsequent `HOME` changes (see `gotcha_smoke_test_pollution`). We use
the project's existing `conftest.load_script` + path-monkeypatch pattern
instead — same coverage, no production-DB pollution.
"""
import datetime as dt
import json
import re
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import load_script, redirect_paths


# Pinned now sits AFTER the seeded ``captured_at_utc`` (=11:00) and
# BEFORE the synthetic ``five_hour_resets_at`` (= start + 5h = 15:30 for
# the standard 10:30 block). This keeps each seeded block inside the
# selector's stale-block filter (``five_hour_resets_at > now_utc``) while
# still letting captured snapshots qualify under ``captured_at_utc <=
# now_utc``. Tests that exercise the now_utc filter itself pass an
# explicit ``now_utc`` instead of using this default.
_PINNED_NOW = dt.datetime(2026, 4, 30, 11, 30, tzinfo=dt.timezone.utc)


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "Etc/UTC")
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_db"]()
    yield ns, conn
    conn.close()


def _seed_snapshot(
    conn: sqlite3.Connection,
    *,
    used_pct: float,
    key: int,
    captured: str,
    week_start_date: str = "2026-04-25",
    week_end_date: str = "2026-05-02",
    week_start_at: "str | None" = None,
    five_hour_percent: float = 12.0,
):
    # ``five_hour_percent`` (#825/#832 K16c, spec 4.7 revision 7): the current
    # window is the newest row CARRYING a five-hour reading, so a row with a
    # window key and no percent is not one. The recorder always writes the
    # percent beside the key; the value itself is not what these tests assert.
    # Schema: weekly_usage_snapshots has weekly_percent (not used_pct) and
    # requires payload_json NOT NULL (see open_db at bin/cctally:7341).
    # ``week_start_at`` (TEXT, nullable) was added later via
    # ``add_column_if_missing``; tests that exercise the post-reset
    # delta lookup MUST set it because the helper uses
    # ``snap.week_start_at`` to scope the post-reset snapshot lookup.
    conn.execute(
        """
        INSERT INTO weekly_usage_snapshots (
            week_start_date, week_end_date, captured_at_utc,
            week_start_at,
            weekly_percent, five_hour_percent, five_hour_window_key,
            payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            week_start_date, week_end_date, captured,
            week_start_at,
            used_pct, five_hour_percent, key, "{}",
        ),
    )
    conn.commit()


def _seed_block(conn: sqlite3.Connection, *, key: int, start_iso: str, p_start, p_end,
                crossed: int = 0, is_closed: int = 0,
                resets_iso: "str | None" = None):
    # Default ``resets_iso`` to ``start_iso + 5h`` to mirror the prod
    # invariant in ``maybe_update_five_hour_block``
    # (``block_start_at = resets_at - 5h``). The selector filters on
    # ``five_hour_resets_at > now_utc``, so seeding ``resets_at = start``
    # would put every block in the past for any plausible ``now_utc`` and
    # fail every test. Callers that need a specific ``resets_at``
    # (e.g. for stale-block tests) override via the kwarg.
    if resets_iso is None:
        start_dt = dt.datetime.fromisoformat(start_iso)
        resets_iso = (start_dt + dt.timedelta(hours=5)).isoformat(timespec="seconds")
    conn.execute(
        """
        INSERT INTO five_hour_blocks (
            five_hour_window_key, five_hour_resets_at, block_start_at,
            first_observed_at_utc, last_observed_at_utc,
            final_five_hour_percent,
            seven_day_pct_at_block_start, seven_day_pct_at_block_end,
            crossed_seven_day_reset, is_closed,
            created_at_utc, last_updated_at_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (key, resets_iso, start_iso, start_iso, start_iso, 50.0,
         p_start, p_end, crossed, is_closed,
         start_iso, start_iso),
    )
    conn.commit()


def test_no_block_returns_none(ctx):
    ns, conn = ctx
    fhb = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=66.7, now_utc=_PINNED_NOW,
    )
    assert fhb is None


def test_block_matches_latest_snapshot_window_key(ctx):
    ns, conn = ctx
    _seed_block(conn, key=1777595400, start_iso="2026-04-30T10:30:00+00:00",
                p_start=60.0, p_end=64.0)
    _seed_snapshot(conn, used_pct=66.7, key=1777595400,
                   captured="2026-04-30T11:00:00+00:00")

    fhb = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=66.7, now_utc=_PINNED_NOW,
    )
    assert fhb is not None
    assert fhb["block_start_at"] == "2026-04-30T10:30:00+00:00"
    assert fhb["seven_day_pct_at_block_start"] == 60.0
    # Delta = current_used_pct - p_start = 66.7 - 60.0 = 6.7
    assert fhb["seven_day_pct_delta_pp"] == pytest.approx(6.7, abs=1e-9)
    assert fhb["crossed_seven_day_reset"] is False


def test_block_window_mismatch_returns_none(ctx):
    """When the latest snapshot's window_key has no block row → None."""
    ns, conn = ctx
    _seed_block(conn, key=1777577400, start_iso="2026-04-30T05:30:00+00:00",
                p_start=58.0, p_end=60.0)
    # Latest snapshot points at a DIFFERENT key.
    _seed_snapshot(conn, used_pct=66.7, key=1777595400,
                   captured="2026-04-30T11:00:00+00:00")

    fhb = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=66.7, now_utc=_PINNED_NOW,
    )
    assert fhb is None


def test_crossed_reset_uses_post_reset_anchor(ctx):
    """Crossed-reset block: delta is recomputed from the first post-reset
    snapshot in the block, NOT suppressed (NOT None). This lets the panel
    surface "⚡ Δ +Xpp this block" — informative — instead of "⚡ reset"
    (which hid the actually useful number)."""
    ns, conn = ctx
    # Block straddles the natural boundary at ``2026-04-30T10:45``.
    _seed_block(conn, key=1777595400, start_iso="2026-04-30T10:30:00+00:00",
                p_start=95.0, p_end=5.0, crossed=1)
    # Pre-reset snapshot (still in OLD week — different week_start_at).
    _seed_snapshot(
        conn, used_pct=95.0, key=1777595400,
        captured="2026-04-30T10:40:00+00:00",
        week_start_date="2026-04-23", week_end_date="2026-04-30",
        week_start_at="2026-04-23T05:00:00+00:00",
    )
    # First post-reset snapshot — drops to 0%, NEW week_start_at.
    _seed_snapshot(
        conn, used_pct=0.0, key=1777595400,
        captured="2026-04-30T10:50:00+00:00",
        week_start_date="2026-04-30", week_end_date="2026-05-07",
        week_start_at="2026-04-30T05:00:00+00:00",
    )
    # Latest snapshot (also post-reset) — current 7d% = 5%.
    _seed_snapshot(
        conn, used_pct=5.0, key=1777595400,
        captured="2026-04-30T11:00:00+00:00",
        week_start_date="2026-04-30", week_end_date="2026-05-07",
        week_start_at="2026-04-30T05:00:00+00:00",
    )

    fhb = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=5.0, now_utc=_PINNED_NOW,
    )
    assert fhb is not None
    assert fhb["crossed_seven_day_reset"] is True
    # Pre-reset block-start anchor stays in the envelope so consumers
    # still know the original block start; the React panel reads the
    # delta only.
    assert fhb["seven_day_pct_at_block_start"] == 95.0
    # Delta is computed against the FIRST post-reset snapshot's
    # weekly_percent (0.0), NOT the pre-reset block-start anchor:
    # 5.0 - 0.0 = 5.0pp.
    assert fhb["seven_day_pct_delta_pp"] == pytest.approx(5.0, abs=1e-9)


def test_now_utc_filter_excludes_future_snapshot(ctx):
    """A snapshot captured AFTER ``now_utc`` must be ignored, even if it's
    the absolute-newest row. Regression for as-of/CCTALLY_AS_OF: dashboard
    envelope was previously selecting the absolute-newest snapshot's
    five_hour_window_key, so a future snapshot dragged a future block's
    delta into a past-pinned envelope.
    """
    ns, conn = ctx
    # Earlier block + snapshot — both before pinned now.
    _seed_block(conn, key=1777577400, start_iso="2026-04-30T05:30:00+00:00",
                p_start=58.0, p_end=60.0)
    _seed_snapshot(conn, used_pct=60.0, key=1777577400,
                   captured="2026-04-30T06:00:00+00:00")
    # Future block + snapshot — both after pinned now.
    _seed_block(conn, key=1777595400, start_iso="2026-04-30T10:30:00+00:00",
                p_start=80.0, p_end=85.0)
    _seed_snapshot(conn, used_pct=85.0, key=1777595400,
                   captured="2026-04-30T11:00:00+00:00")

    pinned = dt.datetime(2026, 4, 30, 6, 30, tzinfo=dt.timezone.utc)
    fhb = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=60.0, now_utc=pinned,
    )
    assert fhb is not None
    # Earlier block — not the absolute-newest one.
    assert fhb["block_start_at"] == "2026-04-30T05:30:00+00:00"
    assert fhb["seven_day_pct_at_block_start"] == 58.0


def test_null_block_start_pct_suppresses_delta(ctx):
    ns, conn = ctx
    _seed_block(conn, key=1777595400, start_iso="2026-04-30T10:30:00+00:00",
                p_start=None, p_end=64.0)
    _seed_snapshot(conn, used_pct=66.7, key=1777595400,
                   captured="2026-04-30T11:00:00+00:00")

    fhb = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=66.7, now_utc=_PINNED_NOW,
    )
    assert fhb is not None
    assert fhb["seven_day_pct_at_block_start"] is None
    assert fhb["seven_day_pct_delta_pp"] is None


def _seed_credit_event(
    conn: sqlite3.Connection,
    *,
    key: int,
    effective_iso: str,
    prior_pct: float,
    post_pct: float,
    detected_iso: str | None = None,
) -> int:
    """Insert a ``five_hour_reset_events`` row for ``key``.

    Mirrors the live-write shape in
    ``bin/_cctally_record.py`` (Spec §3.1 schema). Returns the row id.
    """
    if detected_iso is None:
        detected_iso = effective_iso
    cur = conn.execute(
        """
        INSERT INTO five_hour_reset_events
            (detected_at_utc, five_hour_window_key, prior_percent,
             post_percent, effective_reset_at_utc)
        VALUES (?, ?, ?, ?, ?)
        """,
        (detected_iso, key, prior_pct, post_pct, effective_iso),
    )
    conn.commit()
    return int(cur.lastrowid)


def _seed_five_hour_milestone(
    conn: sqlite3.Connection,
    *,
    block_id: int,
    key: int,
    threshold: int,
    captured_at: str,
    cost_usd: float = 1.0,
    reset_event_id: int = 0,
    usage_snapshot_id: int = 0,
):
    """Insert a ``five_hour_milestones`` row. Mirrors live INSERT
    shape at ``bin/_cctally_record.py:1077`` (Site C).
    """
    conn.execute(
        """
        INSERT INTO five_hour_milestones (
            block_id, five_hour_window_key, percent_threshold,
            captured_at_utc, usage_snapshot_id, block_cost_usd,
            reset_event_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (block_id, key, threshold, captured_at, usage_snapshot_id,
         cost_usd, reset_event_id),
    )
    conn.commit()


def test_block_envelope_populates_credits_when_event_row_exists(ctx):
    """Round-3 Item 4b: ``_select_current_block_for_envelope`` returns
    ``credits[]`` populated from ``five_hour_reset_events`` when a
    credit event row exists for the active window.

    Asserts the envelope shape downstream consumers (panel chip +
    modal divider) depend on — `effective_reset_at_utc`,
    `prior_percent`, `post_percent`, `delta_pp` all present and
    correctly typed (float for the percents, rounded delta_pp).
    """
    ns, conn = ctx
    key = 1777595400
    _seed_block(conn, key=key, start_iso="2026-04-30T10:30:00+00:00",
                p_start=60.0, p_end=64.0)
    _seed_snapshot(conn, used_pct=66.7, key=key,
                   captured="2026-04-30T11:00:00+00:00")
    # One in-place credit during the active block: 28% → 8% drop.
    _seed_credit_event(
        conn,
        key=key,
        effective_iso="2026-04-30T11:10:00+00:00",
        prior_pct=28.0,
        post_pct=8.0,
    )

    fhb = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=66.7, now_utc=_PINNED_NOW,
    )
    assert fhb is not None
    assert "credits" in fhb, "envelope MUST carry credits key"
    assert isinstance(fhb["credits"], list)
    assert len(fhb["credits"]) == 1
    c = fhb["credits"][0]
    assert c["effective_reset_at_utc"] == "2026-04-30T11:10:00+00:00"
    assert c["prior_percent"] == pytest.approx(28.0, abs=1e-9)
    assert c["post_percent"] == pytest.approx(8.0, abs=1e-9)
    assert c["delta_pp"] == pytest.approx(-20.0, abs=1e-9)


def test_block_envelope_credits_empty_when_no_event(ctx):
    """Sanity: ``credits[]`` is an empty list (not missing key) when no
    ``five_hour_reset_events`` row exists for the window — keeps the
    downstream React conditionals (``Array.isArray(credits) &&
    credits.length > 0``) stable across pre/post-v1.7.x DBs.
    """
    ns, conn = ctx
    key = 1777595400
    _seed_block(conn, key=key, start_iso="2026-04-30T10:30:00+00:00",
                p_start=60.0, p_end=64.0)
    _seed_snapshot(conn, used_pct=66.7, key=key,
                   captured="2026-04-30T11:00:00+00:00")

    fhb = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=66.7, now_utc=_PINNED_NOW,
    )
    assert fhb is not None
    assert fhb.get("credits") == [], "credits MUST be [] not missing"


def test_block_envelope_credits_chain_in_ascending_order(ctx):
    """Stacked credits across distinct 10-min slots emit multiple
    ``credits[]`` entries ordered by ``effective_reset_at_utc`` ASC
    (envelope contract; clients merge with milestones into one
    chronological stream).
    """
    ns, conn = ctx
    key = 1777595400
    _seed_block(conn, key=key, start_iso="2026-04-30T10:30:00+00:00",
                p_start=60.0, p_end=64.0)
    _seed_snapshot(conn, used_pct=66.7, key=key,
                   captured="2026-04-30T11:00:00+00:00")
    # Two credit events in distinct 10-min slots (spec §2.3).
    _seed_credit_event(conn, key=key,
                       effective_iso="2026-04-30T11:10:00+00:00",
                       prior_pct=28.0, post_pct=8.0)
    _seed_credit_event(conn, key=key,
                       effective_iso="2026-04-30T11:30:00+00:00",
                       prior_pct=22.0, post_pct=2.0)

    fhb = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=66.7, now_utc=_PINNED_NOW,
    )
    assert fhb is not None
    credits = fhb["credits"]
    assert len(credits) == 2
    # Ascending order.
    assert credits[0]["effective_reset_at_utc"] < credits[1]["effective_reset_at_utc"]
    assert credits[0]["delta_pp"] == pytest.approx(-20.0, abs=1e-9)
    assert credits[1]["delta_pp"] == pytest.approx(-20.0, abs=1e-9)


# ── #834 S1 (#836) Gate A R5: the internal-field strip, asserted ─────────
#
# `_five_hour_block_wire` and `_INTERNAL_BLOCK_KEYS` strip `_block_id` and
# `_account_key` at the single publication site, and nothing asserted it. #341's
# R8 rule — no account decoration reaches a client below two real accounts —
# therefore rested on one call site with nothing to catch a second internal
# field. These tests are that net.

#: A distinctive account value, so a scan for it cannot collide with an ordinary
#: word appearing in some unrelated envelope string.
_R5_ACCOUNT = "acct-sentinel-7f3c91"

#: The six keys `current_week.five_hour_block` has published since spec §4.1.
#: Frozen deliberately: the wire shape of this object is what a pre-#836 client
#: parses, and adding to it is a client-visible change rather than an internal one.
_R5_PUBLISHED_BLOCK_KEYS = {
    "block_start_at", "five_hour_window_key", "seven_day_pct_at_block_start",
    "seven_day_pct_delta_pp", "crossed_seven_day_reset", "credits",
}


def _r5_seed(ns, conn, *, account_key=_R5_ACCOUNT):
    """One snapshot, one open block and one five-hour milestone, all stamped with
    ``account_key``, positioned so the envelope selector accepts the block.
    Returns ``(window_key, block_id, snapshot_id)``."""
    start_iso = "2026-04-30T10:30:00+00:00"
    resets_iso = "2026-04-30T15:30:00+00:00"
    key = ns["_canonical_5h_window_key"](
        int(dt.datetime.fromisoformat(resets_iso).timestamp()))
    cur = conn.execute(
        """
        INSERT INTO weekly_usage_snapshots (
            week_start_date, week_end_date, captured_at_utc, week_start_at,
            week_end_at, weekly_percent, five_hour_percent,
            five_hour_window_key, account_key, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
        """,
        ("2026-04-27", "2026-05-04", "2026-04-30T11:00:00Z",
         "2026-04-27T00:00:00+00:00", "2026-05-04T00:00:00+00:00",
         66.7, 30.0, key, account_key),
    )
    snapshot_id = int(cur.lastrowid)
    cur = conn.execute(
        """
        INSERT INTO five_hour_blocks (
            five_hour_window_key, five_hour_resets_at, block_start_at,
            first_observed_at_utc, last_observed_at_utc,
            final_five_hour_percent, seven_day_pct_at_block_start,
            seven_day_pct_at_block_end, crossed_seven_day_reset, is_closed,
            created_at_utc, last_updated_at_utc, account_key
        ) VALUES (?, ?, ?, ?, ?, 30.0, 60.0, 66.7, 0, 0, ?, ?, ?)
        """,
        (key, resets_iso, start_iso, start_iso, start_iso, start_iso,
         start_iso, account_key),
    )
    block_id = int(cur.lastrowid)
    conn.execute(
        """
        INSERT INTO five_hour_milestones (
            block_id, five_hour_window_key, percent_threshold,
            captured_at_utc, usage_snapshot_id, block_cost_usd,
            reset_event_id, account_key
        ) VALUES (?, ?, 25, '2026-04-30T11:00:00+00:00', ?, 1.5, 0, ?)
        """,
        (block_id, key, snapshot_id, account_key),
    )
    conn.commit()
    return key, block_id, snapshot_id


def _r5_strings(obj):
    """Every string reachable in ``obj``, keys included."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _r5_strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _r5_strings(v)
    elif isinstance(obj, str):
        yield obj


def test_836_the_published_block_key_set_is_exactly_the_published_keys(ctx):
    """The published `current_week.five_hour_block` carries the six spec §4.1 keys
    and nothing else, and no underscore-prefixed key survives publication.

    The second assertion is the one that matters for a FUTURE internal field:
    every private key the selector emits must be named in `_INTERNAL_BLOCK_KEYS`,
    so adding a third selector field without extending the strip fails here rather
    than reaching a client."""
    ns, conn = ctx
    _r5_seed(ns, conn)
    selected = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=66.7, now_utc=_PINNED_NOW)
    assert selected is not None, "the fixture must produce a selectable block"

    import _cctally_dashboard_envelope as env
    private = {k for k in selected if k.startswith("_")}
    assert private, "non-vacuity: the selector does carry internal fields"
    assert private <= set(env._INTERNAL_BLOCK_KEYS), (
        f"the selector emits internal fields the strip does not name: "
        f"{sorted(private - set(env._INTERNAL_BLOCK_KEYS))}")

    wire = env._five_hour_block_wire(selected)
    assert set(wire) == _R5_PUBLISHED_BLOCK_KEYS, (
        f"the published block's wire shape changed: "
        f"{sorted(set(wire) ^ _R5_PUBLISHED_BLOCK_KEYS)}")
    assert not [k for k in wire if k.startswith("_")]
    # The caller's dict keeps its selectors, because the live milestone read runs
    # off the same object.
    assert private <= set(selected)


def test_836_a_single_account_store_leaks_no_account_key_to_a_client(ctx):
    """#341's R8 rule: no account decoration reaches a client below two real
    accounts. The selector now READS an account key, so the question is whether it
    publishes one — asserted over every string reachable in the two surfaces this
    change added, rather than over the one key name the strip happens to use."""
    import _cctally_dashboard_envelope as env
    ns, conn = ctx
    _r5_seed(ns, conn)
    selected = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=66.7, now_utc=_PINNED_NOW)
    assert _R5_ACCOUNT in set(_r5_strings(selected)), (
        "non-vacuity: the selector does carry the account internally")

    wire = env._five_hour_block_wire(selected)
    assert _R5_ACCOUNT not in set(_r5_strings(wire)), (
        "the published block carries the account key")

    milestones = ns["_load_five_hour_milestones"](
        conn, block_id=int(selected["_block_id"]))
    assert milestones, "non-vacuity: the milestone read returned rows"
    assert _R5_ACCOUNT not in set(_r5_strings(milestones)), (
        "the published milestone rows carry the account key")


def test_836_the_server_publishes_the_effective_field_on_three_surfaces(ctx):
    """The acceptance table names four additive fields. Only the CLI one was
    asserted; these are the three dashboard ones, each taken from the SERVER
    function that produces it rather than supplied by hand.

    Live `current_week.five_hour_milestones` comes from
    `_tui_build_five_hour_milestones`; `sources.claude.quota.five_hour_milestones`
    comes from `_tui_project_claude_source_data`, which copies the live rows;
    historical `blocks[].milestones` comes from
    `_cctally_milestone_history._build_blocks`."""
    import _cctally_milestone_history as mh
    import _cctally_tui as tui
    ns, conn = ctx
    _key, block_id, _snapshot_id = _r5_seed(ns, conn)

    live = tui._tui_build_five_hour_milestones(conn, _key, block_id=block_id)
    assert len(live) == 1
    assert live[0]["effective_seven_day_pct_at_crossing"] == pytest.approx(66.7)

    projected = tui._tui_project_claude_source_data(
        {"current_week": {"five_hour_milestones": live}})
    source_rows = projected["quota"]["five_hour_milestones"]
    assert len(source_rows) == 1
    assert source_rows[0]["effective_seven_day_pct_at_crossing"] == (
        pytest.approx(66.7)), (
        "the Claude source bundle dropped the additive field on its copy")

    historical = mh._build_blocks(
        conn, "2026-04-27T00:00:00+00:00", "2026-05-04T00:00:00+00:00")
    assert len(historical) == 1
    hist_ms = historical[0]["milestones"]
    assert len(hist_ms) == 1
    assert hist_ms[0]["effective_seven_day_pct_at_crossing"] == (
        pytest.approx(66.7))


# ── #834 S1 (#836) Gate A R6: the block selection is DETERMINISTIC ───────


def _register_839_accounts(conn):
    conn.executemany(
        "INSERT INTO accounts (account_key, provider, natural_id) "
        "VALUES (?, 'claude', ?)",
        [("alice", "alice"), ("zbob", "zbob")],
    )
    conn.commit()


def test_839_decorated_live_block_publishes_its_account_identity(ctx):
    ns, conn = ctx
    import _cctally_dashboard_envelope as env

    _register_839_accounts(conn)
    key = 1777595400
    _seed_839_snapshot(conn, "alice", 17.0, key,
                       "2026-04-30T11:00:00Z")
    _seed_839_snapshot(conn, "zbob", 23.0, key,
                       "2026-04-30T11:00:00Z")
    _seed_839_block(conn, "alice", key, start_pct=10.0)
    _seed_839_block(conn, "zbob", key, start_pct=20.0)

    selected = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=23.0, now_utc=_PINNED_NOW,
        account_key="zbob")
    assert selected is not None and selected["_account_key"] == "zbob"
    wire = env._five_hour_block_wire(selected)
    assert wire["account_key"] == "zbob"
    assert not [key for key in wire if key.startswith("_")]


def _seed_839_snapshot(conn, account, percent, key, captured, *, held=0,
                       five_hour_percent=12.0, resets_at=None,
                       observation_id=None):
    """``observation_id`` (#1018 twin) also gives the row an originating
    observation: an eligible `claude_weekly_observation_index` row of the
    same reading, so the Current Week card's freshness has its confirmation
    (captured with the row, in the row's provider window)."""
    conn.execute(
        "INSERT INTO weekly_usage_snapshots "
        "(week_start_date, week_end_date, week_start_at, week_end_at, "
        " captured_at_utc, weekly_percent, five_hour_percent, "
        " five_hour_window_key, five_hour_resets_at, weekly_observation_held, "
        " account_key, payload_json, journal_id) "
        "VALUES ('2026-04-27', '2026-05-04', "
        " '2026-04-27T00:00:00+00:00', '2026-05-04T00:00:00+00:00', "
        " ?, ?, ?, ?, ?, ?, ?, '{}', ?)",
        (captured, percent, five_hour_percent, key, resets_at, held, account,
         None if observation_id is None else f"sa:{observation_id}"),
    )
    if observation_id is not None:
        import _lib_oauth_samples
        conn.execute(
            "INSERT INTO claude_weekly_observation_index (observation_id,"
            " account_key, captured_at_utc, weekly_percent,"
            " weekly_resets_at_utc, weekly_reading_genuine,"
            " weekly_freshness_eligible)"
            " VALUES (?, ?, ?, ?, '2026-05-04T00:00:00Z', 1, 1)",
            (observation_id, account,
             _lib_oauth_samples.canonical_instant(captured), percent))
    conn.commit()


def _seed_839_block(conn, account, key, *, crossed=0, start_pct=20.0):
    cur = conn.execute(
        "INSERT INTO five_hour_blocks "
        "(five_hour_window_key, five_hour_resets_at, block_start_at, "
        " first_observed_at_utc, last_observed_at_utc, "
        " final_five_hour_percent, seven_day_pct_at_block_start, "
        " crossed_seven_day_reset, is_closed, created_at_utc, "
        " last_updated_at_utc, account_key) "
        "VALUES (?, '2026-04-30T15:30:00+00:00', "
        " '2026-04-30T10:30:00+00:00', '2026-04-30T10:30:00+00:00', "
        " '2026-04-30T11:00:00+00:00', 12.0, ?, ?, 0, "
        " '2026-04-30T11:00:00+00:00', '2026-04-30T11:00:00+00:00', ?)",
        (key, start_pct, crossed, account),
    )
    conn.commit()
    return int(cur.lastrowid)


@pytest.mark.parametrize("order", [("zbob", "alice"), ("alice", "zbob")])
def test_839_current_week_owns_its_block_credit_and_milestones(ctx, order):
    ns, conn = ctx
    import _cctally_tui as tui
    import _cctally_dashboard_envelope as env

    key = 1777595400
    _register_839_accounts(conn)
    # Bob's snapshot is older; the displayed non-held weekly reading is Alice's.
    _seed_839_snapshot(conn, "zbob", 81.0, key, "2026-04-30T10:59:00Z",
                       five_hour_percent=81.0)
    _seed_839_snapshot(conn, "alice", 23.0, key, "2026-04-30T11:00:00Z",
                       five_hour_percent=13.0)
    ids = {account: _seed_839_block(conn, account, key,
                                   start_pct=70.0 if account == "zbob" else 20.0)
           for account in order}
    for account in order:
        pct = 80 if account == "zbob" else 13
        conn.execute(
            "INSERT INTO five_hour_reset_events "
            "(detected_at_utc, effective_reset_at_utc, five_hour_window_key, "
            " prior_percent, post_percent, account_key) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("2026-04-30T11:10:00Z", "2026-04-30T11:10:00Z", key,
             pct + 20.0, float(pct), account),
        )
        conn.execute(
            "INSERT INTO five_hour_milestones "
            "(block_id, five_hour_window_key, percent_threshold, "
            " captured_at_utc, usage_snapshot_id, account_key) "
            "VALUES (?, ?, ?, '2026-04-30T11:00:00Z', 0, ?)",
            (ids[account], key, pct, account),
        )
    conn.commit()
    assert ids[order[0]] < ids[order[1]]
    assert conn.execute("SELECT COUNT(*) FROM five_hour_blocks").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM five_hour_reset_events").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM five_hour_milestones").fetchone()[0] == 2

    cw = tui._tui_build_current_week(conn, _PINNED_NOW, skip_sync=True)
    assert cw is not None and cw.used_pct == 23.0
    assert cw.five_hour_block is not None
    block = cw.five_hour_block
    assert block["_account_key"] == "alice"
    assert block["_block_id"] == ids["alice"]
    assert block["seven_day_pct_at_block_start"] == 20.0
    assert block["seven_day_pct_delta_pp"] == 3.0
    assert [c["post_percent"] for c in block["credits"]] == [13.0]
    milestones = tui._tui_build_five_hour_milestones(
        conn, key, block["_account_key"], block_id=block["_block_id"])
    assert [m["percent_threshold"] for m in milestones] == [13]
    assert "_account_key" not in env._five_hour_block_wire(block)


def test_839_held_other_account_does_not_choose_its_window(ctx):
    ns, conn = ctx
    import _cctally_tui as tui

    key = 1777595400
    other_key = key + 600
    _register_839_accounts(conn)
    _seed_839_snapshot(conn, "alice", 23.0, key, "2026-04-30T11:00:00Z")
    _seed_839_snapshot(conn, "zbob", 81.0, other_key,
                       "2026-04-30T11:05:00Z", held=1,
                       five_hour_percent=90.0,
                       resets_at="2026-04-30T16:00:00+00:00")
    _seed_839_snapshot(conn, "alice", 23.0, key,
                       "2026-04-30T11:04:00Z", held=1,
                       five_hour_percent=17.0,
                       resets_at="2026-04-30T15:30:00+00:00")
    alice_id = _seed_839_block(conn, "alice", key)
    _seed_839_block(conn, "zbob", other_key, start_pct=70.0)
    cw = tui._tui_build_current_week(conn, _PINNED_NOW, skip_sync=True)
    assert cw is not None and cw.used_pct == 23.0
    assert cw.five_hour_pct == 17.0
    assert cw.five_hour_resets_at == dt.datetime(
        2026, 4, 30, 15, 30, tzinfo=dt.timezone.utc)
    assert cw.five_hour_block is not None
    assert cw.five_hour_block["_block_id"] == alice_id


def test_839_missing_weekly_account_block_does_not_borrow_other_account(ctx):
    ns, conn = ctx
    import _cctally_tui as tui

    key = 1777595400
    _register_839_accounts(conn)
    _seed_839_snapshot(conn, "zbob", 81.0, key, "2026-04-30T10:59:00Z")
    _seed_839_snapshot(conn, "alice", 23.0, key, "2026-04-30T11:00:00Z")
    _seed_839_block(conn, "zbob", key, start_pct=70.0)
    cw = tui._tui_build_current_week(conn, _PINNED_NOW, skip_sync=True)
    assert cw is not None and cw.used_pct == 23.0
    assert cw.five_hour_block is None
    assert ns["_select_current_block_for_envelope"](
        conn, current_used_pct=23.0, now_utc=_PINNED_NOW) is None


def test_839_one_real_account_does_not_borrow_unattributed_block(ctx):
    ns, conn = ctx
    import _cctally_tui as tui

    key = 1777595400
    conn.execute(
        "INSERT INTO accounts (account_key, provider, natural_id) "
        "VALUES ('alice', 'claude', 'alice')")
    _seed_839_snapshot(conn, "unattributed", 81.0, key,
                       "2026-04-30T10:59:00Z")
    _seed_839_snapshot(conn, "alice", 23.0, key,
                       "2026-04-30T11:00:00Z")
    _seed_839_block(conn, "unattributed", key, start_pct=70.0)
    alice_id = _seed_839_block(conn, "alice", key, start_pct=20.0)
    for account, post in (("unattributed", 80.0), ("alice", 13.0)):
        conn.execute(
            "INSERT INTO five_hour_reset_events "
            "(detected_at_utc, effective_reset_at_utc, five_hour_window_key, "
            " prior_percent, post_percent, account_key) "
            "VALUES ('2026-04-30T11:10:00Z', '2026-04-30T11:10:00Z', "
            " ?, ?, ?, ?)",
            (key, post + 20.0, post, account),
        )
    conn.commit()

    cw = tui._tui_build_current_week(conn, _PINNED_NOW, skip_sync=True)
    assert cw is not None and cw.used_pct == 23.0
    assert cw.five_hour_block is not None
    assert cw.five_hour_block["_block_id"] == alice_id
    assert cw.five_hour_block["_account_key"] == "alice"
    assert [c["post_percent"] for c in cw.five_hour_block["credits"]] == [13.0]


def test_839_crossed_reset_anchor_excludes_held_and_other_account(ctx):
    ns, conn = ctx
    _register_839_accounts(conn)
    key = 1777595400
    _seed_839_snapshot(conn, "alice", 95.0, key,
                       "2026-04-30T10:31:00Z", held=1)
    _seed_839_snapshot(conn, "zbob", 70.0, key,
                       "2026-04-30T10:32:00Z")
    _seed_839_snapshot(conn, "alice", 3.0, key,
                       "2026-04-30T10:40:00Z")
    _seed_839_snapshot(conn, "alice", 9.0, key,
                       "2026-04-30T11:00:00Z")
    _seed_839_block(conn, "zbob", key, crossed=1, start_pct=88.0)
    alice_id = _seed_839_block(conn, "alice", key, crossed=1, start_pct=95.0)
    block = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=9.0, now_utc=_PINNED_NOW,
        account_key="alice")
    assert block is not None and block["_block_id"] == alice_id
    assert block["crossed_seven_day_reset"] is True
    assert block["seven_day_pct_delta_pp"] == 6.0


def test_836_the_block_selection_is_ordered_and_limited(ctx):
    """A multi-account selector names the weekly account despite lower other id."""
    import inspect
    import _cctally_dashboard_envelope as env
    ns, conn = ctx

    start_iso = "2026-04-30T10:30:00+00:00"
    resets_iso = "2026-04-30T15:30:00+00:00"
    key = ns["_canonical_5h_window_key"](
        int(dt.datetime.fromisoformat(resets_iso).timestamp()))
    _register_839_accounts(conn)
    _seed_839_snapshot(conn, "alice", 66.7, key, "2026-04-30T11:00:00Z")
    # Seeded so rowid order and account-name order DISAGREE, or the test could
    # not tell a rowid order from an alphabetical one.
    ids = {}
    for account in ("zbob", "alice"):
        cur = conn.execute(
            """
            INSERT INTO five_hour_blocks (
                five_hour_window_key, five_hour_resets_at, block_start_at,
                first_observed_at_utc, last_observed_at_utc,
                final_five_hour_percent, seven_day_pct_at_block_start,
                seven_day_pct_at_block_end, crossed_seven_day_reset, is_closed,
                created_at_utc, last_updated_at_utc, account_key
            ) VALUES (?, ?, ?, ?, ?, 30.0, 60.0, 66.7, 0, 0, ?, ?, ?)
            """,
            (key, resets_iso, start_iso, start_iso, start_iso, start_iso,
             start_iso, account),
        )
        ids[account] = int(cur.lastrowid)
    conn.commit()
    assert ids["zbob"] < ids["alice"], "the fixture must disagree on the two orders"

    first = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=66.7, now_utc=_PINNED_NOW,
        account_key="alice")
    second = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=66.7, now_utc=_PINNED_NOW,
        account_key="alice")
    assert first is not None
    assert first["_block_id"] == second["_block_id"] == ids["alice"], (
        "the current weekly account must win even when another block has "
        "the lower id")

    source = inspect.getsource(env._select_current_block_for_envelope)
    # Bounded to the block query's own SQL literal. Slicing to the end of the
    # function would pick up the `five_hour_reset_events` credits query below it,
    # which has always carried an ORDER BY — the assertion would then pass
    # whatever the block query says.
    #
    # The slice is bound to the SQL LITERALS rather than to the first textual
    # occurrence of `FROM five_hour_blocks` in the function (Gate A S5 item 7).
    #
    # THIS IS ROBUSTNESS WORK AND NOT A REPAIR OF AN OBSERVED DEFECT, which is how
    # it differs from every other change in the commit that made it. It passes both
    # before and after: at the time it was written no comment or docstring above the
    # query mentioned the table, so the earlier first-occurrence form sliced
    # correctly and the assertions below were already made about the query. What it
    # forecloses is a FUTURE shape — a comment naming `FROM five_hour_blocks` above
    # the query would move the slice silently, and the assertions would then be made
    # about prose while still passing. No such comment exists in the function today,
    # checked rather than assumed: the first occurrence of that phrase outside the
    # docstring is still inside the query literal itself. So the guard remains
    # prospective, and calling it a mutation-verified repair would be false.
    #
    # The docstring is removed by identity, every remaining triple-quoted literal in
    # the body is a query, and exactly one of them must name the table — so a second
    # block query appearing later fails here loudly instead of being ignored.
    doc = env._select_current_block_for_envelope.__doc__
    body = source.replace(doc, "", 1) if doc else source
    block_queries = [
        q for q in re.findall(r'"""(.*?)"""', body, re.DOTALL)
        if "FROM five_hour_blocks" in q
    ]
    assert len(block_queries) == 1, (
        "expected exactly one SQL literal selecting from five_hour_blocks, "
        f"found {len(block_queries)}")
    block_query = block_queries[0]
    assert "ORDER BY" in block_query, (
        "the block selection leaves the row order to the query planner")
    assert "LIMIT 1" in block_query, (
        "the block selection takes fetchone() off an unlimited result set")


# ── #834 S1 (#835) Gate A R8 T3: the third consumer of the two derived axes ──
#
# `cmd_five_hour_blocks` and `cmd_five_hour_breakdown` were made credit-aware in
# Gate A S1. `_select_current_block_for_envelope` reads
# `seven_day_pct_at_block_start` raw from the same column, publishes it, and
# derives `seven_day_pct_delta_pp` from it, so a credited store published both the
# retired value and a burn nobody observed.
#
# NEITHER FIELD IS RENDERED BY ANY CLIENT TODAY. Both appear in
# `dashboard/web/src/types/envelope.ts` and in one vitest module, and
# `seven_day_pct_delta_pp` does not occur in the built bundle at all; the TUI reads
# only `credits`, `five_hour_window_key`, `_account_key` and `_block_id` off this
# dict. So this is a defect on a published MACHINE surface and it is fixed because
# the marginal cost is one call site — not because a rendered element was wrong.


def _r8_credited_envelope_store(ns, conn, *, stored_start, floor_pct=63.0):
    """A credited week whose live block carries ``stored_start`` on both axes."""
    key = 1777595400
    conn.execute(
        "INSERT INTO weekly_credit_floors (week_start_date, effective_at_utc, "
        " observed_pre_credit_pct, applied_at_utc, account_key) "
        "VALUES (?, ?, ?, ?, 'unattributed')",
        ("2026-04-25", "2026-04-30T09:00:00+00:00", floor_pct,
         "2026-04-30T09:00:00+00:00"),
    )
    _seed_block(conn, key=key, start_iso="2026-04-30T10:30:00+00:00",
                p_start=stored_start, p_end=stored_start)
    # The block's observation stamps are its start instant, which is after the
    # 09:00 floor, so both axes are post-floor replays of the retired value.
    _seed_snapshot(conn, used_pct=20.0, key=key,
                   captured="2026-04-30T11:00:00+00:00",
                   week_start_at="2026-04-25T00:00:00+00:00")
    conn.execute("UPDATE weekly_usage_snapshots SET week_end_at = ?",
                 ("2026-05-02T00:00:00+00:00",))
    conn.commit()
    return key


def test_840_the_envelope_publishes_a_credited_blocks_stored_start(ctx):
    """#840 (spec section 4.8). The shared helper
    `_credit_aware_block_weekly_axes` returns a block's STORED axes now that
    the retirement band is removed, so the envelope publishes the stored start
    (63.0) and the delta derived from it (`20.0 - 63.0 = -43.0`pp). A stale
    replica already in a store is corrected by `retract` (residual R8)."""
    ns, conn = ctx
    _r8_credited_envelope_store(ns, conn, stored_start=63.0)

    block = dict(conn.execute(
        "SELECT * FROM five_hour_blocks LIMIT 1").fetchone())
    assert ns["_credit_aware_block_weekly_axes"](
        conn, block, now_utc=_PINNED_NOW) == (63.0, 63.0)

    fhb = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=20.0, now_utc=_PINNED_NOW)
    assert fhb is not None
    assert fhb["seven_day_pct_at_block_start"] == pytest.approx(63.0)
    assert fhb["seven_day_pct_delta_pp"] == pytest.approx(-43.0, abs=1e-9)


def test_840_the_envelopes_crossed_delta_uses_its_post_reset_anchor(ctx):
    """On the crossed path `p_anchor` is overwritten from a capture-time
    snapshot read, so the published start is the stored 63.0 while the delta
    is measured from the 11:00 snapshot's own 20.0."""
    ns, conn = ctx
    key = _r8_credited_envelope_store(ns, conn, stored_start=63.0)
    conn.execute("UPDATE five_hour_blocks SET crossed_seven_day_reset = 1")
    conn.commit()

    fhb = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=20.0, now_utc=_PINNED_NOW)
    assert fhb is not None
    assert fhb["seven_day_pct_at_block_start"] == pytest.approx(63.0)
    assert fhb["crossed_seven_day_reset"] is True
    assert fhb["seven_day_pct_delta_pp"] == pytest.approx(0.0, abs=1e-9)
    assert key == fhb["five_hour_window_key"]


def test_835_r8_an_uncredited_envelope_store_is_byte_stable(ctx):
    """The uncredited control for this surface: the envelope publishes the
    stored value and the delta derived from it."""
    ns, conn = ctx
    _seed_block(conn, key=1777595400, start_iso="2026-04-30T10:30:00+00:00",
                p_start=60.0, p_end=64.0)
    _seed_snapshot(conn, used_pct=66.7, key=1777595400,
                   captured="2026-04-30T11:00:00+00:00",
                   week_start_at="2026-04-25T00:00:00+00:00")

    fhb = ns["_select_current_block_for_envelope"](
        conn, current_used_pct=66.7, now_utc=_PINNED_NOW)
    assert fhb is not None
    assert fhb["seven_day_pct_at_block_start"] == pytest.approx(60.0)
    assert fhb["seven_day_pct_delta_pp"] == pytest.approx(6.7, abs=1e-9)


# ── #836: the live weekly milestones and credit segment share the account ──
#
# #839 bound the live block, its 5h milestones and its 5h credits to the
# account that supplied the displayed weekly percentage. The weekly milestone
# list published beside them (`current_week.milestones`) and the week index's
# current entry still read every account. Detects: a two-account store shows
# the other account's weekly crossings (or none at all, after the other
# account's weekly credit) under this account's headline percentage.


def _seed_836_weekly_milestone(conn, account, threshold, captured, *,
                               reset_event_id=0):
    conn.execute(
        "INSERT INTO percent_milestones "
        "(captured_at_utc, week_start_date, week_end_date, week_start_at, "
        " week_end_at, percent_threshold, cumulative_cost_usd, "
        " marginal_cost_usd, usage_snapshot_id, cost_snapshot_id, "
        " reset_event_id, account_key) "
        "VALUES (?, '2026-04-27', '2026-05-04', '2026-04-27T00:00:00+00:00', "
        " '2026-05-04T00:00:00+00:00', ?, ?, 0.5, 0, 0, ?, ?)",
        (captured, threshold, float(threshold), reset_event_id, account),
    )


def _seed_836_store(conn, order):
    """The D-A store: Alice owns the newest non-held weekly reading (3%) and
    has milestones 1-3 with no reset; Bob shares week 2026-04-27, had an
    in-place weekly credit (a `week_reset_events` row stamped `zbob`) and
    has post-credit milestones 1-5 carrying that reset id. ``order`` is the
    insertion order of the two accounts' rows."""
    key = 1777595400
    _register_839_accounts(conn)
    snaps = {"zbob": (40.0, "2026-04-30T10:59:00Z"),
             "alice": (3.0, "2026-04-30T11:00:00Z")}
    for account in order:
        pct, captured = snaps[account]
        _seed_839_snapshot(conn, account, pct, key, captured)
    cur = conn.execute(
        "INSERT INTO week_reset_events "
        "(detected_at_utc, old_week_end_at, new_week_end_at, "
        " effective_reset_at_utc, account_key) "
        "VALUES ('2026-04-29T09:00:00Z', '2026-05-04T00:00:00+00:00', "
        " '2026-05-04T00:00:00+00:00', '2026-04-29T09:00:00Z', 'zbob')")
    bob_reset = int(cur.lastrowid)
    for account in order:
        if account == "alice":
            for t in (1, 2, 3):
                _seed_836_weekly_milestone(
                    conn, "alice", t, f"2026-04-30T10:0{t}:00Z")
        else:
            for t in (1, 2, 3, 4, 5):
                _seed_836_weekly_milestone(
                    conn, "zbob", t, f"2026-04-29T1{t}:00:00Z",
                    reset_event_id=bob_reset)
    conn.commit()
    return bob_reset


def _836_build(ns, *, precompute=False, now=_PINNED_NOW):
    kwargs = {}
    if precompute:
        kwargs = {"precompute_envelope": True, "runtime_bind": "127.0.0.1"}
    snapshot = ns["_tui_build_snapshot"](
        now_utc=now, skip_sync=True, display_tz_pref_override="utc",
        **kwargs)
    envelope = ns["snapshot_to_envelope"](snapshot, now_utc=now)
    return snapshot, envelope


_ORDERS = pytest.mark.parametrize(
    "order", [("zbob", "alice"), ("alice", "zbob")])


@_ORDERS
def test_836_another_accounts_credit_does_not_reanchor_the_displayed_cycle(
        ctx, order):
    """D-A, cycle start. Detects: `_apply_midweek_reset_override`'s
    account-blind reset read moving Alice's cycle start (and the window her
    spend is summed over) to Bob's credit instant."""
    ns, conn = ctx
    _seed_836_store(conn, order)
    _snap, envelope = _836_build(ns)
    cw = envelope["current_week"]
    assert cw["used_pct"] == 3.0, "non-vacuity: Alice is the displayed account"
    assert cw["week_start_at"] == "2026-04-27T00:00:00Z", (
        "another account's weekly credit re-anchored Alice's cycle")
    assert cw["reset_at_utc"] == "2026-05-04T00:00:00Z"


@_ORDERS
def test_836_live_weekly_milestones_belong_to_the_displayed_account(
        ctx, order):
    """D-A, weekly population. Detects: Bob's post-credit crossings 1-5
    published under Alice's 3% headline."""
    ns, conn = ctx
    _seed_836_store(conn, order)
    _snap, envelope = _836_build(ns)
    cw = envelope["current_week"]
    assert cw["used_pct"] == 3.0
    assert [m["percent"] for m in cw["milestones"]] == [1, 2, 3], (
        "the weekly milestones beside Alice's headline are not Alice's")
    current = [e for e in cw["week_index"] if e["is_current"]]
    assert len(current) == 1
    assert current[0]["milestone_count"] == 3, (
        "the navigator's current cycle counts another account's crossings")
    _assert_836_index_agrees_with_the_card(ns, cw, "alice")


def _assert_836_index_agrees_with_the_card(ns, cw, account, now=_PINNED_NOW):
    """#836 spec 5.5 (R2-2): one identity for card, index and detail. The
    current index entry's start AND end are the card's, and the scoped detail
    the route serves for that key at the same as-of returns the same bounds —
    a single current flag would pass while describing a shorter interval."""
    current = [e for e in cw["week_index"] if e["is_current"]]
    assert len(current) == 1, cw["week_index"]
    entry = current[0]
    assert entry["start_at_utc"] == cw["week_start_at"]
    assert entry["end_at_utc"] == cw["reset_at_utc"]
    conn = ns["open_db"]()
    try:
        detail = ns["build_claude_week_detail"](
            conn, entry["key"], account_key=account, now_utc=now)
    finally:
        conn.close()
    assert detail is not None
    assert detail["is_current"] is True
    assert (detail["start_at_utc"], detail["end_at_utc"]) == (
        cw["week_start_at"], cw["reset_at_utc"])
    assert detail["detail_stamp"] == entry["detail_stamp"]


@_ORDERS
def test_836_the_active_credit_segment_is_the_displayed_accounts(ctx, order):
    """D-A, active segment. Detects: the segment resolved by an account-blind
    `_latest_reset_event_for_end`, which names Bob's credit as Alice's live
    segment and filters her own milestones out."""
    ns, conn = ctx
    _seed_836_store(conn, order)
    snapshot, _envelope = _836_build(ns)
    cw = snapshot.current_week
    assert cw is not None and cw.used_pct == 3.0
    scope = cw.cycle_scope
    assert scope is not None and scope.account_key == "alice"
    assert scope.reset_event_id == 0, "Bob's credit is Alice's active segment"
    assert scope.effective_start_at == "2026-04-27T00:00:00Z"
    assert scope.week_start_date == "2026-04-27"
    assert scope.as_of_utc == "2026-04-30T11:30:00Z"


@_ORDERS
def test_836_the_current_week_publishes_its_account_and_the_source_copies_it(
        ctx, order):
    """U2 / spec 5.1: the decorated card names its account, with no live
    block bound, and the Claude source's `hero.current_week` and
    `quota.current_week` copy the corrected values. Detects: a client with
    no account to label or scope by, or a source projection that publishes
    the merged card."""
    ns, conn = ctx
    _seed_836_store(conn, order)
    snapshot, envelope = _836_build(ns, precompute=True)
    cw = envelope["current_week"]
    assert cw["five_hour_block"] is None, "non-vacuity: no live block"
    assert cw["account_key"] == "alice"
    assert cw["account_label"] == "alice"
    assert [m["percent"] for m in cw["milestones"]] == [1, 2, 3]
    data = snapshot.source_bundle.sources["claude"].data
    for copy in (data["hero"]["current_week"], data["quota"]["current_week"]):
        assert copy["account_key"] == "alice"
        assert copy["account_label"] == "alice"
        assert copy["week_start_at"] == "2026-04-27T00:00:00Z"
        assert copy["used_pct"] == 3.0


def _seed_836_entries(ns, rows):
    """rows = [(msg_id, timestamp, cost_usd_raw, output_tokens, account)]."""
    cache = ns["open_cache_db"]()
    try:
        for msg_id, ts, cost, out, account in rows:
            cache.execute(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, msg_id, "
                " req_id, input_tokens, output_tokens, cache_create_tokens, "
                " cache_read_tokens, cost_usd_raw, account_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"/p/{msg_id}.jsonl", 0, ts, "claude-opus-4-7", msg_id,
                 "r-" + msg_id, 10, out, 0, 0, cost, account))
        cache.commit()
    finally:
        cache.close()


def test_836_card_spend_tokens_and_rate_are_the_displayed_accounts(
        ctx, monkeypatch):
    """D-B / U3. Detects: every account's spend summed into the card and
    divided by the displayed account's percentage; and the consumers that
    copy the card (header `$/1%`, the Projects interval, the current-week
    share panel) inheriting the merged figures."""
    ns, conn = ctx
    _seed_836_store(conn, ("zbob", "alice"))
    _seed_836_entries(ns, [
        ("a1", "2026-04-28T12:00:00Z", 2.0, 100, "alice"),
        ("a2", "2026-04-30T09:00:00Z", 1.0, 50, "alice"),
        ("b1", "2026-04-28T13:00:00Z", 7.0, 700, "zbob"),
        ("b2", "2026-04-30T10:00:00Z", 5.0, 500, "zbob"),
    ])
    import _cctally_dashboard as dash
    seen = {}
    real_projects = dash._build_projects_envelope

    def spy(conn_, current_week=None, *args, **kwargs):
        seen["current_week"] = current_week
        return real_projects(conn_, current_week, *args, **kwargs)

    monkeypatch.setattr(dash, "_build_projects_envelope", spy)
    monkeypatch.setitem(ns, "_build_projects_envelope", spy)
    snapshot, envelope = _836_build(ns, precompute=True)
    cw = envelope["current_week"]
    from _lib_forecast import corrected_percent_point
    divisor = corrected_percent_point(3.0) or 3.0
    assert cw["spent_usd"] == pytest.approx(3.0)
    assert cw["total_tokens"] == 2 * 10 + 100 + 50
    assert cw["dollar_per_pct"] == pytest.approx(3.0 / divisor)
    assert envelope["header"]["dollar_per_pct"] == cw["dollar_per_pct"]
    assert seen.get("current_week") is snapshot.current_week, (
        "non-vacuity: the Projects build received the card")
    import _cctally_dashboard_share as share
    panel = share._build_current_week_share_panel_data({}, snapshot)
    assert panel["kpi_cost_usd"] == pytest.approx(3.0)
    assert panel["week_start_date"] == "2026-04-27"


def test_836_owner_ignores_a_newer_held_row_and_a_future_capture_of_another_window(
        ctx):
    """D-C. Bob's subscription window (2026-04-28T12:00Z..) overlaps
    Alice's and contains the as-of instant; Bob has a NEWER held row and a
    capture after the as-of instant there. Detects: the held-inclusive
    `MAX(captured_at_utc)` window choice selecting Bob's window, so Alice's
    newer non-held reading is never considered."""
    ns, conn = ctx
    key = 1777595400
    _register_839_accounts(conn)
    _seed_839_snapshot(conn, "alice", 3.0, key, "2026-04-30T11:00:00Z")

    def bob(pct, captured, held):
        conn.execute(
            "INSERT INTO weekly_usage_snapshots "
            "(week_start_date, week_end_date, week_start_at, week_end_at, "
            " captured_at_utc, weekly_percent, five_hour_percent, "
            " five_hour_window_key, weekly_observation_held, account_key, "
            " payload_json) VALUES ('2026-04-28', '2026-05-05', "
            " '2026-04-28T12:00:00+00:00', '2026-05-05T12:00:00+00:00', "
            " ?, ?, 12.0, ?, ?, 'zbob', '{}')",
            (captured, pct, key, held))

    bob(40.0, "2026-04-30T10:59:00Z", 0)
    bob(40.0, "2026-04-30T11:20:00Z", 1)
    bob(55.0, "2026-04-30T12:00:00Z", 0)   # after the as-of instant
    conn.commit()
    _snap, envelope = _836_build(ns)
    cw = envelope["current_week"]
    assert cw["used_pct"] == 3.0, "the owner was chosen from Bob's window"
    assert cw["account_key"] == "alice"
    assert cw["week_start_at"] == "2026-04-27T00:00:00Z"


def test_836_owner_on_the_date_only_leg_ignores_a_newer_held_row(ctx):
    """D-C on the date-only leg (no boundaries stored). Detects: the
    date-only fallback choosing Bob's date range by a held-inclusive
    `MAX(captured_at_utc)`."""
    ns, conn = ctx
    _register_839_accounts(conn)

    def row(account, start, end, pct, captured, held):
        conn.execute(
            "INSERT INTO weekly_usage_snapshots "
            "(week_start_date, week_end_date, captured_at_utc, "
            " weekly_percent, weekly_observation_held, account_key, "
            " payload_json) VALUES (?, ?, ?, ?, ?, ?, '{}')",
            (start, end, captured, pct, held, account))

    row("alice", "2026-04-27", "2026-05-03", 3.0, "2026-04-30T11:00:00Z", 0)
    row("zbob", "2026-04-28", "2026-05-04", 40.0, "2026-04-30T10:59:00Z", 0)
    row("zbob", "2026-04-28", "2026-05-04", 40.0, "2026-04-30T11:20:00Z", 1)
    conn.commit()
    snapshot, envelope = _836_build(ns)
    cw = envelope["current_week"]
    assert cw["used_pct"] == 3.0
    assert cw["account_key"] == "alice"
    scope = snapshot.current_week.cycle_scope
    assert scope.week_start_date == "2026-04-27"
    assert scope.week_start_at is None and scope.week_end_at is None
    assert scope.reset_event_id == 0


def _seed_836_reset(conn, account, *, detected, effective):
    cur = conn.execute(
        "INSERT INTO week_reset_events "
        "(detected_at_utc, old_week_end_at, new_week_end_at, "
        " effective_reset_at_utc, account_key, origin_observation_id) "
        "VALUES (?, '2026-05-04T00:00:00+00:00', "
        " '2026-05-04T00:00:00+00:00', ?, ?, ?)",
        (detected, effective, account, f"obs:{account}:{detected}"))
    conn.commit()
    return int(cur.lastrowid)


def test_836_the_active_reset_is_ordered_by_its_effective_instant(ctx):
    """R1-6. Alice's later-DETECTED reset is the EARLIER one in effect.
    Detects: an active reset chosen by detection order, which starts the
    card at 10:00 while the milestone writer stamped the 11:00 segment."""
    ns, conn = ctx
    key = 1777595400
    _register_839_accounts(conn)
    _seed_839_snapshot(conn, "zbob", 40.0, key, "2026-04-30T10:59:00Z")
    _seed_839_snapshot(conn, "alice", 3.0, key, "2026-04-30T11:15:00Z")
    _seed_836_reset(conn, "alice", detected="2026-04-30T11:01:00Z",
                    effective="2026-04-30T11:00:00Z")
    later = _seed_836_reset(conn, "alice", detected="2026-04-30T11:05:00Z",
                            effective="2026-04-30T10:00:00Z")
    snapshot, envelope = _836_build(ns)
    cw = envelope["current_week"]
    assert later, "non-vacuity"
    assert cw["week_start_at"] == "2026-04-30T11:00:00Z"
    assert snapshot.current_week.cycle_scope.reset_event_id != later
    _assert_836_index_agrees_with_the_card(ns, cw, "alice")


def test_836_a_reset_effective_after_the_as_of_instant_does_not_cut_yet(ctx):
    """A retained reset whose effective instant is after the as-of instant is
    not yet in effect for the card. Detects: a cycle cut ahead of its
    instant, which the history index's as-of rule then disagrees with."""
    ns, conn = ctx
    key = 1777595400
    _register_839_accounts(conn)
    _seed_839_snapshot(conn, "zbob", 40.0, key, "2026-04-30T10:59:00Z")
    _seed_839_snapshot(conn, "alice", 3.0, key, "2026-04-30T11:00:00Z")
    _seed_836_reset(conn, "alice", detected="2026-04-30T11:20:00Z",
                    effective="2026-04-30T11:45:00Z")
    snapshot, envelope = _836_build(ns)
    assert envelope["current_week"]["week_start_at"] == "2026-04-27T00:00:00Z"
    assert snapshot.current_week.cycle_scope.reset_event_id == 0
    _assert_836_index_agrees_with_the_card(ns, envelope["current_week"], "alice")


def test_836_a_foreign_credit_after_the_owners_sample_keeps_the_card(ctx):
    """Bob's credit takes effect after Alice's newest sample. Detects: the
    merged override dropping every sample before Bob's instant, which blanks
    Alice's card."""
    ns, conn = ctx
    key = 1777595400
    _register_839_accounts(conn)
    _seed_839_snapshot(conn, "zbob", 40.0, key, "2026-04-30T10:59:00Z")
    _seed_839_snapshot(conn, "alice", 3.0, key, "2026-04-30T11:00:00Z")
    _seed_836_reset(conn, "zbob", detected="2026-04-30T11:10:00Z",
                    effective="2026-04-30T11:10:00Z")
    _snap, envelope = _836_build(ns)
    cw = envelope["current_week"]
    assert cw is not None, "Bob's credit blanked Alice's card"
    assert cw["used_pct"] == 3.0
    assert cw["week_start_at"] == "2026-04-27T00:00:00Z"


def test_836_the_owners_own_later_reset_publishes_no_merged_fallback(ctx):
    """Alice's own reset takes effect after her newest sample, so her cycle
    has no sample yet. Detects: a decorated build falling back to Bob's older
    reading (the merged population) instead of publishing no card."""
    ns, conn = ctx
    key = 1777595400
    _register_839_accounts(conn)
    _seed_839_snapshot(conn, "zbob", 40.0, key, "2026-04-30T10:59:00Z")
    _seed_839_snapshot(conn, "alice", 3.0, key, "2026-04-30T11:00:00Z")
    _seed_836_reset(conn, "alice", detected="2026-04-30T11:10:00Z",
                    effective="2026-04-30T11:10:00Z")
    snapshot, envelope = _836_build(ns)
    assert envelope["current_week"] is None
    assert snapshot.percent_milestones == []
    # Review F9: nor is the merged (every-account) index built for a card
    # that is not published.
    assert snapshot.week_index == []


@_ORDERS
@pytest.mark.parametrize("now", [
    dt.datetime(2026, 5, 4, 12, 0, tzinfo=dt.timezone.utc),
    dt.datetime(2026, 5, 3, 12, 0, tzinfo=dt.timezone.utc),
], ids=["ended-window-same-date", "inside-window"])
def test_836_an_ended_window_on_its_end_date_keeps_the_owners_own_reset(
        ctx, order, now):
    """Review F1. On the window's end DATE, after its reset instant and
    before any account records a next-window sample, the owner's window no
    longer contains the as-of instant, so the owner is chosen through the
    date-only leg. Alice's row still carries both bounds. Detects: a scope
    built boundary-less because of the pool the row came from — Alice's own
    in-place credit is dropped (weekly milestones from the pre-credit segment
    0) and the scoped index has no current entry, because every real ref has
    bounds. The control instant inside the window must agree."""
    ns, conn = ctx
    key = 1777595400
    _register_839_accounts(conn)
    snaps = {"zbob": [(40.0, "2026-05-01T10:00:00Z")],
             "alice": [(10.0, "2026-05-02T09:00:00Z"),
                       (2.0, "2026-05-03T10:00:00Z")]}
    for account in order:
        for pct, captured in snaps[account]:
            _seed_839_snapshot(conn, account, pct, key, captured)
    reset = _seed_836_reset(conn, "alice", detected="2026-05-02T10:00:00Z",
                            effective="2026-05-02T10:00:00Z")
    for t in range(1, 11):
        _seed_836_weekly_milestone(conn, "alice", t, f"2026-05-02T08:{t:02d}:00Z")
    for t in (1, 2):
        _seed_836_weekly_milestone(conn, "alice", t, "2026-05-03T10:00:00Z",
                                   reset_event_id=reset)
    conn.commit()
    snapshot, envelope = _836_build(ns, now=now)
    cw = envelope["current_week"]
    assert cw is not None and cw["account_key"] == "alice"
    assert cw["used_pct"] == 2.0
    assert cw["week_start_at"] == "2026-05-02T10:00:00Z", (
        "Alice's own credit no longer starts her cycle")
    assert snapshot.current_week.cycle_scope.reset_event_id == reset
    assert [m["percent"] for m in cw["milestones"]] == [1, 2], (
        "the weekly milestones are not the post-credit segment")
    _assert_836_index_agrees_with_the_card(ns, cw, "alice", now=now)


@_ORDERS
def test_836_a_same_date_reanchor_starts_the_cycle_at_the_reset_instant(
        ctx, order):
    """Review F7. An early re-anchor on the old window's start DATE keeps both
    windows under one storage key. The detector stamps the reset at the exact
    capture second (`_cctally_record`, #750 S3 1.4) while the new window's
    start is the provider boundary rounded to the NEAREST hour
    (`_normalize_week_boundary_dt`), so a reset at 10:40 opens a window
    whose stored start is 11:00. The index cuts the storage bucket at the
    reset instant, and the milestone writer bounds the post-reset epoch from
    it. Detects: a card scope that starts the cycle at the later nominal
    11:00 because it moves the start only forward, so the scoped index has no
    current entry and the card's start disagrees with its own cycle."""
    ns, conn = ctx
    now = dt.datetime(2026, 4, 27, 13, 0, tzinfo=dt.timezone.utc)
    old = ("2026-04-27T00:00:00+00:00", "2026-05-04T00:00:00+00:00",
           "2026-05-04")
    new = ("2026-04-27T11:00:00+00:00", "2026-05-04T11:00:00+00:00",
           "2026-05-04")
    _register_839_accounts(conn)

    def snap(account, window, pct, captured):
        conn.execute(
            "INSERT INTO weekly_usage_snapshots "
            "(week_start_date, week_end_date, week_start_at, week_end_at, "
            " captured_at_utc, weekly_percent, five_hour_percent, "
            " weekly_observation_held, account_key, payload_json) "
            "VALUES ('2026-04-27', ?, ?, ?, ?, ?, 12.0, 0, ?, '{}')",
            (window[2], window[0], window[1], captured, pct, account))

    def milestone(window, threshold, captured, reset_event_id):
        conn.execute(
            "INSERT INTO percent_milestones "
            "(captured_at_utc, week_start_date, week_end_date, "
            " week_start_at, week_end_at, percent_threshold, "
            " cumulative_cost_usd, marginal_cost_usd, usage_snapshot_id, "
            " cost_snapshot_id, reset_event_id, account_key) "
            "VALUES (?, '2026-04-27', ?, ?, ?, ?, ?, 0.5, 0, 0, ?, 'alice')",
            (captured, window[2], window[0], window[1], threshold,
             float(threshold), reset_event_id))

    rows = {"zbob": [(old, 40.0, "2026-04-27T09:00:00Z")],
            "alice": [(old, 5.0, "2026-04-27T08:00:00Z"),
                      (new, 0.0, "2026-04-27T10:40:00Z"),
                      (new, 2.0, "2026-04-27T12:00:00Z")]}
    for account in order:
        for window, pct, captured in rows[account]:
            snap(account, window, pct, captured)
    cur = conn.execute(
        "INSERT INTO week_reset_events "
        "(detected_at_utc, old_week_end_at, new_week_end_at, "
        " effective_reset_at_utc, account_key) "
        "VALUES ('2026-04-27T10:40:00Z', ?, ?, '2026-04-27T10:40:00+00:00', "
        " 'alice')", (old[1], new[1]))
    reset = int(cur.lastrowid)
    for t in range(1, 6):
        milestone(old, t, f"2026-04-27T0{t}:00:00Z", 0)
    for t in (1, 2):
        milestone(new, t, f"2026-04-27T11:{t}0:00Z", reset)
    conn.commit()
    snapshot, envelope = _836_build(ns, now=now)
    cw = envelope["current_week"]
    assert cw is not None and cw["account_key"] == "alice"
    assert cw["used_pct"] == 2.0
    assert snapshot.current_week.cycle_scope.reset_event_id == reset
    assert cw["week_start_at"] == "2026-04-27T10:40:00Z", (
        "the cycle does not start at the reset instant the index cuts at")
    assert cw["reset_at_utc"] == "2026-05-04T11:00:00Z"
    assert [m["percent"] for m in cw["milestones"]] == [1, 2]
    _assert_836_index_agrees_with_the_card(ns, cw, "alice", now=now)


def _seed_836_undecorated(ns, conn, *, real_alice):
    """The A10 controls: zero real accounts, or ONE real account beside
    same-week `unattributed` milestones, credit and spend."""
    key = 1777595400
    if real_alice:
        conn.execute(
            "INSERT INTO accounts (account_key, provider, natural_id) "
            "VALUES ('alice', 'claude', 'alice')")
    owner = "alice" if real_alice else "unattributed"
    _seed_839_snapshot(conn, "unattributed", 40.0, key,
                       "2026-04-30T09:59:00Z")
    _seed_839_snapshot(conn, owner, 43.0, key, "2026-04-30T11:00:00Z",
                       observation_id="obs-836-displayed")
    reset = _seed_836_reset(conn, "unattributed",
                            detected="2026-04-29T09:00:00Z",
                            effective="2026-04-29T09:00:00Z")
    for t in (41, 42):
        _seed_836_weekly_milestone(conn, "unattributed", t,
                                   f"2026-04-30T10:0{t - 40}:00Z",
                                   reset_event_id=reset)
    _seed_836_weekly_milestone(conn, owner, 43, "2026-04-30T11:00:00Z",
                               reset_event_id=reset)
    conn.commit()
    _seed_836_entries(ns, [
        ("u1", "2026-04-28T12:00:00Z", 4.0, 400, "unattributed"),
        ("u2", "2026-04-30T09:00:00Z", 2.0, 200, "unattributed"),
        ("o1", "2026-04-30T10:30:00Z", 1.5, 150, owner),
    ])


#: Serialized on the pre-change tree (base `a71610718`) for both controls,
#: which publish identically: the merged cycle (the unattributed credit's
#: re-anchor), merged spend and the merged weekly milestones. #1050 re-pinned
#: the two `detail_stamp` values only (the seed's rows are tracked writes, so
#: each cycle stamp carries its revision component); every other byte of
#: `current_week` is unchanged.
_836_UNDECORATED_BASELINE = json.loads(r'''
{
    "dollar_per_pct": 0.08235294117647059,
    "five_hour_block": null,
    "five_hour_milestones": [],
    "five_hour_pct": 12.0,
    "five_hour_resets_in_sec": null,
    "freshness": {
        "age_seconds": 1800,
        "captured_at": "2026-04-30T11:00:00Z",
        "label": "stale"
    },
    "last_snapshot_age_sec": 1800,
    "milestones": [
        {
            "crossed_at_utc": "2026-04-30T10:01:00Z",
            "cumulative_usd": 41.0,
            "five_hour_pct_at_cross": null,
            "marginal_usd": 0.5,
            "percent": 41
        },
        {
            "crossed_at_utc": "2026-04-30T10:02:00Z",
            "cumulative_usd": 42.0,
            "five_hour_pct_at_cross": null,
            "marginal_usd": 0.5,
            "percent": 42
        },
        {
            "crossed_at_utc": "2026-04-30T11:00:00Z",
            "cumulative_usd": 43.0,
            "five_hour_pct_at_cross": null,
            "marginal_usd": 0.5,
            "percent": 43
        }
    ],
    "reset_at_utc": "2026-05-04T00:00:00Z",
    "reset_in_sec": 304200,
    "spent_usd": 3.5,
    "total_tokens": 370,
    "used_pct": 43.0,
    "week_index": [
        {
            "block_count": 0,
            "detail_stamp": "f5c8c0c31173df63",
            "end_at_utc": "2026-05-04T00:00:00Z",
            "has_observation_gap": false,
            "is_current": true,
            "key": "milestone_cycle:lFmc2cqgBLaFa-i3Abs69KCWMMigrkQmVW0zcEcTonE",
            "label": "Apr 29\u2013May 04",
            "milestone_count": 3,
            "segment_count": 1,
            "start_at_utc": "2026-04-29T09:00:00Z"
        },
        {
            "block_count": 0,
            "detail_stamp": "3b25562b7b51e0c5",
            "end_at_utc": "2026-04-29T09:00:00Z",
            "has_observation_gap": false,
            "is_current": false,
            "key": "milestone_cycle:OO8qN_YtoEymIJUwQznjlO7wF2QoWGTYVk6CjJ6ybIo",
            "label": "Apr 27\u2013Apr 29",
            "milestone_count": 0,
            "segment_count": 0,
            "start_at_utc": "2026-04-27T00:00:00Z"
        }
    ],
    "week_start_at": "2026-04-29T09:00:00Z"
}
''')


@pytest.mark.parametrize("real_alice", [False, True])
def test_836_an_undecorated_current_week_is_byte_stable(ctx, real_alice):
    """A10 / R8. Detects: any byte of the undecorated `current_week` moving —
    an `account_*` key appearing, or the cycle, spend, milestones or index
    changing — on a store with at most one real account."""
    ns, conn = ctx
    _seed_836_undecorated(ns, conn, real_alice=real_alice)
    _snap, envelope = _836_build(ns)
    cw = envelope["current_week"]
    assert "account_key" not in cw and "account_label" not in cw
    assert json.dumps(cw, sort_keys=True) == json.dumps(
        _836_UNDECORATED_BASELINE, sort_keys=True)


# ── #960: one coherent Current Week child per Claude account ─────────────
#
# On a decorated store the envelope published ONE card, the owner's, so a
# client focused on another account could only show the owner's figures under
# that account's name. `claude_current_weeks` carries each account's own.

_960_RESET = "2026-04-30T15:30:00+00:00"
_960_KEY = 1777563000


def _seed_960_past_week(conn, account, percent):
    """A finished 2026-04-20 cycle of ``account`` with one crossing."""
    conn.execute(
        "INSERT INTO weekly_usage_snapshots "
        "(week_start_date, week_end_date, week_start_at, week_end_at, "
        " captured_at_utc, weekly_percent, weekly_observation_held, "
        " account_key, payload_json) "
        "VALUES ('2026-04-20', '2026-04-27', '2026-04-20T00:00:00+00:00', "
        " '2026-04-27T00:00:00+00:00', '2026-04-26T20:00:00Z', ?, 0, ?, '{}')",
        (percent, account))
    conn.execute(
        "INSERT INTO percent_milestones "
        "(captured_at_utc, week_start_date, week_end_date, week_start_at, "
        " week_end_at, percent_threshold, cumulative_cost_usd, "
        " marginal_cost_usd, usage_snapshot_id, cost_snapshot_id, "
        " reset_event_id, account_key) "
        "VALUES ('2026-04-26T19:00:00Z', '2026-04-20', '2026-04-27', "
        " '2026-04-20T00:00:00+00:00', '2026-04-27T00:00:00+00:00', ?, 1.0, "
        " 1.0, 0, 0, 0, ?)", (int(percent), account))
    conn.commit()


def _seed_960_cost(conn, account, usd):
    conn.execute(
        "INSERT INTO weekly_cost_snapshots (captured_at_utc, week_start_date,"
        " week_end_date, week_start_at, week_end_at, cost_usd, account_key)"
        " VALUES ('2026-04-30T09:00:00Z', '2026-04-27', '2026-05-04',"
        " '2026-04-27T00:00:00+00:00', '2026-05-04T00:00:00+00:00', ?, ?)",
        (usd, account))


def _seed_960_five_hour_milestone(conn, block, account, threshold, reset=0):
    conn.execute(
        "INSERT INTO five_hour_milestones (block_id, five_hour_window_key,"
        " percent_threshold, captured_at_utc, usage_snapshot_id,"
        " block_cost_usd, reset_event_id, account_key)"
        " VALUES (?, ?, ?, '2026-04-30T10:45:00Z', 0, 2.0, ?, ?)",
        (block, _960_KEY, threshold, reset, account))


def _seed_960_alice(conn):
    """The owner: 21% weekly, 20% five-hour after an in-place 70 -> 20
    five-hour credit; snapshotted cost 9 against 10.50 of live entries."""
    for pct, five, captured in ((20.0, 70.0, "2026-04-30T10:40:00Z"),
                                (21.0, 20.0, "2026-04-30T11:00:00Z")):
        _seed_839_snapshot(conn, "alice", pct, _960_KEY, captured,
                           five_hour_percent=five, resets_at=_960_RESET,
                           observation_id=f"obs-960-a-{pct}")
    block = _seed_839_block(conn, "alice", _960_KEY, start_pct=18.0)
    credit = conn.execute(
        "INSERT INTO five_hour_reset_events (detected_at_utc,"
        " effective_reset_at_utc, five_hour_window_key, prior_percent,"
        " post_percent, account_key) VALUES ('2026-04-30T10:50:00Z',"
        " '2026-04-30T10:50:00Z', ?, 70.0, 20.0, 'alice')",
        (_960_KEY,)).lastrowid
    _seed_960_five_hour_milestone(conn, block, "alice", 70)
    _seed_960_five_hour_milestone(conn, block, "alice", 20, credit)
    for t in (19, 20, 21):
        _seed_836_weekly_milestone(conn, "alice", t,
                                   f"2026-04-30T0{t - 15}:00:00Z")
    _seed_960_cost(conn, "alice", 9.0)
    _seed_960_past_week(conn, "alice", 55.0)


def _seed_960_bob(conn):
    """41% weekly and 50% five-hour, older than Alice's newest reading;
    snapshotted cost 30 against 41 of live entries."""
    _seed_839_snapshot(conn, "zbob", 41.0, _960_KEY, "2026-04-30T10:45:00Z",
                       five_hour_percent=50.0, resets_at=_960_RESET,
                       observation_id="obs-960-b")
    block = _seed_839_block(conn, "zbob", _960_KEY, start_pct=39.0)
    _seed_960_five_hour_milestone(conn, block, "zbob", 50)
    for t in (39, 40, 41):
        _seed_836_weekly_milestone(conn, "zbob", t,
                                   f"2026-04-30T0{t - 35}:00:00Z")
    _seed_960_cost(conn, "zbob", 30.0)
    _seed_960_past_week(conn, "zbob", 88.0)


def _seed_960_store(ns, conn, order=("alice", "zbob")):
    _register_839_accounts(conn)
    for account in order:
        (_seed_960_alice if account == "alice" else _seed_960_bob)(conn)
    conn.commit()
    _seed_836_entries(ns, [
        ("a1", "2026-04-28T12:00:00Z", 6.0, 100, "alice"),
        ("a2", "2026-04-30T10:30:00Z", 4.5, 50, "alice"),
        ("b1", "2026-04-29T12:00:00Z", 30.0, 700, "zbob"),
        ("b2", "2026-04-30T10:35:00Z", 11.0, 500, "zbob"),
    ])


@_ORDERS
def test_960_each_account_publishes_its_own_current_week(ctx, order):
    """#960 A1/A2. Detects: a focused B served the owner's percentage, spend,
    five-hour block, crossings, 70 -> 20 credit or history, or an owner's
    child computed apart from `current_week`."""
    ns, conn = ctx
    _seed_960_store(ns, conn, order)
    snapshot, envelope = _836_build(ns, precompute=True)
    owner = envelope["current_week"]
    assert (owner["account_key"], owner["used_pct"]) == ("alice", 21.0)
    assert [c["post_percent"] for c in owner["five_hour_block"]["credits"]] \
        == [20.0], "non-vacuity: Alice's credit is in her block"
    weeks = envelope["claude_current_weeks"]
    assert list(weeks) == ["alice", "zbob"]

    children = {c.account_key: c for c in snapshot.claude_account_weeks}
    assert children["alice"].current_week is snapshot.current_week
    assert json.dumps(weeks["alice"]["current_week"]) == json.dumps(owner)
    assert weeks["alice"]["week_label"] == envelope["header"]["week_label"]

    bob = weeks["zbob"]
    assert set(bob) == {"state", "account_label", "week_label", "current_week",
                        "forecast", "forecast_failed"}
    assert not bob["forecast_failed"]
    assert bob["forecast"]["confidence"] == "low"
    assert bob["state"] == "available"
    assert bob["account_label"] == "zbob"
    assert bob["week_label"] == "Apr 27–May 04"
    cw = bob["current_week"]
    from _lib_forecast import corrected_percent_point
    assert (cw["account_key"], cw["account_label"]) == ("zbob", "zbob")
    assert (cw["used_pct"], cw["five_hour_pct"]) == (41.0, 50.0)
    assert cw["five_hour_resets_in_sec"] == 4 * 3600
    assert cw["spent_usd"] == pytest.approx(41.0)
    assert cw["total_tokens"] == 2 * 10 + 700 + 500
    assert cw["dollar_per_pct"] == pytest.approx(
        41.0 / (corrected_percent_point(41.0) or 41.0))
    assert cw["five_hour_block"]["account_key"] == "zbob"
    assert cw["five_hour_block"]["seven_day_pct_at_block_start"] == 39.0
    assert cw["five_hour_block"]["credits"] == []
    assert [m["percent"] for m in cw["milestones"]] == [39, 40, 41]
    assert [m["percent_threshold"] for m in cw["five_hour_milestones"]] == [50]
    assert cw["freshness"]["captured_at"] == "2026-04-30T10:45:00Z"
    assert [(e["is_current"], e["start_at_utc"]) for e in cw["week_index"]] \
        == [(True, "2026-04-27T00:00:00Z"), (False, "2026-04-20T00:00:00Z")]
    _assert_836_index_agrees_with_the_card(ns, cw, "zbob")
    assert "alice" not in json.dumps(bob)


def _960_raw_snapshot(conn, account, *, week, percent, captured, five=None,
                      held=0):
    """``week`` = (start instant, end instant); a five-hour reading stored
    with its window key and no reset instant."""
    start, end = week
    conn.execute(
        "INSERT INTO weekly_usage_snapshots "
        "(week_start_date, week_end_date, week_start_at, week_end_at, "
        " captured_at_utc, weekly_percent, five_hour_percent, "
        " five_hour_window_key, weekly_observation_held, account_key, "
        " payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')",
        (start[:10], end[:10], start, end, captured, percent, five,
         None if five is None else _960_KEY, held, account))
    conn.commit()


_960_WEEK = ("2026-04-27T00:00:00+00:00", "2026-05-04T00:00:00+00:00")
_960_ENDED = ("2026-04-23T10:00:00+00:00", "2026-04-30T10:00:00+00:00")


def _960_case_ended_today(conn):
    _960_raw_snapshot(conn, "zbob", week=_960_ENDED, percent=63.0,
                      captured="2026-04-30T09:00:00Z")


def _960_case_credit(conn):
    _960_raw_snapshot(conn, "zbob", week=_960_WEEK, percent=41.0,
                      captured="2026-04-30T10:45:00Z")
    _seed_836_reset(conn, "zbob", detected="2026-04-30T11:10:00Z",
                    effective="2026-04-30T11:10:00Z")


def _960_case_zero(conn):
    _960_raw_snapshot(conn, "zbob", week=_960_WEEK, percent=0.0,
                      captured="2026-04-30T10:45:00Z", five=0.0)


def _960_case_held(captured):
    def seed(conn):
        _960_raw_snapshot(conn, "zbob", week=_960_WEEK, percent=41.0,
                          captured="2026-04-30T06:00:00Z", five=10.0)
        _960_raw_snapshot(conn, "zbob", week=_960_WEEK, percent=41.0,
                          captured=captured, five=33.0, held=1)
    return seed


@pytest.mark.parametrize("seed, state, figures, past", [
    pytest.param(_960_case_ended_today, "no_current_reading", None,
                 ["2026-04-30T10:00:00Z"], id="ended-today"),
    pytest.param(lambda conn: None, "no_current_reading", None, [],
                 id="no-sample"),
    pytest.param(_960_case_credit, "no_current_reading", None,
                 ["2026-04-30T11:10:00Z"], id="credit-without-later-reading"),
    pytest.param(_960_case_zero, "available", (0.0, 0.0), None, id="zero"),
    pytest.param(_960_case_held("2026-04-30T06:30:01Z"), "available",
                 (41.0, 33.0), None, id="held-five-hour-before-expiry"),
    pytest.param(_960_case_held("2026-04-30T06:30:00Z"), "available",
                 (41.0, None), None, id="held-five-hour-at-expiry"),
])
def test_960_an_account_without_a_current_reading_says_so(
        ctx, seed, state, figures, past):
    """#960 A3. Detects: an ended cycle or an expired five-hour reading
    published as current usage, a zero treated as absent, or the open segment
    after a credit offered as finished history."""
    ns, conn = ctx
    _register_839_accounts(conn)
    _seed_960_alice(conn)
    seed(conn)
    _snap, envelope = _836_build(ns, precompute=True)
    assert envelope["current_week"]["account_key"] == "alice"
    child = envelope["claude_current_weeks"]["zbob"]
    assert child["state"] == state
    if state == "available":
        cw = child["current_week"]
        assert (cw["used_pct"], cw["five_hour_pct"]) == figures
        assert "week_index" not in child
        return
    assert child["current_week"] is None and child["week_label"] is None
    assert [e["end_at_utc"] for e in child["week_index"]] == past
    assert not any(e["is_current"] for e in child["week_index"])


def test_960_an_owner_whose_cycle_ended_keeps_its_card_but_not_its_child(ctx):
    """#960 spec 4.2 / G4. On the end date the unfocused owner card is still
    published (#836); the same account's child is not current. Detects: an
    ended owner cycle served as a focused account's current week."""
    ns, conn = ctx
    _register_839_accounts(conn)
    _960_case_ended_today(conn)
    _snap, envelope = _836_build(ns, precompute=True)
    assert envelope["current_week"]["account_key"] == "zbob"
    assert envelope["current_week"]["used_pct"] == 63.0
    child = envelope["claude_current_weeks"]["zbob"]
    assert child["state"] == "no_current_reading"
    assert [(e["end_at_utc"], e["is_current"]) for e in child["week_index"]] \
        == [("2026-04-30T10:00:00Z", False)]


def test_960_the_unattributed_bucket_has_no_quota_cycle(ctx):
    """Detects: retained unattributed rows published as an account's week, or
    the bucket missing from (or ahead of) the roster order."""
    ns, conn = ctx
    _seed_960_store(ns, conn)
    _960_raw_snapshot(conn, "unattributed", week=_960_WEEK, percent=5.0,
                      captured="2026-04-30T10:00:00Z")
    snapshot, envelope = _836_build(ns, precompute=True)
    weeks = envelope["claude_current_weeks"]
    assert list(weeks) == [
        a["accountKey"] for a in
        snapshot.source_bundle.sources["claude"].data["accounts"]]
    assert weeks["unattributed"] == {
        "state": "unattributed", "account_label": "Unattributed",
        "week_label": None, "current_week": None}


@pytest.mark.parametrize("account, leg", [
    ("zbob", "current-week"), ("zbob", "milestones"),
    ("zbob", "five-hour-milestones"), ("zbob", "week-index"),
    ("alice", "milestones"), ("alice", "week-index"),
])
def test_960_a_failed_read_is_a_failed_child_and_only_that_one(
        ctx, monkeypatch, account, leg):
    """#960 spec 4.2. Detects: a failed read published as an empty history or
    a missing reading, one account's failure blanking another's week, a
    failure outside the retry legs, or exception text on the wire."""
    ns, conn = ctx
    _seed_960_store(ns, conn)
    import _cctally_milestone_history as mh
    import _cctally_tui as tui
    mh.reset_week_index_memo()

    def failing(real, names_account):
        def call(*args, **kwargs):
            if names_account(args, kwargs):
                raise RuntimeError("secret-960-detail")
            return real(*args, **kwargs)
        return call

    def by_keyword(args, kwargs):
        return kwargs.get("account_key") == account

    if leg == "current-week":
        monkeypatch.setattr(tui, "_sum_cost_and_tokens_for_range", failing(
            tui._sum_cost_and_tokens_for_range, by_keyword))
    elif leg == "milestones":
        monkeypatch.setattr(tui, "_tui_build_percent_milestones", failing(
            tui._tui_build_percent_milestones, by_keyword))
    elif leg == "five-hour-milestones":
        monkeypatch.setattr(tui, "_tui_build_five_hour_milestones", failing(
            tui._tui_build_five_hour_milestones,
            lambda args, kwargs: account in args))
    else:
        monkeypatch.setitem(ns, "build_claude_week_index", failing(
            ns["build_claude_week_index"], by_keyword))
    snapshot, envelope = _836_build(ns, precompute=True)
    weeks = envelope["claude_current_weeks"]
    other = "alice" if account == "zbob" else "zbob"
    assert weeks[account] == {
        "state": "build_failed", "account_label": account,
        "week_label": None, "current_week": None}
    assert weeks[other]["state"] == "available"
    assert [f.leg for f in snapshot.sync_failures].count(leg) == 1
    assert "secret-960-detail" in envelope["last_sync_error"], "non-vacuity"
    assert "secret-960-detail" not in json.dumps(weeks)


def test_960_a_terminal_build_publishes_no_children(ctx):
    """Detects: the terminal UI paying for per-account cards it never
    shows."""
    ns, conn = ctx
    _seed_960_store(ns, conn)
    snapshot, envelope = _836_build(ns)
    assert snapshot.current_week.account_key == "alice"
    assert snapshot.claude_account_weeks == ()
    assert "claude_current_weeks" not in envelope


def _960_published_bytes(ns, monkeypatch):
    """The eager envelope and the filled delivery template of one dashboard
    build, with every input that is not the store pinned. The one part that
    names this run's store file, the 24-hex digest inside the source
    versions, is masked."""
    import dataclasses
    import re

    import _cctally_dashboard as dash
    import _lib_pricing
    import _lib_snapshot_cache
    from _lib_dashboard_json import DeliveryContext
    monkeypatch.setattr(_lib_pricing, "live_pricing_revision_identity",
                        lambda: "pinned")
    # `data_version` carries the process-wide cache generation, which any
    # earlier test in the same worker may have advanced.
    monkeypatch.setattr(_lib_snapshot_cache, "_GENERATION", 0)
    handler = ns["DashboardHTTPHandler"]
    monkeypatch.setattr(handler, "display_tz_pref_override", "utc")
    monkeypatch.setattr(handler, "cctally_host", "127.0.0.1")
    snapshot, _envelope = _836_build(ns, precompute=True)
    snapshot = dataclasses.replace(
        snapshot, last_sync_at=1000.0,
        doctor_payload={"severity": "ok",
                        "counts": {"ok": 1, "warn": 0, "fail": 0},
                        "generated_at": "2026-04-30T11:30:00Z",
                        "fingerprint": "pinned"})
    eager = json.dumps(ns["snapshot_to_envelope"](
        snapshot, now_utc=_PINNED_NOW, monotonic_now=1012.5,
        display_tz_pref_override="utc", runtime_bind="127.0.0.1"),
        ensure_ascii=False)
    bound = dash._snapshot_wire_bound(
        snapshot, now_utc=_PINNED_NOW, monotonic_now=1012.5)
    template = dash._publication_template(snapshot, bound)
    assert template is not None, "non-vacuity: the publication has a template"
    filled = b"".join(template.chunks(DeliveryContext(
        now_utc=_PINNED_NOW, monotonic_now=1012.5, oauth_usage_cfg=None,
        visible=False)))
    return tuple(re.sub(r"(?<=:)[0-9a-f]{24}(?=[:\"])", "<store>", body)
                 for body in (eager, filled.decode("utf-8")))


#: SHA-256 of `_960_published_bytes` for both `_seed_836_undecorated` controls,
#: recorded from the code of `f173e9c0e` (before the per-account children).
#: A change that deliberately alters the single-account envelope re-records
#: them with the same helper. #876 did: only the content-revision token inside
#: `data_version` moved, because it hashes the stats epoch. #1074 changed
#: only `source_schema_version` from 13 to 14 in all four bodies (compared
#: byte for byte with `34b3234ce`).
_960_UNDECORATED_DIGESTS = {
    False: (
        "4d7e7ff5bb08f2d32763611868581a94d538639c1c13253a120dca38690ba782",
        "31e9d6801d912cdd3fac67f12768bdcd9918c59b8f10cffab9c3377e7fab7ead"),
    True: (
        "425833228a7270e5fc98ec5c43c871fdd1740550f674a372b0c64051a1cf96de",
        "d19646ae41885703ca7418d5f10e8db94a814d7c8f7e1ffae1c00e1318281388"),
}


@pytest.mark.parametrize("real_alice", [False, True])
def test_960_a_single_account_publication_keeps_its_bytes(
        ctx, monkeypatch, real_alice):
    """#960 A5 / R8. Detects: any byte of the whole envelope or of the filled
    delivery template moving on a store with at most one real account."""
    import hashlib
    ns, conn = ctx
    _seed_836_undecorated(ns, conn, real_alice=real_alice)
    bodies = _960_published_bytes(ns, monkeypatch)
    assert "claude_current_weeks" not in bodies[0]
    assert '"used_pct": 43.0' in bodies[0], "non-vacuity"
    digests = tuple(hashlib.sha256(body.encode("utf-8")).hexdigest()
                    for body in bodies)
    assert digests == _960_UNDECORATED_DIGESTS[real_alice]


# #1230. Same windows as #960, plus distinct recent slopes on both sides of
# Bob's reset. Alice owns the root card irrespective of insertion order.
_A1230, _B1230 = "a" * 32, "b" * 32


def _seed_1230(ns, conn, *, order=(_A1230, _B1230), readings=(21, 41)):
    for key in order:
        conn.execute("INSERT INTO accounts (account_key, provider, natural_id) "
                     "VALUES (?, 'claude', ?)", (key, key))
        bob = key == _B1230
        if bob:
            _seed_836_reset(conn, key, detected="2026-04-29T06:00:00Z",
                            effective="2026-04-29T06:00:00Z")
            _960_raw_snapshot(conn, key, week=_960_WEEK, percent=81,
                              captured="2026-04-29T05:45:00Z")
        for at, pct in (
                ("2026-04-29T06:30:00Z", 2),
                ("2026-04-29T11:30:00Z", 11 if bob else 17),
                ("2026-04-30T10:45:00Z" if bob else "2026-04-30T11:00:00Z",
                 readings[int(bob)])):
            _960_raw_snapshot(conn, key, week=_960_WEEK, percent=pct, captured=at)
        if bob:
            _960_raw_snapshot(conn, key, week=_960_WEEK, percent=readings[1],
                              captured="2026-04-30T11:15:00Z", held=1, five=52)
    _seed_836_entries(ns, [
        ("a", "2026-04-28T12:00:00Z", 10.5, 10, _A1230),
        ("before", "2026-04-28T12:00:00Z", 99, 99, _B1230),
        ("b", "2026-04-29T12:00:00Z", 41, 41, _B1230),
    ])


@pytest.mark.parametrize("order", [(_A1230, _B1230), (_B1230, _A1230)])
def test_1230_projection_and_budgets_use_the_cards_active_segment(ctx, order):
    ns, conn = ctx
    _seed_1230(ns, conn, order=order)
    _, env = _836_build(ns, precompute=True)
    assert env["current_week"]["account_key"] == _A1230
    for key, reading, spend, elapsed, delta, verdict, latest in (
            (_A1230, 21, 10.5, 83.5, 4, "ok", "11:00"),
            (_B1230, 41, 41, 29.5, 30, "cap", "10:45")):
        week = env["claude_current_weeks"][key]
        forecast = week["forecast"]
        assert not week["forecast_failed"]
        assert forecast["verdict"] == verdict
        assert forecast["confidence"] == "high"
        assert forecast["quota"]["basis"] == "corrected-meter"
        explain = forecast["explain"]
        assert explain["week"]["elapsed_hours"] == elapsed
        current = explain["current"]
        assert current["snapshot_count"] == 3
        assert current["latest_snapshot_at"] == f"2026-04-30T{latest}:00Z"
        assert current["spent_usd"] == spend
        assert current["weekly_percent"] == reading
        assert current["five_hour_percent"] == (52 if key == _B1230 else None)
        point = reading - .5
        left = 84.5
        assert forecast["week_avg_projection_pct"] == pytest.approx(
            point + point / elapsed * left)
        assert forecast["recent_24h_projection_pct"] == pytest.approx(
            point + delta / 24 * left)
        for target in (90, 100):
            assert forecast[f"budget_{target}_per_day_usd"] == pytest.approx(
                (target - point) * spend / point * 24 / left)


def test_1230_trailing_median_never_reuses_a_merged_weeks_cost(ctx, monkeypatch):
    ns, conn = ctx
    _seed_1230(ns, conn, readings=(6, 8))
    end = dt.datetime.fromisoformat(_960_WEEK[0])
    for i in range(4):
        start = end - dt.timedelta(days=7)
        for key, points, spend in ((_A1230, 20, 40), (_B1230, 40, 120)):
            at = (start + dt.timedelta(days=1)).strftime("%Y-%m-%dT12:00:00Z")
            _960_raw_snapshot(conn, key, week=(start.isoformat(), end.isoformat()),
                              percent=points, captured=at)
            _seed_836_entries(ns, [(f"{key}-{i}", at, spend, 10, key)])
        end = start
    # A hit on every shared week in the unkeyed cache.
    import _lib_snapshot_cache as sc
    monkeypatch.setattr(sc, "cached_weekref_cost", lambda **kwargs: 160.0)
    _, env = _836_build(ns, precompute=True)
    for key, expected in ((_A1230, 2), (_B1230, 3)):
        rates = env["claude_current_weeks"][key]["forecast"]["explain"]["rates"]
        assert rates["dollars_per_percent_source"].startswith("trailing_4wk_median")
        assert rates["dollars_per_percent"] == expected


def test_1230_capped_accounts_have_independent_calibration_and_marker(ctx, monkeypatch):
    ns, conn = ctx
    _seed_1230(ns, conn, readings=(100, 100))
    from types import SimpleNamespace
    import _cctally_quota_calibration as calibration
    import _cctally_quota_model as model

    def read(*, account_key, **kwargs):
        regime = SimpleNamespace(coefficient_era="test") if account_key == _B1230 else None
        return SimpleNamespace(regime=regime, rejection=None)

    monkeypatch.setattr(calibration, "read_calibration_file", read)
    forecast = ns["_cctally_forecast"]
    monkeypatch.setattr(forecast, "_week_population", lambda regime, start, end, **kw:
                        forecast._week_entry_records(start, end, **kw))
    monkeypatch.setattr(forecast, "_apply_week_population",
                        lambda q, r, rows, **kw: SimpleNamespace(
                            consumed_points=sum(row.output for row in rows)))
    monkeypatch.setattr(model, "read_stored_state_readonly", lambda: {
        "accounts": {_B1230: {"regimes": [{"change": 2}]}}})
    monkeypatch.setattr(calibration, "clean_active_rate_change",
                        lambda key, *, regimes, stats_conn: regimes[0] if regimes else None)
    _, env = _836_build(ns, precompute=True)
    weeks = env["claude_current_weeks"]
    alice, bob = (weeks[k]["forecast"] for k in (_A1230, _B1230))
    assert alice["quota"]["basis"] == "withheld"
    assert alice["quota"]["code"] == "right-censored"
    cause = alice["quota"]["code_presentation"]
    assert cause["code"] == "right-censored" and cause["short"] and cause["long"]
    assert alice["quota"]["rate_change"] is None
    assert bob["quota"]["rate_change"] == {"change": 2}
    assert bob["verdict"] == "capped"
    assert bob["quota"]["basis"] == "calibrated"
    assert bob["quota"]["observed_minus_modelled_pct"] == 59
    assert bob["week_avg_projection_pct"] == pytest.approx(41 * 114 / 29.5)
    assert bob["recent_24h_projection_pct"] is None
    assert bob["budget_100_per_day_usd"] is None


@pytest.mark.parametrize("failed", [None, _B1230])
def test_1230_forecast_failure_cannot_blank_the_card_or_cross_scopes(
        ctx, monkeypatch, failed):
    ns, conn = ctx
    _seed_1230(ns, conn)
    load = ns["_load_forecast_inputs"]

    def fail(*args, **kwargs):
        if kwargs.get("account_key") == failed:
            raise RuntimeError("private detail")
        return load(*args, **kwargs)

    monkeypatch.setitem(ns, "_load_forecast_inputs", fail)
    snap, env = _836_build(ns, precompute=True)
    assert ("forecast" in snap.panel_read_failures) == (failed is None)
    for key in (_A1230, _B1230):
        child = env["claude_current_weeks"][key]
        assert child["state"] == "available"
        assert child["forecast_failed"] == (key == failed)
        assert (child["forecast"] is None) == (key == failed)
