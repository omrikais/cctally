"""Tests for /api/block/:start_at — detail builder + HTTP handler."""
import datetime as dt

import pytest

from conftest import load_script
# `start` is aliased because this file also binds `start` as an ordinary
# local in several tests, and a module-level name a function reassigns is a
# local for that whole function.
from tests._support_http import (
    PRESENCE_BACKSTOP_SECONDS, start as start_accept_loop, stop)


def _make_entry(ns, *, ts: dt.datetime, model: str,
                input_tokens=100, output_tokens=50,
                cache_create=1000, cache_read=5000):
    UsageEntry = ns["UsageEntry"]
    return UsageEntry(
        timestamp=ts,
        model=model,
        usage={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_creation_input_tokens": cache_create,
            "cache_read_input_tokens": cache_read,
        },
        cost_usd=None,
        source_path="/tmp/synth.jsonl",
    )


def test_build_block_detail_completed_block_shape():
    ns = load_script()
    start = dt.datetime(2026, 4, 26, 9, 0, tzinfo=dt.timezone.utc)
    end = start + dt.timedelta(hours=5)
    entries = [
        _make_entry(ns, ts=start + dt.timedelta(minutes=10),
                    model="claude-opus-4-5-20251101"),
        _make_entry(ns, ts=start + dt.timedelta(minutes=90),
                    model="claude-opus-4-5-20251101"),
        _make_entry(ns, ts=start + dt.timedelta(minutes=200),
                    model="claude-sonnet-4-6-20251015"),
    ]
    block = ns["_build_activity_block"](
        entries, start, end,
        now=end + dt.timedelta(hours=1),  # block is completed
        mode="auto",
        anchor="recorded",
    )
    detail = ns["_build_block_detail"](block, entries)
    # Schema fields all present
    for k in ("start_at", "end_at", "actual_end_at", "anchor", "is_active",
              "label", "entries_count", "cost_usd", "total_tokens",
              "input_tokens", "output_tokens", "cache_creation_tokens",
              "cache_read_tokens", "cache_hit_pct", "models",
              "burn_rate", "projection", "samples"):
        assert k in detail, f"missing {k}"
    # Completed block: burn + projection are null
    assert detail["is_active"] is False
    assert detail["burn_rate"] is None
    assert detail["projection"] is None
    assert detail["entries_count"] == 3
    assert detail["anchor"] == "recorded"
    # Samples carry per-entry cumulative cost in entry order
    assert len(detail["samples"]) == 3
    cums = [s["cum"] for s in detail["samples"]]
    assert cums == sorted(cums)  # monotone non-decreasing


def test_build_block_detail_reconcile_invariant():
    """Sum of per-entry costs (last cumulative sample) must equal
    block.cost_usd within the project's 1e-9 USD tolerance."""
    ns = load_script()
    start = dt.datetime(2026, 4, 26, 9, 0, tzinfo=dt.timezone.utc)
    end = start + dt.timedelta(hours=5)
    entries = [
        _make_entry(ns, ts=start + dt.timedelta(minutes=i * 7),
                    model="claude-opus-4-5-20251101")
        for i in range(20)
    ]
    block = ns["_build_activity_block"](
        entries, start, end,
        now=end + dt.timedelta(hours=1),
        mode="auto", anchor="recorded",
    )
    detail = ns["_build_block_detail"](block, entries)
    last_cum = detail["samples"][-1]["cum"]
    assert abs(last_cum - detail["cost_usd"]) < 1e-9


def test_build_block_detail_active_block_has_burn_and_projection():
    ns = load_script()
    start = dt.datetime(2026, 4, 26, 14, 0, tzinfo=dt.timezone.utc)
    end = start + dt.timedelta(hours=5)
    now = start + dt.timedelta(hours=2)  # mid-window
    entries = [
        _make_entry(ns, ts=start + dt.timedelta(minutes=15),
                    model="claude-opus-4-5-20251101"),
        _make_entry(ns, ts=start + dt.timedelta(minutes=80),
                    model="claude-opus-4-5-20251101"),
    ]
    block = ns["_build_activity_block"](
        entries, start, end, now=now, mode="auto", anchor="recorded",
    )
    detail = ns["_build_block_detail"](block, entries)
    assert detail["is_active"] is True
    assert detail["burn_rate"] is not None
    assert detail["projection"] is not None
    assert "tokens_per_minute" in detail["burn_rate"]
    assert "cost_per_hour" in detail["burn_rate"]
    assert "total_tokens" in detail["projection"]
    assert "total_cost_usd" in detail["projection"]
    assert "remaining_minutes" in detail["projection"]


def test_build_block_detail_cache_hit_pct_null_when_zero_denominator():
    ns = load_script()
    start = dt.datetime(2026, 4, 26, 9, 0, tzinfo=dt.timezone.utc)
    end = start + dt.timedelta(hours=5)
    entries = [
        _make_entry(ns, ts=start + dt.timedelta(minutes=10),
                    model="claude-opus-4-5-20251101",
                    input_tokens=0, cache_create=0, cache_read=0),
    ]
    block = ns["_build_activity_block"](
        entries, start, end,
        now=end + dt.timedelta(hours=1),
        mode="auto", anchor="recorded",
    )
    detail = ns["_build_block_detail"](block, entries)
    assert detail["cache_hit_pct"] is None


def test_build_block_detail_cache_hit_pct_includes_cache_creation():
    """cache_hit_pct denominator MUST include cache_creation_tokens.
    Real-world data from a heavy-cache active block where the bug
    surfaced as 100.0% in the dashboard modal: input=817,
    cache_create=1,425,691, cache_read=41,689,401. Correct ratio is
    cache_read / (input + cache_create + cache_read) ≈ 96.69%.
    Without cache_creation in the denominator the ratio inflates to
    99.998% which floor-rounds to 100.0% on display.
    """
    ns = load_script()
    start = dt.datetime(2026, 4, 26, 17, 30, tzinfo=dt.timezone.utc)
    end = start + dt.timedelta(hours=5)
    entries = [
        _make_entry(ns, ts=start + dt.timedelta(minutes=10),
                    model="claude-opus-4-5-20251101",
                    input_tokens=817, output_tokens=286769,
                    cache_create=1_425_691, cache_read=41_689_401),
    ]
    block = ns["_build_activity_block"](
        entries, start, end,
        now=end + dt.timedelta(hours=1),
        mode="auto", anchor="recorded",
    )
    detail = ns["_build_block_detail"](block, entries)
    expected = (41_689_401 / (817 + 1_425_691 + 41_689_401)) * 100.0
    assert abs(detail["cache_hit_pct"] - expected) < 1e-9
    # Sanity: the bug used to display 100.0% — assert the fix is well
    # below that threshold, not just numerically close to expected.
    assert detail["cache_hit_pct"] < 97.0


# ---- HTTP endpoint tests (Task 2) ----

import json
import pathlib
import socket
import sys
import threading
import urllib.parse
from http.client import HTTPConnection
from types import SimpleNamespace


def _start_dashboard_server(ns, tmp_path, monkeypatch):
    """Boot a real DashboardHTTPHandler against a fixture cache.

    Mirrors the pattern in tests/test_dashboard_api_events.py — see that
    file for the canonical wiring.
    """
    from conftest import redirect_paths
    redirect_paths(ns, monkeypatch, tmp_path)
    sys.path.insert(0, str(pathlib.Path(ns["__file__"]).resolve().parent))

    # Seed one block worth of entries via cache.db (Apr 22, 14:00 UTC).
    # Minute offsets exceed 59 (90, 150) — convert to wall-clock via timedelta.
    cache = ns["open_cache_db"]()
    block_start = dt.datetime(2026, 4, 22, 14, 0, tzinfo=dt.timezone.utc)
    cache.executemany(
        """INSERT INTO session_entries
        (source_path, line_offset, timestamp_utc, model,
         input_tokens, output_tokens, cache_create_tokens, cache_read_tokens)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            ("/x.jsonl", i,
             (block_start + dt.timedelta(minutes=m)).isoformat(),
             "claude-opus-4-5-20251101", 100, 50, 1000, 5000)
            for i, m in enumerate([5, 20, 45, 90, 150])
        ],
    )
    cache.commit()

    # Build a snapshot, install class attrs the handler reads, start server.
    import socketserver
    HandlerCls = ns["DashboardHTTPHandler"]
    SnapshotRef = ns["_SnapshotRef"]
    SSEHub = ns["SSEHub"]
    DataSnapshot = ns["DataSnapshot"]

    snap = DataSnapshot(
        current_week=None, forecast=None, trend=[], sessions=[],
        last_sync_at=None, last_sync_error=None,
        generated_at=ns["dt"].datetime(2026, 4, 22, 20, 0,
                                        tzinfo=ns["dt"].timezone.utc),
        percent_milestones=[], weekly_history=[],
        weekly_periods=[], monthly_periods=[],
        blocks_panel=[], daily_panel=[],
    )
    HandlerCls.snapshot_ref = SnapshotRef(snap)
    HandlerCls.hub = SSEHub()
    HandlerCls.sync_lock = threading.Lock()
    HandlerCls.run_sync_now = staticmethod(lambda: None)

    srv = socketserver.TCPServer(("127.0.0.1", 0), HandlerCls)
    srv._test_thread = start_accept_loop(srv)
    return srv


def test_api_block_endpoint_happy_path(tmp_path, monkeypatch):
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        start_at = "2026-04-22T14:00:00+00:00"
        encoded = urllib.parse.quote(start_at, safe="")
        c = HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", f"/api/block/{encoded}")
        r = c.getresponse()
        assert r.status == 200, r.status
        body = json.loads(r.read())
        assert body["start_at"] == start_at
        assert body["entries_count"] == 5
        assert isinstance(body["samples"], list) and len(body["samples"]) == 5
        # Reconcile holds across the wire too
        assert abs(body["samples"][-1]["cum"] - body["cost_usd"]) < 1e-9
    finally:
        stop(srv, srv._test_thread)


def test_api_block_endpoint_uses_recorded_membership_when_windows_overlap(
    tmp_path, monkeypatch,
):
    """A reset shift can make adjacent canonical 5h windows overlap.

    The grouping kernel assigns every overlap entry to exactly one recorded
    window (the earlier reset wins).  The detail route must use that same
    membership instead of selecting every entry in the target's raw time
    interval, or its cumulative samples exceed ``block.cost_usd`` and the
    reconcile assertion returns HTTP 500.
    """
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        prior_start = dt.datetime(2026, 4, 22, 9, 30, tzinfo=dt.timezone.utc)
        prior_reset = dt.datetime(2026, 4, 22, 14, 30, tzinfo=dt.timezone.utc)
        target_start = dt.datetime(2026, 4, 22, 14, 0, tzinfo=dt.timezone.utc)
        target_reset = dt.datetime(2026, 4, 22, 19, 0, tzinfo=dt.timezone.utc)

        stats = ns["open_db"]()
        try:
            for start, reset, closed in (
                (prior_start, prior_reset, 1),
                (target_start, target_reset, 0),
            ):
                stats.execute(
                    "INSERT INTO five_hour_blocks ("
                    "  five_hour_window_key, five_hour_resets_at, block_start_at,"
                    "  first_observed_at_utc, last_observed_at_utc,"
                    "  final_five_hour_percent, total_cost_usd, is_closed,"
                    "  created_at_utc, last_updated_at_utc"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        int(reset.timestamp() // 600 * 600),
                        reset.isoformat(), start.isoformat(),
                        start.isoformat(), reset.isoformat(),
                        10.0, 0.0, closed,
                        start.isoformat(), reset.isoformat(),
                    ),
                )
            stats.commit()
        finally:
            stats.close()

        encoded = urllib.parse.quote(target_start.isoformat(), safe="")
        c = HTTPConnection("127.0.0.1", srv.server_address[1], timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", f"/api/block/{encoded}")
        r = c.getresponse()
        assert r.status == 200, r.status
        body = json.loads(r.read())

        # The seeded entries at 14:05 and 14:20 fall in both raw intervals,
        # but the grouping kernel assigns them to the prior 14:30 reset.  The
        # current block owns only 14:45, 15:30 and 16:30.
        assert body["entries_count"] == 3
        assert len(body["samples"]) == 3
        assert body["samples"][0]["t"] == "2026-04-22T14:45:00+00:00"
        assert abs(body["samples"][-1]["cum"] - body["cost_usd"]) < 1e-9
    finally:
        stop(srv, srv._test_thread)


def test_api_block_endpoint_404_unknown_start_at(tmp_path, monkeypatch):
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        encoded = urllib.parse.quote("2030-01-01T00:00:00+00:00", safe="")
        c = HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", f"/api/block/{encoded}")
        r = c.getresponse()
        assert r.status == 404
    finally:
        stop(srv, srv._test_thread)


def test_api_block_endpoint_400_malformed_start_at(tmp_path, monkeypatch):
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        c = HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", "/api/block/not-a-datetime")
        r = c.getresponse()
        assert r.status == 400
    finally:
        stop(srv, srv._test_thread)


def _raw_get(port, path):
    chunks = []
    sock = socket.create_connection(("127.0.0.1", port), timeout=PRESENCE_BACKSTOP_SECONDS)
    try:
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Connection: close\r\n\r\n".encode()
        )
        while True:
            block = sock.recv(65536)
            if not block:
                break
            chunks.append(block)
    except OSError:
        pass
    finally:
        sock.close()
    return b"".join(chunks)


def test_api_block_preparation_failure_returns_one_500(tmp_path, monkeypatch):
    ns = load_script()
    monkeypatch.setitem(
        ns, "_load_recorded_five_hour_windows",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("prepare boom")
        ),
    )
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    encoded = urllib.parse.quote("2026-04-22T14:00:00+00:00", safe="")
    try:
        raw = _raw_get(srv.server_address[1], f"/api/block/{encoded}")
    finally:
        stop(srv, srv._test_thread)

    assert raw.count(b"HTTP/1.") == 1, raw[:400]
    assert raw.split(b"\r\n", 1)[0].split()[1:2] == [b"500"], raw[:200]


def test_api_block_committed_404_failure_never_appends_a_second_response(
        tmp_path, monkeypatch):
    """The not-found body is already committed when its write fails."""
    ns = load_script()
    handler = ns["DashboardHTTPHandler"]
    real_block = handler._handle_get_block_detail
    fired = []

    def fail_first_body_write(self, path):
        real_write = self.wfile.write

        def write(data):
            if data[:1] == b"{" and not fired:
                fired.append(bytes(data))
                raise BrokenPipeError("simulated peer gone mid-body")
            return real_write(data)

        self.wfile.write = write
        try:
            return real_block(self, path)
        finally:
            self.wfile.write = real_write

    monkeypatch.setattr(handler, "_handle_get_block_detail", fail_first_body_write)
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    encoded = urllib.parse.quote("2030-01-01T00:00:00+00:00", safe="")
    try:
        raw = _raw_get(srv.server_address[1], f"/api/block/{encoded}")
    finally:
        stop(srv, srv._test_thread)

    assert fired, "the injected block 404 body failure never fired"
    assert raw.split(b"\r\n", 1)[0].split()[1:2] == [b"404"], raw[:200]
    assert raw.count(b"HTTP/1.") == 1, (
        "a second HTTP response followed the committed block response: %r"
        % (raw[:400],)
    )


def _start_dashboard_server_with_neighbour_block(ns, tmp_path, monkeypatch):
    """Same as `_start_dashboard_server` but seeds an extra entry 2h
    BEFORE the requested block. Reproduces the cross-week-boundary
    scenario that used to 404 when the detail handler grouped entries
    over a wider window than the panel did.
    """
    from conftest import redirect_paths
    redirect_paths(ns, monkeypatch, tmp_path)
    sys.path.insert(0, str(pathlib.Path(ns["__file__"]).resolve().parent))

    cache = ns["open_cache_db"]()
    block_start = dt.datetime(2026, 4, 22, 14, 0, tzinfo=dt.timezone.utc)
    # Two entries inside the requested block AND one entry 2h before it
    # (which is < BLOCK_DURATION away — the bug case). The earlier entry
    # would heuristic-anchor a block at 12:00, swallowing the 14:00 entries
    # if the detail handler doesn't filter to [start_at, end_at) before
    # grouping.
    rows = [
        ("/x.jsonl", 0,
         (block_start - dt.timedelta(hours=2)).isoformat(),
         "claude-opus-4-5-20251101", 100, 50, 1000, 5000),
        ("/x.jsonl", 1,
         (block_start + dt.timedelta(minutes=10)).isoformat(),
         "claude-opus-4-5-20251101", 100, 50, 1000, 5000),
        ("/x.jsonl", 2,
         (block_start + dt.timedelta(minutes=120)).isoformat(),
         "claude-opus-4-5-20251101", 100, 50, 1000, 5000),
    ]
    cache.executemany(
        """INSERT INTO session_entries
        (source_path, line_offset, timestamp_utc, model,
         input_tokens, output_tokens, cache_create_tokens, cache_read_tokens)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )
    cache.commit()

    import socketserver
    HandlerCls = ns["DashboardHTTPHandler"]
    SnapshotRef = ns["_SnapshotRef"]
    SSEHub = ns["SSEHub"]
    DataSnapshot = ns["DataSnapshot"]
    snap = DataSnapshot(
        current_week=None, forecast=None, trend=[], sessions=[],
        last_sync_at=None, last_sync_error=None,
        generated_at=ns["dt"].datetime(2026, 4, 22, 20, 0,
                                        tzinfo=ns["dt"].timezone.utc),
        percent_milestones=[], weekly_history=[],
        weekly_periods=[], monthly_periods=[],
        blocks_panel=[], daily_panel=[],
    )
    HandlerCls.snapshot_ref = SnapshotRef(snap)
    HandlerCls.hub = SSEHub()
    HandlerCls.sync_lock = threading.Lock()
    HandlerCls.run_sync_now = staticmethod(lambda: None)
    srv = socketserver.TCPServer(("127.0.0.1", 0), HandlerCls)
    srv._test_thread = start_accept_loop(srv)
    return srv


def test_api_block_endpoint_ignores_entries_outside_requested_window(
    tmp_path, monkeypatch,
):
    """Regression: an entry less than BLOCK_DURATION before start_at must
    not bleed into the grouping and shift the heuristic anchor. The
    panel filters entries to the week before grouping; the detail
    handler must mirror that discipline (filter to [start_at, end_at)).
    """
    ns = load_script()
    srv = _start_dashboard_server_with_neighbour_block(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        start_at = "2026-04-22T14:00:00+00:00"
        encoded = urllib.parse.quote(start_at, safe="")
        c = HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", f"/api/block/{encoded}")
        r = c.getresponse()
        assert r.status == 200, r.status
        body = json.loads(r.read())
        # Block starts where requested (NOT shifted earlier by the 12:00
        # entry).
        assert body["start_at"] == start_at
        # Only the two entries inside [14:00, 19:00) are counted.
        assert body["entries_count"] == 2
    finally:
        stop(srv, srv._test_thread)


def _start_dashboard_server_floor_band_trap(ns, tmp_path, monkeypatch):
    """Seed a stats.db + cache.db with a floor-band-trap shape.

    Mirrors `tests/fixtures/blocks/floor-band-trap`: a prior canonical
    block whose ``five_hour_resets_at`` is OFF the 10-min floor
    (T:39:59 UTC) plus a following block on a :40:00 boundary. The
    8 dense entries in the floor band [T:30, T:39:59) UTC are the trap
    — pre-#76 they got routed into a phantom heuristic block and the
    detail handler 404'd against the EXACT bs of the prior block
    (because panel + detail computed different ``start_time`` shapes).
    """
    from conftest import redirect_paths
    redirect_paths(ns, monkeypatch, tmp_path)
    sys.path.insert(0, str(pathlib.Path(ns["__file__"]).resolve().parent))

    prior_bs   = dt.datetime(2026, 4, 15, 4, 39, 59, tzinfo=dt.timezone.utc)
    prior_rs   = dt.datetime(2026, 4, 15, 9, 39, 59, tzinfo=dt.timezone.utc)
    active_bs  = dt.datetime(2026, 4, 15, 9, 40, 0,  tzinfo=dt.timezone.utc)
    active_rs  = dt.datetime(2026, 4, 15, 14, 40, 0, tzinfo=dt.timezone.utc)
    as_of      = dt.datetime(2026, 4, 15, 9, 45, 0,  tzinfo=dt.timezone.utc)
    # Pin _command_as_of via the CCTALLY_AS_OF env hook so the handler
    # sees the active block as alive.
    monkeypatch.setenv("CCTALLY_AS_OF", as_of.isoformat())

    # Seed stats.db: weekly snapshots + canonical five_hour_blocks rows.
    statsdb = ns["open_db"]()
    week_start = (prior_rs.replace(hour=0, minute=0, second=0, microsecond=0)
                  - dt.timedelta(days=3))
    week_end = week_start + dt.timedelta(days=7)
    statsdb.execute(
        """INSERT INTO weekly_usage_snapshots
           (captured_at_utc, week_start_date, week_end_date,
            week_start_at, week_end_at, weekly_percent,
            page_url, source, payload_json,
            five_hour_percent, five_hour_resets_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        ((prior_rs - dt.timedelta(seconds=10)).isoformat(),
         week_start.date().isoformat(), week_end.date().isoformat(),
         week_start.isoformat(), week_end.isoformat(),
         20.0, None, "fixture", "{}",
         80.0, prior_rs.isoformat()),
    )
    statsdb.execute(
        """INSERT INTO weekly_usage_snapshots
           (captured_at_utc, week_start_date, week_end_date,
            week_start_at, week_end_at, weekly_percent,
            page_url, source, payload_json,
            five_hour_percent, five_hour_resets_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (as_of.isoformat(),
         week_start.date().isoformat(), week_end.date().isoformat(),
         week_start.isoformat(), week_end.isoformat(),
         25.0, None, "fixture", "{}",
         5.0, active_rs.isoformat()),
    )
    prior_window_key  = int(prior_rs.timestamp())  - (int(prior_rs.timestamp())  % 600)
    active_window_key = int(active_rs.timestamp()) - (int(active_rs.timestamp()) % 600)
    statsdb.execute(
        "INSERT INTO five_hour_blocks ("
        "  five_hour_window_key, five_hour_resets_at, block_start_at,"
        "  first_observed_at_utc, last_observed_at_utc,"
        "  final_five_hour_percent, total_cost_usd, is_closed,"
        "  created_at_utc, last_updated_at_utc"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (prior_window_key, prior_rs.isoformat(), prior_bs.isoformat(),
         prior_bs.isoformat(), prior_rs.isoformat(),
         80.0, 0.0, 1,
         prior_bs.isoformat(), prior_rs.isoformat()),
    )
    statsdb.execute(
        "INSERT INTO five_hour_blocks ("
        "  five_hour_window_key, five_hour_resets_at, block_start_at,"
        "  first_observed_at_utc, last_observed_at_utc,"
        "  final_five_hour_percent, total_cost_usd, is_closed,"
        "  created_at_utc, last_updated_at_utc"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (active_window_key, active_rs.isoformat(), active_bs.isoformat(),
         active_bs.isoformat(), as_of.isoformat(),
         5.0, 0.0, 0,
         active_bs.isoformat(), as_of.isoformat()),
    )
    statsdb.commit()

    # Seed cache.db with prior-block + floor-band + active-block entries.
    cache = ns["open_cache_db"]()
    rows = []
    idx = 0
    for i in range(4):
        ts = dt.datetime(2026, 4, 15, 8, 0, i * 10, tzinfo=dt.timezone.utc)
        rows.append(("/x.jsonl", idx, ts.isoformat(),
                     "claude-opus-4-5-20251101", 100, 200, 0, 0))
        idx += 1
    for i in range(8):  # floor-band TRAP
        ts = dt.datetime(2026, 4, 15, 9, 30 + i, 0, tzinfo=dt.timezone.utc)
        rows.append(("/x.jsonl", idx, ts.isoformat(),
                     "claude-opus-4-5-20251101", 300, 400, 0, 0))
        idx += 1
    for i in range(3):
        ts = dt.datetime(2026, 4, 15, 9, 42 + i, 0, tzinfo=dt.timezone.utc)
        rows.append(("/x.jsonl", idx, ts.isoformat(),
                     "claude-opus-4-5-20251101", 500, 600, 0, 0))
        idx += 1
    cache.executemany(
        """INSERT INTO session_entries
        (source_path, line_offset, timestamp_utc, model,
         input_tokens, output_tokens, cache_create_tokens, cache_read_tokens)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )
    cache.commit()

    import socketserver
    HandlerCls = ns["DashboardHTTPHandler"]
    SnapshotRef = ns["_SnapshotRef"]
    SSEHub = ns["SSEHub"]
    DataSnapshot = ns["DataSnapshot"]
    snap = DataSnapshot(
        current_week=None, forecast=None, trend=[], sessions=[],
        last_sync_at=None, last_sync_error=None,
        generated_at=as_of,
        percent_milestones=[], weekly_history=[],
        weekly_periods=[], monthly_periods=[],
        blocks_panel=[], daily_panel=[],
    )
    HandlerCls.snapshot_ref = SnapshotRef(snap)
    HandlerCls.hub = SSEHub()
    HandlerCls.sync_lock = threading.Lock()
    HandlerCls.run_sync_now = staticmethod(lambda: None)
    srv = socketserver.TCPServer(("127.0.0.1", 0), HandlerCls)
    srv._test_thread = start_accept_loop(srv)
    return srv


def test_block_detail_floor_band_trap_returns_exact_window(
    tmp_path, monkeypatch,
):
    """Regression for issue #76 — /api/block/:start_at must accept the
    EXACT canonical bs (e.g. ``2026-04-15T04:39:59+00:00``) and return
    the floor-band entries inside the prior block. Pre-fix this 404'd
    because the panel built the prior block with a floored start
    (04:30) while the click came in on the exact bs (04:39:59).
    """
    ns = load_script()
    srv = _start_dashboard_server_floor_band_trap(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]

        # 1. Prior block — exact bs hit (was 404 pre-fix).
        prior_start = "2026-04-15T04:39:59+00:00"
        encoded = urllib.parse.quote(prior_start, safe="")
        c = HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", f"/api/block/{encoded}")
        r = c.getresponse()
        assert r.status == 200, r.status
        body = json.loads(r.read())
        assert body["start_at"] == prior_start
        # start_at echoes the EXACT canonical bs (04:39:59) — the lookup
        # key — while the display `label` rounds the reset jitter to the
        # nearest 10-min boundary (:39:59 → :40). The two must not be
        # conflated: rounding start_at would 404 the exact-bs lookup.
        # tz-robust: label is "%H:%M %b %d <tz>"; the host zone shifts the
        # hour but the rounded minute field stays :40 (was :39 pre-fix).
        assert body["label"][3:5] == "40", body["label"]
        assert ":39" not in body["label"], body["label"]
        # 4 prior + 8 floor-band entries == 12 inside [04:39:59, 09:39:59).
        assert body["entries_count"] == 12, body["entries_count"]
        assert body["anchor"] == "recorded"
        assert body["is_active"] is False

        # 2. Active block — bs on the :40 boundary.
        active_start = "2026-04-15T09:40:00+00:00"
        encoded = urllib.parse.quote(active_start, safe="")
        c = HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", f"/api/block/{encoded}")
        r = c.getresponse()
        assert r.status == 200, r.status
        body = json.loads(r.read())
        assert body["start_at"] == active_start
        assert body["entries_count"] == 3
        assert body["is_active"] is True
        assert body["anchor"] == "recorded"

        # 3. Floored prior bs (legacy shape, 04:30) → 404. The exact
        # canonical window no longer renders at the floored start.
        floored_start = "2026-04-15T04:30:00+00:00"
        encoded = urllib.parse.quote(floored_start, safe="")
        c = HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", f"/api/block/{encoded}")
        r = c.getresponse()
        assert r.status == 404, r.status
    finally:
        stop(srv, srv._test_thread)


# ---- #751a: a journal-stamped closed block reads its retained facts ----


_FROZEN_START = "2026-04-22T14:00:00+00:00"
_FROZEN_COST = 4.5
_FROZEN_TOKENS = {
    "total_input_tokens": 700,
    "total_output_tokens": 210,
    "total_cache_create_tokens": 3400,
    "total_cache_read_tokens": 18000,
}


_FROZEN_CHILDREN = (
    ("claude-opus-4-5-20251101", 500, 150, 2400, 13000, 3.0, 4),
    ("claude-sonnet-4-6-20251015", 200, 60, 1000, 5000, 1.5, 2),
)


def _freeze_block_facts(ns, *, journal_id=4242, children=_FROZEN_CHILDREN):
    """Stamp the 14:00 block closed and give it retained parent + children."""
    conn = ns["open_db"]()
    try:
        conn.execute(
            """
            INSERT INTO five_hour_blocks (
              five_hour_window_key, five_hour_resets_at, block_start_at,
              first_observed_at_utc, last_observed_at_utc,
              final_five_hour_percent,
              seven_day_pct_at_block_start, seven_day_pct_at_block_end,
              crossed_seven_day_reset,
              total_input_tokens, total_output_tokens,
              total_cache_create_tokens, total_cache_read_tokens,
              total_cost_usd, is_closed, journal_id,
              created_at_utc, last_updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (
                1777125600,
                "2026-04-22T19:00:00+00:00",
                _FROZEN_START,
                _FROZEN_START,
                "2026-04-22T18:55:00+00:00",
                40.0, 20.0, 25.0,
                _FROZEN_TOKENS["total_input_tokens"],
                _FROZEN_TOKENS["total_output_tokens"],
                _FROZEN_TOKENS["total_cache_create_tokens"],
                _FROZEN_TOKENS["total_cache_read_tokens"],
                _FROZEN_COST,
                journal_id,
                _FROZEN_START, _FROZEN_START,
            ),
        )
        block_id = conn.execute(
            "SELECT id FROM five_hour_blocks WHERE five_hour_window_key = ?",
            (1777125600,),
        ).fetchone()["id"]
        conn.executemany(
            """
            INSERT INTO five_hour_block_models (
              block_id, five_hour_window_key, model,
              input_tokens, output_tokens, cache_create_tokens,
              cache_read_tokens, cost_usd, entry_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(block_id, 1777125600) + tuple(child) for child in children],
        )
        conn.commit()
    finally:
        conn.close()


def _append_a_later_cache_entry(ns):
    """The cache moves on after the close: a newly ingested in-window row."""
    cache = ns["open_cache_db"]()
    try:
        cache.execute(
            """INSERT INTO session_entries
            (source_path, line_offset, timestamp_utc, model,
             input_tokens, output_tokens, cache_create_tokens,
             cache_read_tokens)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            ("/late.jsonl", 0, "2026-04-22T17:30:00+00:00",
             "claude-opus-4-5-20251101", 9999, 9999, 9999, 9999),
        )
        cache.commit()
    finally:
        cache.close()


def test_api_block_reads_retained_facts_for_a_journal_stamped_closed_block(
    tmp_path, monkeypatch,
):
    """A closed block with a journal id is frozen. Its detail must come from
    the retained parent and child facts, not from newer cache contents."""
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        _freeze_block_facts(ns)
        _append_a_later_cache_entry(ns)
        encoded = urllib.parse.quote(_FROZEN_START, safe="")
        c = HTTPConnection("127.0.0.1", srv.server_address[1],
                           timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", f"/api/block/{encoded}")
        r = c.getresponse()
        assert r.status == 200, r.status
        body = json.loads(r.read())
    finally:
        stop(srv, srv._test_thread)

    assert body["facts_source"] == "retained", body.get("facts_source")
    assert abs(body["cost_usd"] - _FROZEN_COST) < 1e-9, body["cost_usd"]
    assert body["input_tokens"] == _FROZEN_TOKENS["total_input_tokens"]
    assert body["output_tokens"] == _FROZEN_TOKENS["total_output_tokens"]
    assert body["cache_creation_tokens"] == (
        _FROZEN_TOKENS["total_cache_create_tokens"])
    assert body["cache_read_tokens"] == (
        _FROZEN_TOKENS["total_cache_read_tokens"])
    assert body["total_tokens"] == sum(_FROZEN_TOKENS.values())
    assert body["entries_count"] == 6, body["entries_count"]
    names = sorted(m["model"] for m in body["models"])
    assert names == ["claude-opus-4-5-20251101", "claude-sonnet-4-6-20251015"]
    assert abs(sum(m["cost_usd"] for m in body["models"])
               - _FROZEN_COST) < 1e-9


def test_api_block_still_computes_an_unstamped_block(tmp_path, monkeypatch):
    """Only a journal-stamped CLOSED block is frozen. Without the stamp the
    route keeps recomputing, which is what an open block needs."""
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        _freeze_block_facts(ns, journal_id=None)
        encoded = urllib.parse.quote(_FROZEN_START, safe="")
        c = HTTPConnection("127.0.0.1", srv.server_address[1],
                           timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", f"/api/block/{encoded}")
        r = c.getresponse()
        assert r.status == 200, r.status
        body = json.loads(r.read())
    finally:
        stop(srv, srv._test_thread)

    assert body["facts_source"] == "computed", body.get("facts_source")
    assert body["entries_count"] == 5
    assert abs(body["samples"][-1]["cum"] - body["cost_usd"]) < 1e-9


# ---- #769 S2 review P1-1: inconsistent retained facts must not 500 ----
#
# `five_hour_blocks` and `five_hour_block_models` are two tables read at
# request time with no transaction that makes them agree. A live read
# route must not raise on stored data that disagrees with itself: it
# withholds the retained facts and computes instead, which is the same
# resolution `367761bf4` applied when this defect class first reached the
# client as an HTTP 500.


def test_api_block_computes_when_the_retained_children_disagree_with_parent(
    tmp_path, monkeypatch,
):
    """Children summing to less than the retained parent cost is a
    disagreement between two tables, not a reason to fail the request."""
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        # 3.0 + 0.5 == 3.5, against a retained parent cost of 4.5.
        _freeze_block_facts(ns, children=(
            ("claude-opus-4-5-20251101", 500, 150, 2400, 13000, 3.0, 4),
            ("claude-sonnet-4-6-20251015", 200, 60, 1000, 5000, 0.5, 2),
        ))
        encoded = urllib.parse.quote(_FROZEN_START, safe="")
        c = HTTPConnection("127.0.0.1", srv.server_address[1],
                           timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", f"/api/block/{encoded}")
        r = c.getresponse()
        status = r.status
        payload = r.read()
    finally:
        stop(srv, srv._test_thread)

    assert status == 200, (status, payload[:400])
    body = json.loads(payload)
    assert body["facts_source"] == "computed", body.get("facts_source")
    assert abs(body["samples"][-1]["cum"] - body["cost_usd"]) < 1e-9


def test_api_block_computes_when_a_frozen_parent_has_no_children(
    tmp_path, monkeypatch,
):
    """A frozen parent with no child rows would otherwise serve
    `entries_count: 0` beside a nonzero `cost_usd` — a partial record."""
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        _freeze_block_facts(ns, children=())
        encoded = urllib.parse.quote(_FROZEN_START, safe="")
        c = HTTPConnection("127.0.0.1", srv.server_address[1],
                           timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", f"/api/block/{encoded}")
        r = c.getresponse()
        status = r.status
        payload = r.read()
    finally:
        stop(srv, srv._test_thread)

    assert status == 200, (status, payload[:400])
    body = json.loads(payload)
    assert body["facts_source"] == "computed", body.get("facts_source")
    assert body["entries_count"] == 5, body["entries_count"]


# ---- #769 S2 review P2-2: the panel and the modal answer from one body
# ---- of evidence for a journal-stamped closed block.


def test_blocks_panel_serves_a_frozen_block_the_facts_the_modal_serves(
    tmp_path, monkeypatch,
):
    """Clicking a Blocks row must not change the number. `/api/block`
    reads a journal-stamped closed block's retained facts; the panel row
    behind it recomputed from cache contents that have moved on since the
    close, so the two disagreed on exactly that population."""
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        _freeze_block_facts(ns)
        _append_a_later_cache_entry(ns)
        encoded = urllib.parse.quote(_FROZEN_START, safe="")
        c = HTTPConnection("127.0.0.1", srv.server_address[1],
                           timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", f"/api/block/{encoded}")
        r = c.getresponse()
        assert r.status == 200, r.status
        body = json.loads(r.read())
        conn = ns["open_db"]()
        try:
            view = ns["_dashboard_build_blocks_view"](
                conn,
                dt.datetime(2026, 4, 22, 20, 0, tzinfo=dt.timezone.utc),
                week_start_at=dt.datetime(2026, 4, 20, tzinfo=dt.timezone.utc),
                week_end_at=dt.datetime(2026, 4, 27, tzinfo=dt.timezone.utc),
                skip_sync=True,
            )
        finally:
            conn.close()
        # #1153: the row's issued key, minted by the production envelope ->
        # source-bundle path, serves the same retained facts through the
        # qualified Claude block detail.
        snap = ns["_empty_dashboard_snapshot"]()
        snap.blocks_panel = list(view.rows)
        snap.generated_at = dt.datetime(2026, 4, 22, 20, 0, tzinfo=dt.timezone.utc)
        claude_data = sys.modules["_cctally_tui"]._tui_project_claude_source_data(
            ns["snapshot_to_envelope"](snap, now_utc=snap.generated_at),
        )
        issued = next(
            r for r in claude_data["quota"]["blocks"]
            if r["start_at"] == _FROZEN_START
        )
        snap.source_bundle = SimpleNamespace(sources={
            "claude": SimpleNamespace(availability="ok", data=claude_data),
        })
        ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](snap)
        c = HTTPConnection("127.0.0.1", srv.server_address[1],
                           timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", "/api/source/claude/block/"
                  + urllib.parse.quote(issued["key"], safe=""))
        r = c.getresponse()
        assert r.status == 200, r.status
        qualified = json.loads(r.read())["data"]
    finally:
        stop(srv, srv._test_thread)

    assert qualified["detail_kind"] == "claude_block"
    assert qualified["facts_source"] == "retained"
    assert abs(qualified["cost_usd"] - _FROZEN_COST) < 1e-9, qualified["cost_usd"]
    assert qualified["entries_count"] == 6, qualified["entries_count"]
    assert qualified["total_tokens"] == sum(_FROZEN_TOKENS.values())
    assert sorted(m["model"] for m in qualified["models"]) == sorted(
        m["model"] for m in body["models"]
    )
    assert body["facts_source"] == "retained", body.get("facts_source")
    row = next(r for r in view.rows if r.start_at == _FROZEN_START)
    assert abs(row.cost_usd - _FROZEN_COST) < 1e-9, row.cost_usd
    assert row.facts_source == "retained"
    assert abs(row.cost_usd - body["cost_usd"]) < 1e-9
    assert sorted(m["model"] for m in row.models) == sorted(
        m["model"] for m in body["models"]
    )
    for panel_model, modal_model in zip(
        sorted(row.models, key=lambda m: m["model"]),
        sorted(body["models"], key=lambda m: m["model"]),
    ):
        assert abs(panel_model["cost_usd"] - modal_model["cost_usd"]) < 1e-9
    # The footer total the React panel reconciles against follows the rows.
    assert abs(view.total_cost_usd - _FROZEN_COST) < 1e-9, view.total_cost_usd


# ---- #876: what a retained block's cost covers ----


@pytest.mark.parametrize("provenance,basis", [
    (None, "lastObservation"),
    ('{"version": 1, "costBasis": "windowEnd"}', "windowEnd"),
    ('{"costBasis": "later"}', None)])
def test_876_detail_and_panel_say_what_a_retained_cost_covers(
    tmp_path, monkeypatch, provenance, basis,
):
    """Detects a retained cost shown without its cutoff, or a computed one
    shown with one: the detail and the panel row carry the basis and the last
    reading of the retained block only, and the source-qualified detail
    passes them on."""
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        encoded = urllib.parse.quote(_FROZEN_START, safe="")
        computed = json.loads(
            _raw_get(srv.server_address[1], f"/api/block/{encoded}")
            .partition(b"\r\n\r\n")[2])
        assert computed["facts_source"] == "computed", "non-vacuity"
        assert (computed["cost_basis"], computed["last_observed_at"]) == (
            None, None)
        _freeze_block_facts(ns)
        conn = ns["open_db"]()
        try:
            conn.execute("UPDATE five_hour_blocks "
                         "SET pricing_provenance_json = ?", (provenance,))
            conn.commit()
            view = ns["_dashboard_build_blocks_view"](
                conn,
                dt.datetime(2026, 4, 22, 20, 0, tzinfo=dt.timezone.utc),
                week_start_at=dt.datetime(2026, 4, 20, tzinfo=dt.timezone.utc),
                week_end_at=dt.datetime(2026, 4, 27, tzinfo=dt.timezone.utc),
                skip_sync=True,
            )
        finally:
            conn.close()
        body = json.loads(
            _raw_get(srv.server_address[1], f"/api/block/{encoded}")
            .partition(b"\r\n\r\n")[2])
    finally:
        stop(srv, srv._test_thread)
    snap = ns["_empty_dashboard_snapshot"]()
    snap.blocks_panel = list(view.rows)
    rows = ns["snapshot_to_envelope"](
        snap, now_utc=snap.generated_at)["blocks"]["rows"]
    [row] = [r for r in rows if r["start_at"] == _FROZEN_START]
    # The source-qualified detail passes on only the fields it lists.
    qualified = ns["_cctally_dashboard"]._source_safe_claude_block_detail(
        body, key="block")
    for surface in (body, row, qualified):
        assert surface["facts_source"] == "retained"
        assert (surface["cost_basis"], surface["last_observed_at"]) == (
            basis, "2026-04-22T18:55:00+00:00")


def _second_account_block(ns, *, projects=()):
    """A pending block of another account on the frozen block's interval."""
    conn = ns["open_db"]()
    try:
        columns = [row[1] for row in conn.execute(
            "PRAGMA table_info(five_hour_blocks)") if row[1] != "id"]
        changed = {"account_key": "'other'", "is_closed": "0",
                   "journal_id": "NULL", "total_cost_usd": "9.0"}
        conn.execute(
            f"INSERT INTO five_hour_blocks ({', '.join(columns)}) SELECT "
            + ", ".join(changed.get(name, name) for name in columns)
            + " FROM five_hour_blocks")
        for account, project, cost in projects:
            conn.execute(
                "INSERT INTO five_hour_block_projects (block_id, "
                "five_hour_window_key, project_path, cost_usd, entry_count) "
                "SELECT id, five_hour_window_key, ?, ?, 1 "
                "FROM five_hour_blocks WHERE account_key = ?",
                (project, cost, account))
        conn.commit()
    finally:
        conn.close()


def test_876_a_pending_block_beside_a_closed_one_makes_the_interval_ambiguous(
    tmp_path, monkeypatch,
):
    """Detects one account's closed block served as the interval's whole cost
    while another account's block of the same interval is still pending."""
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        _freeze_block_facts(ns)
        _second_account_block(ns)
        encoded = urllib.parse.quote(_FROZEN_START, safe="")
        body = json.loads(
            _raw_get(srv.server_address[1], f"/api/block/{encoded}")
            .partition(b"\r\n\r\n")[2])
    finally:
        stop(srv, srv._test_thread)
    assert body["facts_source"] == "computed"
    assert body["cost_usd"] != _FROZEN_COST


def test_876_the_blocks_share_never_adds_two_accounts_stored_projects(
    tmp_path, monkeypatch,
):
    """Detects a shared project breakdown that sums the stored rows of two
    accounts' blocks on one interval, of which one is still provisional,
    under a total that is computed: such an interval is attributed by
    ownership, and an interval with one block keeps its stored rows."""
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        _freeze_block_facts(ns)
        conn = ns["open_db"]()
        account = conn.execute(
            "SELECT account_key FROM five_hour_blocks").fetchone()[0]
        conn.execute(
            "INSERT INTO five_hour_block_projects (block_id, "
            "five_hour_window_key, project_path, cost_usd, entry_count) "
            "SELECT id, five_hour_window_key, '/stored', 4.5, 1 "
            "FROM five_hour_blocks")
        conn.commit()
        conn.close()
        recent = [{"start_at": _FROZEN_START, "cost_usd": 1.0}]
        assert ns["_share_per_block_per_project"](recent) == {
            _FROZEN_START: {"/stored": 4.5}}
        _second_account_block(ns, projects=[("other", "/stored-other", 9.0)])
        assert account != "other"
        owned = ns["_share_per_block_per_project"](recent)[_FROZEN_START]
    finally:
        stop(srv, srv._test_thread)
    assert owned and not {"/stored", "/stored-other"} & set(owned), owned


@pytest.mark.parametrize("state", [
    "complete", "cutoff", "pending", "replaced", "current"])
def test_876_the_dashboard_blocks_share_notes_a_partial_cost(
    tmp_path, monkeypatch, state,
):
    """Detects a shared blocks artifact whose costs stop at a last reading, or
    are not final yet, without saying so, in every template: also those of an
    open block whose window a new one replaced before its reset, and not those
    of the current block."""
    from test_five_hour_blocks_json import make_current
    ns = load_script()
    if state in ("replaced", "current"):
        monkeypatch.setenv("CCTALLY_AS_OF", "2026-04-22T18:30:00Z")
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        _freeze_block_facts(ns)
        conn = ns["open_db"]()
        if state in ("pending", "replaced", "current"):
            reset = "2026-04-22T19:00:00+00:00"
            conn.execute(
                "UPDATE five_hour_blocks SET is_closed = 0, "
                "five_hour_window_key = ?", (ns["_canonical_5h_window_key"](
                    int(dt.datetime.fromisoformat(reset).timestamp())),))
            conn.commit()
            make_current(
                ns, reset if state == "current" else
                "2026-04-22T23:10:00+00:00", "2026-04-22T18:20:00Z")
        elif state == "complete":
            conn.execute(
                "UPDATE five_hour_blocks SET pricing_provenance_json = ?",
                ('{"version": 1, "costBasis": "windowEnd"}',))
        conn.commit()
        view = ns["_dashboard_build_blocks_view"](
            conn, dt.datetime(2026, 4, 22, 20, 0, tzinfo=dt.timezone.utc),
            week_start_at=dt.datetime(2026, 4, 20, tzinfo=dt.timezone.utc),
            week_end_at=dt.datetime(2026, 4, 27, tzinfo=dt.timezone.utc),
            skip_sync=True)
        conn.close()
        snap = ns["_empty_dashboard_snapshot"]()
        snap.blocks_panel = list(view.rows)
        data = ns["_build_blocks_share_panel_data"]({}, snap)
    finally:
        stop(srv, srv._test_thread)
    import _lib_share_templates as templates
    for template in templates.SHARE_TEMPLATES:
        if template.panel != "blocks":
            continue
        notes = template.builder(panel_data=data, options={}).notes
        assert len(notes) == (state not in ("complete", "current")), (
            template.id, notes)
        text = " ".join(notes)
        assert ("only up to the last usage reading" in text) is (
            state == "cutoff")
        assert ("not settled yet" in text) is (
            state in ("pending", "replaced"))


# ── #787 / #861 I3b: block detail is a query read with no sync (AD10) ───────

import fcntl



@pytest.mark.parametrize("state", ["retained", "maintenance", "live_repair",
                                   "absent"])
def test_block_detail_states(tmp_path, monkeypatch, state):
    """Detects a block-detail click that ingests on the request thread (it
    synced before #787, holding the cache writer behind a click), that 404s
    during a cache rebuild instead of falling back to the direct JSONL parse,
    or that recreates a missing store from a request thread.

    ``retained``: a sync-mode dashboard whose JSONL grew (a replaced file)
    serves the retained rows and runs no ingest. ``maintenance``: contention
    uses the direct-JSONL fallback. ``live_repair`` (R32-1): a live owner's
    cache.db repair marker is maintenance too, as `main`'s owner open
    reported it, so the click reads the transcripts instead of a 503. ``absent``: a not-ready store answers the
    degraded 503, the owner is told and resolves it, and the route serves."""
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    core = ns["_cctally_core"]
    cache_module = ns["_cctally_cache"]
    dash = sys.modules["_cctally_dashboard"]
    handler = ns["DashboardHTTPHandler"]
    monkeypatch.setattr(handler, "no_sync", False, raising=False)
    synced, fallback, notified, events = [], [], [], []
    for name in ("sync_cache", "sync_codex_cache"):
        monkeypatch.setattr(cache_module, name,
                            lambda *a, _n=name, **k: synced.append(_n))
    block_start = dt.datetime(2026, 4, 22, 14, 0, tzinfo=dt.timezone.utc)

    def direct(range_start, range_end, *, project=None):
        fallback.append((range_start, range_end))
        return [_make_entry(ns, ts=block_start + dt.timedelta(minutes=m),
                            model="claude-opus-4-5-20251101")
                for m in (5, 20)]

    monkeypatch.setattr(cache_module, "_collect_entries_direct", direct)
    monkeypatch.setattr(core, "CAPABILITY_OBSERVERS", [events.append])
    unregister = core.register_owner_attention(
        lambda store, r: notified.append((store, r.reason)))
    held = None
    if state == "retained":
        grown = pathlib.Path(core.CLAUDE_PROJECTS_DIR) / "p" / "grown.jsonl"
        grown.parent.mkdir(parents=True, exist_ok=True)
        grown.write_text('{"type":"assistant"}\n')
    elif state == "maintenance":
        held = open(core.CACHE_LOCK_MAINTENANCE_PATH, "a")
        fcntl.flock(held, fcntl.LOCK_EX)
    elif state == "live_repair":
        db = sys.modules["_cctally_db"]
        cache_path = pathlib.Path(core.CACHE_DB_PATH)
        claim, why = db._claim_repair_marker(cache_path)
        assert claim is not None, why
        held = ("marker", cache_path, claim)
    else:
        for suffix in ("", "-wal", "-shm"):
            pathlib.Path(f"{core.CACHE_DB_PATH}{suffix}").unlink(
                missing_ok=True)
    encoded = urllib.parse.quote("2026-04-22T14:00:00+00:00", safe="")
    port = srv.server_address[1]

    def get():
        c = HTTPConnection("127.0.0.1", port,
                           timeout=PRESENCE_BACKSTOP_SECONDS)
        try:
            c.request("GET", f"/api/block/{encoded}")
            r = c.getresponse()
            return r.status, json.loads(r.read() or b"null"), r.getheaders()
        finally:
            c.close()

    try:
        status, body, headers = get()
        if state == "absent":
            assert not pathlib.Path(core.CACHE_DB_PATH).exists(), (
                "a request thread recreated the cache store")
            dash._reset_schema_wake_state()
            unregister_owner = core.register_owner_attention(
                dash._dashboard_owner_attention)
            monkeypatch.setattr(core, "_OWNER_ATTENTION_COALESCE_S", 0.0)
            try:
                # Re-report the route's notification (the recorder heard the
                # first) so the dashboard owner hears it.
                core.notify_owner("cache", core.Readiness(
                    "cache", False, "absent", frozenset()))
                dash._join_schema_wake_thread()
            finally:
                unregister_owner()
            retry_status, retry_body, _h = get()
    finally:
        unregister()
        if isinstance(held, tuple):
            sys.modules["_cctally_db"]._release_repair_marker(*held[1:])
        elif held is not None:
            fcntl.flock(held, fcntl.LOCK_UN)
            held.close()
        stop(srv, srv._test_thread)

    assert synced == [], synced
    request_events = [e for e in events if e.authority == "query"]
    assert all(e.permitted for e in request_events), [
        (e.entry, e.capability) for e in request_events if not e.permitted]
    if state == "retained":
        assert status == 200, body
        assert body["entries_count"] == 5, body
        assert fallback == []
    elif state in ("maintenance", "live_repair"):
        assert status == 200, body
        assert body["entries_count"] == 2, body
        assert len(fallback) == 1, fallback
    else:
        assert status == 503, body
        assert body == {"error": "block detail unavailable"}, body
        assert dict(headers).get("Retry-After") == "1", headers
        assert ("cache", "absent") in notified, notified
        assert pathlib.Path(core.CACHE_DB_PATH).exists(), (
            "the owner did not resolve the absent store")
        assert retry_status != 503, retry_body


def _reaped_pid() -> int:
    """A PID that names no process: a child that has exited and been reaped."""
    import subprocess
    child = subprocess.Popen(["true"])
    child.wait()
    return child.pid


@pytest.mark.parametrize("state", ["recovery_pending", "corrupt"])
def test_session_detail_answers_unavailability_like_block_detail(
        tmp_path, monkeypatch, state):
    """#787 / #861 spec 5.11 ("detail routes never turn unavailability into
    not found"), Task C acceptance P3: under a pending cache recovery the session
    modal's route answered a generic 500 ("session detail failed") while the
    block route answered its typed 503. Detects a session route that reports
    a store the owner is resolving as a server fault (or as not found),
    instead of the retryable 503 with ``Retry-After`` the block route sends;
    a refusal for corruption keeps today's 500."""
    ns = load_script()
    srv = _start_dashboard_server(ns, tmp_path, monkeypatch)
    core = ns["_cctally_core"]
    db = sys.modules["_cctally_db"]
    cache_path = pathlib.Path(core.CACHE_DB_PATH)
    claim = None
    if state == "recovery_pending":
        # A dead owner's marker (R32-1): the owner recovers it; a live
        # owner's is maintenance instead.
        claim = db._repair_marker_path(cache_path)
        claim.write_text(json.dumps({
            "version": db._REPAIR_OWNER_VERSION, "pid": _reaped_pid(),
            "process_start": "proc:1", "claim_id": "test-dead"}))
    else:
        def corrupt(*_a, **_k):
            raise core.StoreUnavailable("file is not a database",
                                        store="cache", reason="corrupt")

        # The handler resolves the builder through the cctally module.
        monkeypatch.setattr(sys.modules["cctally"],
                            "_tui_build_session_detail", corrupt)
    port = srv.server_address[1]
    try:
        c = HTTPConnection("127.0.0.1", port,
                           timeout=PRESENCE_BACKSTOP_SECONDS)
        try:
            c.request("GET", "/api/session/some-session")
            r = c.getresponse()
            status, raw, headers = r.status, r.read(), dict(r.getheaders())
        finally:
            c.close()
    finally:
        if claim is not None:
            claim.unlink(missing_ok=True)
        stop(srv, srv._test_thread)
    if state == "recovery_pending":
        assert status == 503, (status, raw)
        assert json.loads(raw) == {"error": "session detail unavailable"}
        assert headers.get("Retry-After") == "1", headers
    else:
        assert status == 500, (status, raw)
