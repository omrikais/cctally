"""#902: eligible statusline projection reads never sort retained history.

Plans are judged under MEMORY and a FILE control. Output selection is checked
against explicit observations with opposite SQLite scan order; MEMORY alone
does not discharge a history-sized SQL sorter.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib
import io
import json
import sys
import time

import pytest

import _sql_plan_guard as guard
from conftest import load_script, redirect_paths


@pytest.fixture
def app(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    app = sys.modules["cctally"]
    # Schema work is outside recurring-path capture (its FILE policy is covered
    # by test_901_connection_policy.py).
    app.open_db().close()
    app.open_cache_db().close()
    app.open_conversations_db(attach_cache=False).close()
    return app


def _iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat().replace(
        "+00:00", "Z")


def _insert(conn, app, *, row_id, captured, weekly_reset, five_reset,
            weekly=20, five=30, account="unattributed", held=0):
    start, end = _iso(weekly_reset - 7 * 86400), _iso(weekly_reset)
    conn.execute(
        "INSERT INTO weekly_usage_snapshots "
        "(id, captured_at_utc, week_start_date, week_end_date, week_start_at, "
        "week_end_at, weekly_percent, five_hour_percent, five_hour_resets_at, "
        "five_hour_window_key, source, payload_json, account_key, "
        "weekly_observation_held) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
        "'statusline', '{}', ?, ?)",
        (row_id, _iso(captured), start[:10], end[:10], start, end, weekly, five,
         _iso(five_reset), app._canonical_5h_window_key(five_reset), account, held),
    )


def _projection_statements(recorder):
    return [s for s in recorder.statements
            if "_cctally_statusline._read_db_projection_once" in s.call_sites
            and s.sql.startswith("SELECT id,")]


@pytest.mark.parametrize("temp_store", ["MEMORY"])
def test_projection_select_plans_never_build_history_sized_temp_structures(
    app, monkeypatch, temp_store,
):
    now = int(time.time())
    conn = app.open_db()
    try:
        for row_id in range(1, 65):
            _insert(conn, app, row_id=row_id, captured=now - row_id,
                    weekly_reset=now + 3 * 86400, five_reset=now + 7200)
        conn.commit()
    finally:
        conn.close()
    store = importlib.import_module("_cctally_store")
    monkeypatch.setattr(store, "WRITER_TEMP_STORE", temp_store)
    # #787 / #861: the projection reads in a query session, which selects its
    # own temp store at connect.
    access = importlib.import_module("_cctally_store_access")
    monkeypatch.setattr(access, "QUERY_TEMP_STORE", temp_store)
    with guard.capture_sql_plans(temp_store=temp_store) as recorder:
        result = app._read_db_projection_once(account_key="unattributed")
    statements = _projection_statements(recorder)
    assert len(statements) == 2, "both quota-axis projection SELECTs executed"
    assert {s.temp_store for s in statements} == {
        2 if temp_store == "MEMORY" else 1}
    assert result.seven_day.percent == 20 and result.five_hour.percent == 30
    findings = list(guard.temp_findings(statements))
    assert not findings, guard.format_findings(findings)


def _read_in_scan_order(monkeypatch, sl, reverse):
    """Run the projection's snapshot with SQLite's unordered scans reversed.

    #787 / #861 AD21: the projection reads one `query(command)` session
    (`open_command_session("stats")`), not `open_db`, so the scan order is set
    on that session's connection. A count proves the projection took it."""
    access = sl._store_access
    real_open = access.open_command_session
    taken = []

    def open_in_scan_order(primary, **kwargs):
        session, phase = real_open(primary, **kwargs)
        if primary == "stats":
            session.conn.execute(
                f"PRAGMA reverse_unordered_selects = {int(reverse)}")
            taken.append(primary)
        return session, phase

    monkeypatch.setattr(access, "open_command_session", open_in_scan_order)
    return taken


@pytest.mark.parametrize("reverse", [True])
@pytest.mark.parametrize("active", ["account-a"])
def test_projection_is_independent_of_insertion_and_scan_order(
    app, monkeypatch, reverse, active,
):
    accounts = importlib.import_module("_lib_accounts")
    other = accounts.account_key(
        "claude", "account-b" if active == "account-a" else "account-a")
    active = accounts.account_key("claude", active)
    sl = importlib.import_module("_cctally_statusline")
    monkeypatch.setattr(sl, "_statusline_active_account", lambda: active)
    now = int(time.time())
    reset, five_reset = now + 3 * 86400, now + 7200
    rows = [
        # Newer canonical window wins even over a later-captured older window.
        dict(row_id=1, captured=now - 1, weekly_reset=reset - 86400,
             five_reset=five_reset - 600, weekly=99, five=99),
        # Larger id cannot override a genuinely later capture.
        dict(row_id=20, captured=now - 30, weekly_reset=reset,
             five_reset=five_reset, weekly=88, five=88),
        dict(row_id=2, captured=now - 10, weekly_reset=reset,
             five_reset=five_reset, weekly=21, five=31),
        # Equal capture: explicit id wins, independent of physical scan order.
        dict(row_id=3, captured=now - 10, weekly_reset=reset,
             five_reset=five_reset, weekly=22, five=32),
        # Held weekly is excluded while its independently observed 5h survives.
        dict(row_id=4, captured=now - 5, weekly_reset=reset,
             five_reset=five_reset, weekly=98, five=33, held=1),
    ]
    conn = app.open_db()
    try:
        for row in reversed(rows) if reverse else rows:
            _insert(conn, app, account=active, **row)
        _insert(conn, app, row_id=100, captured=now, weekly_reset=reset + 86400,
                five_reset=five_reset + 600, weekly=97, five=97,
                account=other)
        conn.commit()
    finally:
        conn.close()
    taken = _read_in_scan_order(monkeypatch, sl, reverse)
    projection = app._read_db_projection_once(account_key=active)
    assert taken == ["stats"], "the projection left the scan-order seam"
    assert projection.seven_day.percent == 22
    assert projection.seven_day.captured_at == now - 10
    assert projection.five_hour.percent == 33
    assert projection.five_hour.captured_at == now - 5


@pytest.mark.parametrize("reverse", [False])
def test_projection_preserves_weekly_credit_and_five_hour_reset_floors(
    app, monkeypatch, reverse,
):
    now = int(time.time())
    reset, five_reset, floor = now + 3 * 86400, now + 7200, now - 10
    conn = app.open_db()
    try:
        # The boundary itself is eligible; the higher pre-credit row is not.
        for row_id, captured, weekly, five in (
            (1, floor, 20, 5), (2, floor - 1, 90, 80),
        ):
            _insert(conn, app, row_id=row_id, captured=captured,
                    weekly_reset=reset, five_reset=five_reset,
                    weekly=weekly, five=five)
        conn.execute(
            "INSERT INTO weekly_credit_floors (week_start_date, effective_at_utc, "
            "observed_pre_credit_pct, applied_at_utc) VALUES (?, ?, 90, ?)",
            (_iso(reset - 7 * 86400)[:10], _iso(floor), _iso(floor)),
        )
        event_id = conn.execute(
            "INSERT INTO five_hour_reset_events (detected_at_utc, "
            "five_hour_window_key, prior_percent, post_percent, "
            "effective_reset_at_utc) VALUES (?, ?, 80, 5, ?)",
            (_iso(floor), app._canonical_5h_window_key(five_reset), _iso(floor)),
        ).lastrowid
        conn.commit()
    finally:
        conn.close()
    sl = importlib.import_module("_cctally_statusline")
    taken = _read_in_scan_order(monkeypatch, sl, reverse)
    projection = app._read_db_projection_once(account_key="unattributed")
    assert taken == ["stats"], "the projection left the scan-order seam"
    assert projection.seven_day.percent == 20
    assert projection.seven_day.reset_generation == floor
    assert projection.five_hour.percent == 5
    # #832: the generation is LOGICAL (effective|detected|journal identity),
    # never the rowid.
    assert event_id > 0
    assert projection.five_hour.reset_generation.startswith(_iso(floor) + "|")


def _command(app, monkeypatch, argv, payload):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(
        io.BytesIO(json.dumps(payload).encode())))
    args = app.build_parser().parse_args(argv)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert args.func(args) == 0
    return out.getvalue()


def test_f2_render_path_does_no_journal_cutover_or_index_work(app, monkeypatch):
    """#825/#832 case F2 (C4): a full CLI statusline render captures and spools
    one bound candidate and does nothing else new — it opens no journal file,
    appends nothing, never establishes the account-bound cutover and runs no
    SQL from the journal/ingest machinery. The detached reducer (stubbed here,
    exactly where the real render forks it) owns all of that."""
    import builtins
    import os

    now = int(time.time())
    core = importlib.import_module("_cctally_core")
    journal = importlib.import_module("_cctally_journal")
    sl = importlib.import_module("_cctally_statusline")
    core.CLAUDE_JSON_PATH.write_text(json.dumps({"oauthAccount": {
        "accountUuid": "render-A", "emailAddress": "a@example.test"}}))
    core._ACTIVE_CLAUDE_ACCOUNT_CACHE.update(sig=None, identity=None)
    forks = []
    monkeypatch.setattr(sl, "_dispatch_render_worker", lambda reservation: (
        forks.append(reservation), sl._release_reservation(reservation)))
    monkeypatch.setattr(app, "_statusline_oauth_tick", lambda: None)
    forbidden = []
    for name in ("ensure_account_bound_cutover", "find_account_bound_cutover",
                 "append_record", "append_records", "run_stats_ingest",
                 "append_legacy_spool_activity", "capture_legacy_spool_state"):
        monkeypatch.setattr(journal, name, lambda *a, _n=name, **k: (
            forbidden.append(_n), (_ for _ in ()).throw(AssertionError(_n)))[1])
    journal_dir = str(core.JOURNAL_DIR)
    opened = []
    real_open, real_os_open = builtins.open, os.open

    def tracking_open(file, *args, **kwargs):
        if str(file).startswith(journal_dir):
            opened.append(str(file))
        return real_open(file, *args, **kwargs)

    def tracking_os_open(path, *args, **kwargs):
        if str(path).startswith(journal_dir):
            opened.append(str(path))
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", tracking_open)
    monkeypatch.setattr(os, "open", tracking_os_open)
    payload = {"session_id": "render-f2", "rate_limits": {
        "seven_day": {"used_percentage": 20, "resets_at": _iso(now + 3 * 86400)},
        "five_hour": {"used_percentage": 30, "resets_at": _iso(now + 7200)},
    }}
    with guard.capture_sql_plans() as recorder:
        output = _command(app, monkeypatch, ["statusline", "--no-color"], payload)
    assert output.endswith("\n")
    assert forks, "the render must hand the bound candidate to the detached reducer"
    assert forbidden == []
    assert opened == []
    assert not core.ACCOUNT_BOUND_CUTOVER_CACHE_PATH.exists()
    assert not list(core.JOURNAL_DIR.glob("*.jsonl"))
    for statement in recorder.statements:
        # #787 / #861: a query session's own identity read (5.13 step 6)
        # validates through `_cctally_store`; it reads, and is no index work.
        if "_cctally_store_access._read_store" in statement.call_sites:
            continue
        assert not any(site.startswith(("_cctally_journal.", "_cctally_store."))
                       for site in statement.call_sites), statement
    candidates = list((core.STATUSLINE_ACCOUNT_BOUND_DIR / "accounts").glob(
        "*/candidates/*.json"))
    assert len(candidates) == 1
    assert not core.STATUSLINE_CANDIDATE_DIR.exists()
