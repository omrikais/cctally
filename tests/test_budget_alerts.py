"""Firing tests for the equiv-$ budget alert path (Task 3, spec §5).

Exercises ``maybe_record_budget_milestone`` (record-usage Approach A) and
``_reconcile_budget_milestones_on_set`` (forward-only-from-set) against a
redirected tmp stats.db + a seeded ``weekly_usage_snapshots`` window anchor.

Spend is injected via a monkeypatched ``_sum_cost_for_range`` so the
crossing arithmetic is deterministic and isolated from the cache-DB ingest
path (that path's correctness is locked by Task 2's F3 reconcile invariant
in ``bin/cctally-reconcile-test``). Dispatch is captured via a fake
``_dispatch_alert_notification`` so no osascript is spawned.

Covered cases:
  (a) crossing 90 then 100 inserts two rows with alerted_at set + dispatches;
  (b) re-running does NOT re-insert / re-dispatch (fire-once via rowcount);
  (c) forward-only reconcile at 95% records 90 with alerted_at set but does
      NOT dispatch (no popup); a later record-usage at 100% fires ONLY 100;
  (d) _budget_alerts_active False → no rows, no SUM, no dispatch;
  (e) NON-VACUITY of the pre-probe skip: when all thresholds already have
      rows, _sum_cost_for_range is NOT called.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import threading

import pytest

from conftest import load_script, redirect_paths

from tests._support_http import start


# Subscription-week window the snapshot anchors. Tuesday 14:00 UTC, 7 days.
WEEK_START = dt.datetime(2026, 5, 26, 14, 0, 0, tzinfo=dt.timezone.utc)
WEEK_END = WEEK_START + dt.timedelta(days=7)
# now_utc placed mid-week (~4 days in) so elapsed/remaining are well-defined.
AS_OF = WEEK_START + dt.timedelta(hours=96)


def _iso(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _expected_week_key():
    """The exact ``period_start_at`` key the production code writes (the
    subscription-week start instant for ``vendor='claude'``, #143).

    ``_resolve_current_budget_window`` runs the seeded ISO timestamp through
    ``parse_iso_datetime`` (which returns a HOST-LOCAL datetime) and then
    ``isoformat(timespec="seconds")`` — so the stored key carries the host's
    UTC offset. Mirror that derivation here so the test is host-TZ-agnostic
    (and so dedup keying is asserted against the SAME string production uses
    on this machine).
    """
    return dt.datetime.fromisoformat(
        _iso(WEEK_START).replace("Z", "+00:00")
    ).astimezone().isoformat(timespec="seconds")


WEEK_KEY = _expected_week_key()


@pytest.fixture
def ns(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    # Pin _command_as_of deterministically via the documented env hook.
    monkeypatch.setenv("CCTALLY_AS_OF", _iso(AS_OF))
    return ns


def _seed_window(ns):
    """Seed one boundary-aware weekly_usage_snapshots row so
    ``_resolve_current_budget_window`` resolves the [WEEK_START, WEEK_END)
    window. The percent is irrelevant to budget spend."""
    conn = ns["open_db"]()
    try:
        conn.execute(
            "INSERT INTO weekly_usage_snapshots "
            "(captured_at_utc, week_start_date, week_end_date, "
            " week_start_at, week_end_at, weekly_percent, "
            " page_url, source, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                _iso(WEEK_START + dt.timedelta(hours=1)),
                WEEK_START.date().isoformat(),
                (WEEK_END - dt.timedelta(seconds=1)).date().isoformat(),
                _iso(WEEK_START),
                _iso(WEEK_END),
                40.0,
                None,
                "fixture",
                json.dumps({"fixture": True}),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _write_budget_config(ns, *, weekly_usd, alerts_enabled=True,
                         thresholds=(90, 100)):
    """Write a config.json carrying the budget block at the redirected
    CONFIG_PATH so ``load_config`` reads it."""
    import _cctally_core
    block = {"alerts_enabled": alerts_enabled,
             "alert_thresholds": list(thresholds)}
    if weekly_usd is not None:
        block["weekly_usd"] = weekly_usd
    _cctally_core.CONFIG_PATH.write_text(
        json.dumps({"budget": block}) + "\n"
    )


def _patch_spend(ns, monkeypatch, *, value=None, spy=None):
    """Inject a deterministic ``_sum_cost_for_range`` on the cctally
    namespace (resolved at call time by the record-sibling shim). ``spy`` is
    an optional list that records each call's args (non-vacuity proof)."""
    def fake_sum(start, end, mode="auto", project=None, *, skip_sync=False):
        if spy is not None:
            spy.append((start, end, mode))
        return value
    monkeypatch.setitem(ns, "_sum_cost_for_range", fake_sum)


def _patch_dispatch(ns, monkeypatch):
    """Capture dispatched payloads instead of spawning osascript."""
    captured = []

    def fake_dispatch(payload, *, mode="real", **kwargs):
        captured.append((payload, mode))
        return "queued"
    monkeypatch.setitem(ns, "_dispatch_alert_notification", fake_dispatch)
    return captured


def _milestone_rows(ns):
    conn = ns["open_db"]()
    try:
        # Unified vendor-tagged table (#143): filter to the Claude axis so a
        # stray Codex row never pollutes the Claude firing assertions.
        return conn.execute(
            "SELECT vendor, period_start_at, threshold, budget_usd, spent_usd, "
            "       consumption_pct, alerted_at "
            "FROM budget_milestones WHERE vendor = 'claude' ORDER BY threshold"
        ).fetchall()
    finally:
        conn.close()


# ── (a) crossing 90 then 100 inserts two rows + dispatches both ──────────


def test_crossing_records_rows_and_dispatches(ns, monkeypatch):
    _seed_window(ns)
    _write_budget_config(ns, weekly_usd=300.0, thresholds=(90, 100))
    # $300 spent on a $300 budget → 100% consumption → crosses 90 AND 100.
    _patch_spend(ns, monkeypatch, value=300.0)
    captured = _patch_dispatch(ns, monkeypatch)

    ns["maybe_record_budget_milestone"]({})

    rows = _milestone_rows(ns)
    assert [r["threshold"] for r in rows] == [90, 100]
    # Every recorded row carries a set alerted_at (set-then-dispatch).
    assert all(r["alerted_at"] is not None for r in rows)
    assert all(r["period_start_at"] == WEEK_KEY for r in rows)
    # Each fired row carries the Claude vendor tag (#143 unified table).
    assert all(r["vendor"] == "claude" for r in rows)
    assert all(abs(r["budget_usd"] - 300.0) < 1e-9 for r in rows)
    assert all(abs(r["spent_usd"] - 300.0) < 1e-9 for r in rows)
    # Both crossings dispatched, mode=real, axis=budget.
    assert {p["threshold"] for p, _ in captured} == {90, 100}
    assert all(p["axis"] == "budget" for p, _ in captured)
    assert all(mode == "real" for _, mode in captured)


# ── (b) fire-once: a second run inserts/dispatches nothing ───────────────


def test_fire_once_no_reinsert_no_redispatch(ns, monkeypatch):
    _seed_window(ns)
    _write_budget_config(ns, weekly_usd=300.0, thresholds=(90, 100))
    _patch_spend(ns, monkeypatch, value=300.0)
    captured = _patch_dispatch(ns, monkeypatch)

    ns["maybe_record_budget_milestone"]({})
    first = len(captured)
    assert first == 2
    rows_after_first = _milestone_rows(ns)

    # Second tick at the same (or higher) spend: rowcount==0 on both, so no
    # dispatch and no new rows.
    ns["maybe_record_budget_milestone"]({})
    assert len(captured) == first  # no re-dispatch
    assert len(_milestone_rows(ns)) == len(rows_after_first) == 2


# ── (c) forward-only-from-set reconcile records-without-dispatch ─────────


def test_reconcile_on_set_records_without_dispatch_then_later_fires(ns, monkeypatch):
    _seed_window(ns)
    _write_budget_config(ns, weekly_usd=300.0, thresholds=(90, 100))
    captured = _patch_dispatch(ns, monkeypatch)

    # `budget set` reconcile at 95% spend ($285): 90 already crossed → record
    # with alerted_at SET but NO dispatch; 100 not crossed → no row.
    _patch_spend(ns, monkeypatch, value=285.0)
    now_utc = ns["_command_as_of"]()
    conn = ns["open_db"]()
    try:
        ns["_reconcile_budget_milestones_on_set"](
            conn, vendor="claude", target=300.0, thresholds=(90, 100),
            now_utc=now_utc, period="subscription-week",
        )
    finally:
        conn.close()

    rows = _milestone_rows(ns)
    assert [r["threshold"] for r in rows] == [90]
    assert rows[0]["alerted_at"] is not None  # recorded
    assert rows[0]["vendor"] == "claude"
    assert captured == []  # but NOT dispatched (no instant popup)

    # Later record-usage tick at 100% spend: 90 already a row (skip), 100 is
    # pending → fires ONLY 100.
    _patch_spend(ns, monkeypatch, value=300.0)
    ns["maybe_record_budget_milestone"]({})

    rows = _milestone_rows(ns)
    assert [r["threshold"] for r in rows] == [90, 100]
    assert [p["threshold"] for p, _ in captured] == [100]


# ── (d) gating: alerts off / no budget → no rows, no SUM, no dispatch ────


def test_alerts_disabled_does_nothing(ns, monkeypatch):
    _seed_window(ns)
    _write_budget_config(ns, weekly_usd=300.0, alerts_enabled=False)
    spy: list = []
    _patch_spend(ns, monkeypatch, value=300.0, spy=spy)
    captured = _patch_dispatch(ns, monkeypatch)

    ns["maybe_record_budget_milestone"]({})

    assert _milestone_rows(ns) == []
    assert captured == []
    assert spy == []  # gate returns BEFORE the SUM (zero overhead)


def test_no_budget_does_nothing(ns, monkeypatch):
    _seed_window(ns)
    _write_budget_config(ns, weekly_usd=None)  # no weekly_usd → no budget
    spy: list = []
    _patch_spend(ns, monkeypatch, value=300.0, spy=spy)
    captured = _patch_dispatch(ns, monkeypatch)

    ns["maybe_record_budget_milestone"]({})

    assert _milestone_rows(ns) == []
    assert captured == []
    assert spy == []


# ── (e) NON-VACUITY: pre-probe skips the SUM iff ALL thresholds recorded ──


def test_preprobe_skips_sum_when_all_recorded(ns, monkeypatch):
    """When every configured threshold already has a row, the pre-probe
    early-returns BEFORE _sum_cost_for_range — proven by a spy that records
    zero calls. Crucially: it skips ONLY because nothing is owed."""
    _seed_window(ns)
    _write_budget_config(ns, weekly_usd=300.0, thresholds=(90, 100))

    # First run at 100% records both rows (one SUM call).
    spy: list = []
    _patch_spend(ns, monkeypatch, value=300.0, spy=spy)
    _patch_dispatch(ns, monkeypatch)
    ns["maybe_record_budget_milestone"]({})
    assert len(spy) == 1  # SUM ran once (work was owed)
    assert len(_milestone_rows(ns)) == 2

    # Second run: all thresholds present → pre-probe short-circuits, NO SUM.
    spy.clear()
    ns["maybe_record_budget_milestone"]({})
    assert spy == []  # the SUM was skipped (non-vacuous optimization)


def test_preprobe_does_not_skip_when_one_threshold_pending(ns, monkeypatch):
    """Counterpart to the above: a partial prior run (only 90 recorded) must
    STILL run the SUM so 100 can later cross — the skip never owes a
    crossing ([Dedup mustn't gate side effects])."""
    _seed_window(ns)
    _write_budget_config(ns, weekly_usd=300.0, thresholds=(90, 100))

    # Seed ONLY the 90 row (simulate a partial prior run / forward-only set).
    conn = ns["open_db"]()
    try:
        conn.execute(
            "INSERT INTO budget_milestones "
            "(vendor, period_start_at, threshold, budget_usd, spent_usd, "
            " consumption_pct, crossed_at_utc, alerted_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("claude", WEEK_KEY, 90, 300.0, 270.0, 90.0, _iso(AS_OF), _iso(AS_OF)),
        )
        conn.commit()
    finally:
        conn.close()

    spy: list = []
    _patch_spend(ns, monkeypatch, value=300.0, spy=spy)
    captured = _patch_dispatch(ns, monkeypatch)

    ns["maybe_record_budget_milestone"]({})

    # 100 was pending → SUM ran, 100 recorded + dispatched; 90 untouched.
    assert len(spy) == 1
    assert [r["threshold"] for r in _milestone_rows(ns)] == [90, 100]
    assert [p["threshold"] for p, _ in captured] == [100]


# ── snap-up: a 89.9999999% consumption counts as crossing 90 ─────────────


def test_snap_up_crosses_threshold(ns, monkeypatch):
    _seed_window(ns)
    _write_budget_config(ns, weekly_usd=300.0, thresholds=(90,))
    # 269.9999999999 / 300 * 100 == 89.99999... — +1e-9 must snap it to >= 90.
    _patch_spend(ns, monkeypatch, value=269.9999999999)
    captured = _patch_dispatch(ns, monkeypatch)

    ns["maybe_record_budget_milestone"]({})

    assert [r["threshold"] for r in _milestone_rows(ns)] == [90]
    assert [p["threshold"] for p, _ in captured] == [90]


# ── malformed budget config is a quiet warn-once no-op (hot-path safety) ──


def test_malformed_budget_config_is_quiet_noop(ns, monkeypatch, capsys):
    """A hand-edited invalid budget block must NOT crash record-usage nor spam
    stderr every tick: maybe_record_budget_milestone warns once at the config
    gate and no-ops (no rows, no SUM, no dispatch, no raise)."""
    _seed_window(ns)  # creates the schema (incl. budget_milestones)
    import _cctally_core
    # weekly_usd <= 0 fails _get_budget_config -> _BudgetConfigError.
    _cctally_core.CONFIG_PATH.write_text(
        json.dumps({"budget": {"weekly_usd": -5.0,
                               "alert_thresholds": [90, 100]}}) + "\n"
    )
    spy: list = []
    _patch_spend(ns, monkeypatch, value=300.0, spy=spy)
    captured = _patch_dispatch(ns, monkeypatch)

    ns["maybe_record_budget_milestone"]({})  # must not raise

    assert _milestone_rows(ns) == []
    assert captured == []
    assert spy == []  # returned at the config gate, before the SUM
    assert "[budget] invalid config" in capsys.readouterr().err


# ── reconcile is idempotent across a mid-week re-run (no dup / no re-stamp) ──


def test_reconcile_idempotent_on_rerun(ns, monkeypatch):
    """A mid-week target change re-runs the reconcile; UNIQUE(vendor,
    period_start_at, period, threshold) + the `alerted_at IS NULL` UPDATE guard
    keep it idempotent — no duplicate row, no re-stamp, never a dispatch."""
    _seed_window(ns)
    _write_budget_config(ns, weekly_usd=300.0, thresholds=(90, 100))
    captured = _patch_dispatch(ns, monkeypatch)
    _patch_spend(ns, monkeypatch, value=285.0)  # 95% → 90 crossed, 100 not
    now_utc = ns["_command_as_of"]()

    def _reconcile():
        conn = ns["open_db"]()
        try:
            ns["_reconcile_budget_milestones_on_set"](
                conn, vendor="claude", target=300.0, thresholds=(90, 100),
                now_utc=now_utc, period="subscription-week",
            )
        finally:
            conn.close()

    _reconcile()
    rows_first = _milestone_rows(ns)
    assert [r["threshold"] for r in rows_first] == [90]
    stamp_first = rows_first[0]["alerted_at"]

    _reconcile()  # second run (simulates a mid-week target change)
    rows_second = _milestone_rows(ns)
    assert [r["threshold"] for r in rows_second] == [90]  # no duplicate
    assert rows_second[0]["alerted_at"] == stamp_first  # not re-stamped
    assert captured == []  # reconcile never dispatches


# ── Fix #1: the TWO non-canonical write paths also reconcile forward-only ──
#
# `_reconcile_budget_milestones_on_set` used to run ONLY from `budget set`.
# `config set budget.*` and the dashboard POST /api/settings budget write
# persisted config but skipped the reconcile, so enabling/raising a budget
# while already past a threshold dispatched RETROACTIVE alerts on the next
# record-usage tick. Both paths now route through the shared helper
# `_reconcile_budget_on_config_write`. The smoking-gun assertion mirrors the
# `budget set` reconcile test (case c): the write records the already-crossed
# threshold with alerted_at SET but WITHOUT dispatch, so a subsequent
# `maybe_record_budget_milestone` tick does NOT re-fire it.


def test_config_set_path_reconciles_forward_only(ns, monkeypatch):
    """`config set budget.weekly_usd 300` while already at 95% spend records
    the crossed 90 threshold as already-alerted (no dispatch); the later
    record-usage tick at 100% then fires ONLY 100."""
    _seed_window(ns)
    # No budget block on disk yet — the `config set` write installs weekly_usd
    # 300 and the read-time defaults fill alerts_enabled True + the default
    # thresholds. Pin thresholds explicitly so the crossing math is stable.
    import _cctally_core
    _cctally_core.CONFIG_PATH.write_text(
        json.dumps({"budget": {"alert_thresholds": [90, 100]}}) + "\n"
    )
    # 95% spend ($285 on $300): 90 already crossed, 100 not yet.
    _patch_spend(ns, monkeypatch, value=285.0)
    captured = _patch_dispatch(ns, monkeypatch)

    args = argparse.Namespace(
        key="budget.weekly_usd", value="300", emit_json=False,
    )
    rc = ns["_cmd_config_set"](args)
    assert rc == 0

    # Forward-only reconcile recorded 90 with alerted_at SET, NO dispatch.
    rows = _milestone_rows(ns)
    assert [r["threshold"] for r in rows] == [90]
    assert rows[0]["alerted_at"] is not None
    assert captured == []  # the config set did NOT instant-popup

    # A later record-usage tick at 100% fires ONLY the still-pending 100 —
    # the reconciled 90 is deduped, NOT re-dispatched retroactively.
    _patch_spend(ns, monkeypatch, value=300.0)
    ns["maybe_record_budget_milestone"]({})
    rows = _milestone_rows(ns)
    assert [r["threshold"] for r in rows] == [90, 100]
    assert [p["threshold"] for p, _ in captured] == [100]


# ---- dashboard POST /api/settings budget-write reconcile ------------------


# ── Fix #2: recent-rate window clamps to the budget week (no last-week leak) ──
#
# `recent_24h_usd` is NOT display-only — it feeds rate_recent → rate_high →
# projected_high → projected → the ok/warn/over verdict. `recent_start` is now
# clamped at the week start (max(week_start, now-24h)), so a heavy spend just
# before reset can't leak last week's dollars into a brand-new week's verdict.
#
# Smoking-gun: a fresh week (now = week_start + 3h) with a tiny this-week spend
# but a heavy burn in the trailing 24h that PRECEDES the reset. Without the
# clamp the trailing-24h window reaches ~21h back into last week, pulling a
# huge rate_recent that projects WAY over budget → false "over". With the clamp
# recent_24h only sees this-week spend → verdict "ok".


def test_recent_rate_clamped_to_week_no_last_week_leak(ns, monkeypatch):
    # Fresh week, 3h in.
    now_utc = WEEK_START + dt.timedelta(hours=3)
    _seed_window(ns)

    # Window-aware spend: any range whose START precedes the week boundary is
    # last week's pre-reset burn ($300 of heavy spend). Ranges that start AT
    # the week boundary (both the `spent` call and the CLAMPED recent call)
    # see only this week's tiny $2. The unclamped (buggy) recent call would
    # start at now-24h < week_start and so pick up the $300.
    def fake_sum(start, end, mode="auto", project=None, *, skip_sync=False):
        if start < WEEK_START:
            return 300.0  # last week's pre-reset burn — must NOT leak in
        return 2.0        # this week so far
    monkeypatch.setitem(ns, "_sum_cost_for_range", fake_sum)

    conn = ns["open_db"]()
    try:
        inputs = ns["_build_budget_status_inputs"](
            conn, target_usd=300.0, now_utc=now_utc, alert_thresholds=(90, 100),
        )
    finally:
        conn.close()

    assert inputs is not None
    # The clamp pinned recent_24h to this-week spend ($2), NOT last week's $300.
    assert abs(inputs.recent_24h_usd - 2.0) < 1e-9
    assert abs(inputs.spent_usd - 2.0) < 1e-9

    status = ns["compute_budget_status"](inputs)
    # Without the clamp this would project ~$2k EOW → "over". Clamped: "ok".
    assert status.verdict == "ok"


# ── (#137) period column: collision-free key + NULL-row no-re-fire ────────


def _milestone_rows_with_period(ns):
    conn = ns["open_db"]()
    try:
        return conn.execute(
            "SELECT period_start_at, period, threshold "
            "FROM budget_milestones WHERE vendor = 'claude' "
            "ORDER BY threshold, period"
        ).fetchall()
    finally:
        conn.close()


def test_calendar_week_to_month_switch_no_collision(ns):
    """Symptom 2: a calendar-week crossing at instant X must not block a later
    calendar-month crossing at the SAME instant X (the period now discriminates
    the UNIQUE key, so the second INSERT OR IGNORE returns rowcount 1)."""
    X = "2026-06-01T00:00:00+00:00"
    conn = ns["open_db"]()
    try:
        assert ns["insert_budget_milestone"](
            conn, vendor="claude", period_start_at=X, period="calendar-week",
            threshold=90, budget_usd=100.0, spent_usd=92.0,
            consumption_pct=92.0, commit=True,
        ) == 1
        # Same instant, same threshold, DIFFERENT period → must NOT collide.
        assert ns["insert_budget_milestone"](
            conn, vendor="claude", period_start_at=X, period="calendar-month",
            threshold=90, budget_usd=300.0, spent_usd=280.0,
            consumption_pct=93.3, commit=True,
        ) == 1
        rows = conn.execute(
            "SELECT period FROM budget_milestones "
            "WHERE vendor='claude' AND period_start_at=? "
            "AND threshold=90 ORDER BY period", (X,)
        ).fetchall()
        assert [r[0] for r in rows] == ["calendar-month", "calendar-week"]
    finally:
        conn.close()


def test_null_period_row_does_not_refire(ns, monkeypatch):
    """P1-1: a pre-011 NULL-period crossing for the CURRENT window must be read
    as present by the firing pre-probe (``period = ? OR period IS NULL``) — no
    spurious upgrade alert, no second row."""
    _seed_window(ns)
    _write_budget_config(ns, weekly_usd=300.0, thresholds=(90, 100))
    captured = _patch_dispatch(ns, monkeypatch)
    _patch_spend(ns, monkeypatch, value=280.0)  # 93.3% — would cross 90

    # Seed a pre-011 NULL-period row at the SAME window key + threshold the
    # firing path will resolve, so the wildcard pre-probe must mask the re-cross.
    conn = ns["open_db"]()
    try:
        conn.execute(
            "INSERT INTO budget_milestones (vendor, period_start_at, period, "
            "threshold, budget_usd, spent_usd, consumption_pct, crossed_at_utc, "
            "alerted_at) "
            "VALUES ('claude', ?, NULL, 90, 300.0, 280.0, 93.3, ?, ?)",
            (WEEK_KEY, "2026-06-05T00:00:00Z", "2026-06-05T00:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()

    ns["maybe_record_budget_milestone"]({})

    # The NULL row masks the 90 re-cross: no dispatch for 90, exactly one row.
    assert all(p["threshold"] != 90 for p, _ in captured), captured
    rows = _milestone_rows_with_period(ns)
    threshold90 = [r for r in rows if r["threshold"] == 90]
    assert len(threshold90) == 1, rows
    assert threshold90[0]["period"] is None  # still the original NULL row


# ══ #1145 S2 F19: Antigravity callback crossings and budgets ═══════════════
#
# The Antigravity world is the T4 hand-off world (a redirected namespace with a
# committed agy registration). Receipts are planted into the private spool as
# the receiver would, and the quota leg folds and settles them in process, so a
# notifier is captured through the real dispatcher with an injected spawn.

UTC = dt.timezone.utc
AG_QUIET = {"gemini-weekly": 0.9, "3p-5h": 0.9, "3p-weekly": 0.9}


def _ag_world(tmp_path, monkeypatch):
    from tests.test_antigravity_accounting import _AgwWorld
    return _AgwWorld(tmp_path, monkeypatch)


def _ag_write_config(world, cfg):
    (world.data / "config.json").write_text(json.dumps(cfg) + "\n", encoding="utf-8")


def _ag_config(world) -> dict:
    path = world.data / "config.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _ag_plant(world, *, used, captured=None, email="alpha@example.invalid",
              cli_root=None, bucket="gemini-5h", others=None):
    """One receipt published into the spool with the gates and the
    Antigravity rule part the receiver reads from the current config.
    ``bucket`` reads ``used`` %; the others read ``others`` or 10 %."""
    import os as _os
    import _lib_accounts as A
    import _lib_antigravity_paths as P
    import _lib_antigravity_quota as Q
    from tests.test_antigravity_accounting import AGQ_REG, _agq_payload
    if captured is None:
        # Strictly increasing capture seconds: two receipts captured in one
        # second would tie the arming cutoff and read as backfill.
        captured = max(dt.datetime.now(UTC).replace(microsecond=0),
                       getattr(world, "_ag_last_capture", dt.datetime.min.replace(tzinfo=UTC))
                       + dt.timedelta(seconds=1))
        world._ag_last_capture = captured
    now = captured
    fractions = {"gemini-5h": 0.9, **AG_QUIET}
    for name, pct in (others or {}).items():
        fractions[name] = round(1.0 - pct / 100.0, 6)
    fractions[bucket] = round(1.0 - used / 100.0, 6)
    frame = Q.normalize_frame(_agq_payload(now=now, email=email, fractions=fractions), now)
    cfg = _ag_config(world)
    receipt = Q.build_receipt(
        frame, registration_id=AGQ_REG,
        profile_key=Q.profile_key(cli_root or world.cli_root),
        account_key=A.account_key("antigravity", frame.email),
        alert_gates=Q.alert_gates(cfg), alert_rules=Q.extract_alert_rules(cfg),
        captured_at=now, nonce=_os.urandom(16).hex())
    P.ensure_state_dir(world.data)
    name = P.spool_name(receipt["captured_at"], receipt["receipt_id"])
    (world.state_dir / "spool" / name).write_bytes(Q.canonical_bytes(receipt))
    return receipt


def _ag_quota_pass(world):
    """One worker quota leg (append, fold, settle) holding the lease."""
    import time as _time
    lease = world.flock(world.state_dir / "quota.lease")
    try:
        return world.module().quota_leg(
            world.data, deadline_mono=_time.monotonic() + 30, settle=True)
    finally:
        world.unflock(lease)


def _ag_capture_notifier(monkeypatch):
    """The real dispatcher, with a notify-send host and a recording spawn:
    each entry is the notifier's exact argument list."""
    import _cctally_alerts
    real = _cctally_alerts._dispatch_alert_notification
    sent = []

    def popen(args, **_kwargs):
        sent.append(list(args))

    def dispatch(payload, **kwargs):
        kwargs.update(popen_factory=popen, platform="linux",
                      which_on_path=lambda _name: True)
        return real(payload, **kwargs)

    monkeypatch.setattr(_cctally_alerts, "_dispatch_alert_notification", dispatch)
    return sent


AG_VENDOR_WIDE = ("Antigravity budgets are vendor-wide: Antigravity spend has "
                  "no account evidence.")


def _ag_spend_seam(monkeypatch) -> dict:
    """S1's priced subtotal, as the budget reads it, set by the test: the
    status, the worker and `budget --vendor antigravity` all read it here."""
    import types
    import _cctally_milestones as M
    spend = {"usd": 0.0}

    def period_spend(_cache, _start, _upper, **_kwargs):
        coverage = types.SimpleNamespace(state="ok", cost_complete=True, warnings=(),
                                         unavailable_reason=None)
        return (spend["usd"] or None), coverage

    monkeypatch.setattr(M, "_antigravity_period_spend", period_spend, raising=False)
    return spend


def _ag_main(ns, argv):
    """``main(argv)`` with its stdout and stderr captured."""
    import contextlib
    import io
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = ns["main"](argv)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _ag_budget_pass(world, *, room=30.0):
    import time as _time
    return world.module().budget_leg(world.data, deadline_mono=_time.monotonic() + room)


def _ag_expire_reservation(world):
    import _lib_antigravity_paths as P

    def expire(state):
        state["budget_reservation_wall"] = 0.0
        state.pop("budget_next_attempt_wall", None)
        return state

    P.update_state(world.data, expire)


def _ag_as_worker(fn):
    """Run ``fn`` on a fresh thread under the worker's ``process`` store
    authority (a new thread starts with none)."""
    import _cctally_core as core
    with core.establish_authority("process"):
        return fn()


class _AgHeld:
    def __init__(self, world, step, thread, box):
        self.world, self.step, self.thread, self.box = world, step, thread, box
        try:
            self.pid = world.held(step, timeout=20.0)
        except AssertionError:
            thread.join(5)
            import _lib_antigravity_paths as P
            raise AssertionError("pass never reached %s: %r; state=%r" % (
                step, box, P.read_state(world.data)))

    def finish(self):
        self.world.release(self.step, self.pid)
        self.thread.join(30)
        assert not self.thread.is_alive()
        return self.box.get("result", self.box.get("error"))


def _ag_hold_budget(world, step):
    """A budget pass in a thread, held at ``step`` by the worker barrier."""
    box = {}
    world.hold(step)

    def run():
        try:
            box["result"] = _ag_budget_pass(world)
        except BaseException as exc:  # noqa: BLE001
            box["error"] = repr(exc)

    thread = threading.Thread(target=lambda: _ag_as_worker(run), daemon=True)
    thread.start()
    return _AgHeld(world, step, thread, box)


def _ag_background(fn):
    box = {}
    thread = threading.Thread(
        target=lambda: box.setdefault("result", _ag_as_worker(fn)), daemon=True)
    thread.start()

    def join():
        thread.join(30)
        assert not thread.is_alive()
        return box.get("result")

    return join


def _ag_period_start() -> str:
    now = dt.datetime.now(UTC)
    import _cctally_milestones as M
    start, _end = M._resolve_codex_budget_period_window("calendar-month", now, {}, None)
    return start.isoformat(timespec="seconds")


def _ag_last_log(world) -> "list[str]":
    import _cctally_core as core
    lines = (core.LOG_DIR / "alerts.log").read_text(encoding="utf-8").splitlines()
    return lines[-1].split("\t")


def _ag_next_command(args) -> str:
    import re
    found = re.search(r"`(cctally [^`]*)`", args[5])
    assert found, args
    return found.group(1)


def _ag_ladder(world):
    conn = world.ns["open_db"]()
    try:
        return [(int(t), a is not None) for t, a in conn.execute(
            "SELECT threshold, alerted_at FROM budget_milestones "
            "WHERE vendor = 'antigravity' ORDER BY threshold")]
    finally:
        conn.close()


def _ag_projected_rows(world) -> int:
    conn = world.ns["open_db"]()
    try:
        return conn.execute("SELECT COUNT(*) FROM projected_milestones "
                            "WHERE metric LIKE '%antigravity%'").fetchone()[0]
    finally:
        conn.close()


def test_antigravity_callback_crossings_are_vendor_isolated(tmp_path, monkeypatch):
    """#1145 S2 §8 F19. Detects an Antigravity quota crossing that does not
    fire exactly once (below the threshold, exactly at it, replayed), a
    notifier title or next command that names the wrong provider or cycle,
    and an Antigravity budget that changes Claude's or Codex's settings or
    spend, claims on stale authority, or fires projected alerts."""
    world = _ag_world(tmp_path, monkeypatch)
    try:
        sent = _ag_capture_notifier(monkeypatch)
        _ag_write_config(world, {"alerts": {"enabled": True, "quota": {"enabled": True}}})

        # ── quota: below, exactly at, and replayed ──────────────────────────
        _ag_plant(world, used=50.0)
        _ag_quota_pass(world)                       # arms at its first `on` reading
        _ag_plant(world, used=89.0)
        _ag_quota_pass(world)
        assert sent == [], "a crossing below the threshold dispatches nothing"
        _ag_plant(world, used=90.0)
        _ag_quota_pass(world)
        assert len(sent) == 1, sent
        assert sent[0][4] == "Antigravity Gemini 5h quota 90%", sent
        _ag_plant(world, used=90.0)                 # replayed: the claim stands
        _ag_quota_pass(world)
        assert len(sent) == 1, sent

        # ── a delayed 80 → 92 batch fires once ──────────────────────────────
        _ag_plant(world, used=80.0, bucket="gemini-weekly")
        _ag_plant(world, used=92.0, bucket="gemini-weekly")
        _ag_quota_pass(world)
        assert [a[4] for a in sent[1:]] == ["Antigravity Gemini weekly quota 90%"], sent

        # ── gates off, a crossing, gates on: suppressed, never late ─────────
        _ag_write_config(world, {"alerts": {"enabled": True, "quota": {"enabled": False}}})
        _ag_plant(world, used=96.0, bucket="3p-5h")
        _ag_quota_pass(world)
        _ag_write_config(world, {"alerts": {"enabled": True, "quota": {"enabled": True}}})
        _ag_plant(world, used=97.0, bucket="3p-5h")
        _ag_quota_pass(world)
        assert len(sent) == 2, sent

        # ── rehydration and a rebuild deliver nothing ───────────────────────
        import _cctally_journal as jr
        jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
        _ag_plant(world, used=97.0, bucket="3p-5h")
        _ag_quota_pass(world)
        assert len(sent) == 2, sent

        # ── budgets: set and unset never touch Claude's or Codex's ──────────
        ns = world.ns
        spend = _ag_spend_seam(monkeypatch)
        legacy = {"weekly_usd": 300.0, "codex": {"amount_usd": 50.0, "period": "calendar-month"}}
        cfg = _ag_config(world)
        cfg["budget"] = json.loads(json.dumps(legacy))
        _ag_write_config(world, cfg)
        assert ns["main"](["budget", "set", "20", "--vendor", "antigravity"]) == 0
        after = _ag_config(world)["budget"]
        assert after.pop("antigravity") == {
            "amount_usd": 20.0, "period": "calendar-month", "alerts_enabled": True,
            "alert_thresholds": [90, 100]}
        assert after == legacy
        assert ns["main"](["budget", "unset", "--vendor", "antigravity"]) == 0
        assert _ag_config(world)["budget"] == legacy
        assert ns["main"](["budget", "set", "20", "--vendor", "antigravity"]) == 0

        # ── accounts and projection are refused at every entry ──────────────
        for argv in (["config", "set", "budget.antigravity.accounts", '{"x": 1}'],
                     ["config", "set", "budget.antigravity.projected_enabled", "true"],
                     ["config", "set", "budget.antigravity",
                      '{"amount_usd": 5, "accounts": {"x": 1}}']):
            code, _out, err = _ag_main(ns, argv)
            assert code == 2 and AG_VENDOR_WIDE in err, (argv, err)
        assert _ag_config(world)["budget"]["antigravity"]["amount_usd"] == 20.0

        # ── --project is Claude-only: every form refuses before any write,
        # as `--vendor codex --project` does (a set used to write a
        # vendor-wide budget and an unset used to clear it) ──────────────
        before = _ag_config(world)
        for argv in (["budget", "set", "25", "--vendor", "antigravity", "--project"],
                     ["budget", "unset", "--vendor", "antigravity", "--project"],
                     ["budget", "--vendor", "antigravity", "--project"]):
            code, _out, err = _ag_main(ns, argv)
            assert code == 2 and "--project" in err, (argv, code, err)
            assert _ag_config(world) == before, argv

        # ── one positive budget dispatch, its log line and its command ──────
        spend["usd"] = 19.0                         # 95 %: proves 90, not 100
        _ag_plant(world, used=10.0, bucket="3p-weekly")
        _ag_quota_pass(world)
        assert _ag_budget_pass(world) == "complete"
        assert len(sent) == 3, sent
        assert sent[2][4] == "Antigravity budget 90%", sent
        start = _ag_period_start()
        fields = _ag_last_log(world)
        assert fields[1:] == ["antigravity_budget", "90", f"antigravity:budget@{start}",
                              "real", "queued", "warn", "*"], fields
        command = _ag_next_command(sent[2])
        assert command == "cctally budget --vendor antigravity", sent[2]
        code, out, _err = _ag_main(ns, command.split()[1:])
        assert code == 0 and "Antigravity budget" in out and "$19.00" in out, out
        # The CLI contract's `…Z` form on every `--json` timestamp (#1145 S2
        # amendment A1): an offset form here broke consumers that parse `Z`.
        code, out, _err = _ag_main(ns, ["budget", "--vendor", "antigravity", "--json"])
        body = json.loads(out)
        assert code == 0 and body["periodStartAt"] == (
            dt.datetime.fromisoformat(start).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")), body
        assert body["periodEndAt"].endswith("Z") and "+" not in body["periodEndAt"], body
        rows = _ag_ladder(world)
        assert rows == [(90, True)], rows
        assert _ag_projected_rows(world) == 0

        # ── two passes within 15 s: the second waits; none without room ────
        _ag_plant(world, used=11.0, bucket="3p-weekly")
        _ag_quota_pass(world)
        assert _ag_budget_pass(world, room=1.0) == "deferred"
        assert len(sent) == 3

        # ── an unset that commits first prevents the claim ──────────────────
        spend["usd"] = 21.0
        _ag_expire_reservation(world)
        held = _ag_hold_budget(world, "budget_before_claim_lock")
        assert ns["main"](["budget", "unset", "--vendor", "antigravity"]) == 0
        assert held.finish() == "complete"
        assert len(sent) == 3 and _ag_ladder(world) == [(90, True)]

        # ── a set that waits for the claim sees its latch ───────────────────
        spend["usd"] = 10.0                         # 50 %: nothing proven
        assert ns["main"](["budget", "set", "20", "--vendor", "antigravity"]) == 0
        spend["usd"] = 21.0                         # 105 %: proves 100
        _ag_plant(world, used=12.0, bucket="3p-weekly")
        _ag_quota_pass(world)
        _ag_expire_reservation(world)
        held = _ag_hold_budget(world, "budget_claim_locked")
        import _cctally_config
        setter = _ag_background(lambda: _cctally_config._ag_budget_write(
            "budget.antigravity.alert_thresholds", "90,100"))
        assert held.finish() == "complete"
        assert setter()["alert_thresholds"] == [90, 100]
        assert len(sent) == 4 and sent[3][4] == "Antigravity budget 100%", sent
        assert _ag_ladder(world) == [(90, True), (100, True)]

        # ── a hand-edited accounts block is refused by `budget` and the worker
        cfg = _ag_config(world)
        cfg["budget"]["antigravity"]["accounts"] = {"x": 1}
        _ag_write_config(world, cfg)
        code, _out, err = _ag_main(ns, ["budget", "--vendor", "antigravity"])
        assert code == 2 and AG_VENDOR_WIDE in err, err
        _ag_plant(world, used=13.0, bucket="3p-weekly")
        _ag_quota_pass(world)
        _ag_expire_reservation(world)
        assert _ag_budget_pass(world) == "skipped"
        assert len(sent) == 4
        assert _ag_config(world)["budget"]["weekly_usd"] == 300.0
    finally:
        survivors = world.close()
    assert survivors == []


def test_antigravity_rows_never_reach_dashboard_or_tui(ns):
    """#1145 S2 §6.12 read boundaries. Detects an Antigravity budget or quota
    row reaching the dashboard alert envelope the TUI consumes, the Codex
    source's alert wire, the Codex historic-root enumeration, or the Claude
    and Codex content digests, and an Antigravity flood that pushes a legacy
    row out from under a SQL limit (each plant exceeds its limit)."""
    import sqlite3

    import _cctally_core as core
    import _cctally_dashboard_envelope as env
    import _cctally_dashboard_sources as ds
    import _cctally_quota as cq
    import _cctally_tui as tui
    import _lib_dashboard_sources as lds

    conn = ns["open_db"]()
    conn.close()
    raw = sqlite3.connect(str(core.DB_PATH))

    def insert(table, **cols):
        raw.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES "
                    f"({', '.join('?' * len(cols))})", tuple(cols.values()))

    def budget(vendor, period_start, threshold, alerted, account="*"):
        insert("budget_milestones", vendor=vendor, period_start_at=period_start,
               period="calendar-month", threshold=threshold, budget_usd=50.0,
               spent_usd=46.0, consumption_pct=92.0, crossed_at_utc=alerted,
               alerted_at=alerted, account_key=account)

    def terminal(source, root, slot, reset, alerted):
        insert("quota_threshold_events", source=source, source_root_key=root,
               logical_limit_key="weekly" if source == "codex" else "gemini",
               observed_slot=slot, window_minutes=300, resets_at_utc=reset,
               threshold=90, qualifying_kind="actual", qualifying_percent=91.0,
               severity="warn", created_at_utc=alerted, disposition="alerted",
               alerted_at=alerted, account_key="unattributed")

    # Legacy positives: one Claude and one Codex budget row, one Codex quota row.
    budget("claude", "2026-05-26T14:00:00+00:00", 90, "2026-05-27T00:00:00Z")
    budget("codex", "2026-05-01T00:00:00+00:00", 90, "2026-05-27T00:00:01Z")
    terminal("codex", "default", "weekly", "2026-06-01T00:00:00Z", "2026-05-27T00:00:02Z")
    raw.commit()

    def views():
        reader = ns["open_db"]()
        try:
            envelope = env._build_alerts_envelope_array(reader)
            return {
                "envelope": envelope,
                "tui": [tui.alert_row_owner(a["axis"], a.get("vendor"), a.get("metric"))
                        for a in envelope],
                "codex_wire": ds._alerts_wire(reader),
                "roots": sorted(cq._historic_root_keys(reader)),
                "claude": lds.claude_stats_digest(reader),
                "codex": lds.codex_stats_digest(reader),
            }
        finally:
            reader.close()

    before = views()
    assert {a["axis"] for a in before["envelope"]} == {"budget", "codex_budget"}
    assert set(before["tui"]) == {"claude", "codex"}
    assert any(r.get("axis") == "quota" for r in before["codex_wire"])
    assert before["roots"] == ["default"]

    # The flood: newer than every legacy row and past every limit.
    flood = ds.SOURCE_HISTORY_LIMIT + 20
    for i in range(flood):
        stamp = f"2026-12-{1 + i // 100:02d}T{(i // 60) % 24:02d}:{i % 60:02d}:00Z"
        budget("antigravity", f"2026-{1 + i % 12:02d}-01T00:00:{i % 60:02d}+00:00",
               1 + i // 12 % 100, stamp)
        terminal("antigravity", "p" * 16, "gemini-5h",
                 f"2026-12-{1 + i // 24 % 28:02d}T{i % 24:02d}:00:00.000Z", stamp)
    raw.commit()
    raw.close()

    assert views() == before


def test_antigravity_budget_alerts_use_the_configured_zone(ns):
    """#1146 S3. Detects an alert worker that counts the Antigravity budget
    over another month than `cctally budget` and the dashboard show: it gives
    no zone, and must then get the configured one, not this machine's."""
    import datetime as dt
    import _cctally_milestones as M
    config = {"display": {"tz": "Pacific/Kiritimati"},
              "budget": {"antigravity": {"amount_usd": 20, "period": "calendar-month"}}}
    status = M.antigravity_budget_status(
        None, None, config, now=dt.datetime(2026, 12, 31, 12, tzinfo=dt.timezone.utc))
    # Already January there; still December everywhere west of it.
    assert status.period_start == dt.datetime(2026, 12, 31, 10, tzinfo=dt.timezone.utc)


def test_antigravity_dashboard_alerts_filter_before_limit(ns):
    """#1146 S3 §6.9. Detects an Antigravity budget alert missing from the
    dashboard because newer Claude and Codex rows filled the limit, a
    suppressed threshold shown as an alert, and rows in crossing order."""
    import _cctally_dashboard_antigravity as board
    conn = ns["open_db"]()
    try:
        def plant(vendor, threshold, alerted, crossed="2026-12-01T00:00:00Z"):
            conn.execute(
                "INSERT INTO budget_milestones (vendor, period_start_at, period, threshold,"
                " budget_usd, spent_usd, consumption_pct, crossed_at_utc, alerted_at)"
                " VALUES (?, '2026-12-01T00:00:00+00:00', 'calendar-month', ?, 20.0, 19.0,"
                " 95.0, ?, ?)", (vendor, threshold, crossed, alerted))
        plant("antigravity", 90, "2026-12-10T10:00:00.200000+00:00", "2026-12-10T09:00:00Z")
        plant("antigravity", 95, "2026-12-10T10:00:00.100000Z", "2026-12-10T09:59:00Z")
        plant("antigravity", 50, "2026-12-09T10:00:00Z")
        plant("antigravity", 100, None)                 # latched, never delivered
        for threshold in range(1, 9):
            plant("claude", threshold, f"2026-12-20T00:00:0{threshold}Z")
            plant("codex", threshold, f"2026-12-21T00:00:0{threshold}Z")
        rows = board.antigravity_budget_alert_rows(conn, limit=2)
        assert [row["threshold"] for row in rows] == [90, 95]
        assert [row["threshold"] for row in board.antigravity_budget_alert_rows(
            conn, limit=9)] == [90, 95, 50]
        first = rows[0]
        assert (first["source"], first["axis"], first["period"], first["value"],
                first["alerted_at"], first["created_at"]) == (
            "antigravity", "antigravity_budget", "calendar-month", 95.0,
            "2026-12-10T10:00:00.200000Z", "2026-12-10T10:00:00.200000Z")
        again = board.antigravity_budget_alert_rows(conn, limit=2)
        assert [row["id"] for row in again] == [row["id"] for row in rows]
        assert first["id"] == ("bm:*:antigravity:2026-12-01T00:00:00+00:00:calendar-month:90")
        # Another vendor's row never moves the Antigravity source.
        import _lib_dashboard_sources as lds
        digest = lds.antigravity_stats_digest(conn)
        plant("codex", 99, "2026-12-22T00:00:00Z")
        assert lds.antigravity_stats_digest(conn) == digest
        plant("antigravity", 120, None)
        assert lds.antigravity_stats_digest(conn) != digest
    finally:
        conn.close()


def test_enabling_alerts_after_a_crossing_announces_nothing(tmp_path, monkeypatch):
    """#1146 S3 §6.10. Detects a dashboard switch that greets the user with a
    notification about a threshold crossed while alerts were off, or that
    silences the next real one."""
    from tests._support_http import post_json, serve_dashboard, stop
    from tests.test_config_settings_dispositions import _wire_handlers
    world = _ag_world(tmp_path, monkeypatch)
    server = None
    try:
        sent = _ag_capture_notifier(monkeypatch)
        spend = _ag_spend_seam(monkeypatch)
        _ag_write_config(world, {"alerts": {"enabled": True}, "budget": {"antigravity": {
            "amount_usd": 100, "alert_thresholds": [50, 90], "alerts_enabled": False}}})

        def worker_after(used):
            _ag_plant(world, used=used, bucket="3p-weekly")
            _ag_quota_pass(world)
            _ag_expire_reservation(world)
            assert _ag_budget_pass(world) == "complete"
            return [one[4] for one in sent if "budget" in one[4]]
        spend["usd"] = 60.0
        assert worker_after(10.0) == [] and _ag_ladder(world) == []
        _wire_handlers(world.ns)
        server = serve_dashboard(world.ns)
        status, body = post_json(server[2], "/api/settings", {
            "budget": {"antigravity": {"alerts_enabled": True}}})
        assert status == 200, body
        assert _ag_config(world)["budget"]["antigravity"]["alerts_enabled"] is True
        assert worker_after(11.0) == [] and _ag_ladder(world) == [(50, False)]
        spend["usd"] = 95.0
        assert worker_after(12.0) == ["Antigravity budget 90%"]
        assert _ag_ladder(world) == [(50, False), (90, True)]
    finally:
        if server is not None:
            stop(server[0], server[1])
        world.close()
