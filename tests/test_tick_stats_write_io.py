"""#901 §5.5: process-write fields on every always-on record, and the
73,728-byte state budget with the write state included."""
import dataclasses
import pathlib
import sys

import pytest

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

import _lib_tick_stats as ts  # noqa: E402
import _lib_write_io as wio  # noqa: E402

S = 1_000_000_000


class _Counter:
    """Darwin-shaped counter: each read returns the next queued value."""

    def __init__(self, *values):
        self.values = list(values)
        self.last = 0

    def __call__(self, _pid=None):
        if self.values:
            self.last = self.values.pop(0)
        return self.last


@pytest.fixture(autouse=True)
def _reset():
    ts.reset_for_tests()
    wio.reset_for_tests()
    yield
    ts.reset_for_tests()
    wio.reset_for_tests()


def _counter(*values, platform="darwin"):
    wio.reset_for_tests(counter=wio.ProcessWriteCounter(
        platform=platform, darwin_reader=_Counter(*values)))


def test_a_tick_record_carries_its_interval_write_delta():
    _counter(1000, 5000, 5000)
    tick = ts.begin_tick()
    tick.set_dispatch("full")
    tick.finish(published_ns=1, published_at="2026-10-03T00:00:00Z")
    record = ts.snapshot().records[-1]
    assert record.process_write_bytes == 4000
    assert record.write_status == "ok"
    assert record.write_overlap is False
    assert set(record.as_wire()) >= {
        "process_write_bytes", "write_status", "write_overlap"}


def test_an_unsupported_platform_records_null_never_zero():
    wio.reset_for_tests(counter=wio.ProcessWriteCounter(platform="win32"))
    tick = ts.begin_tick()
    tick.finish(published_ns=1, published_at="2026-10-03T00:00:00Z")
    record = ts.snapshot().records[-1]
    assert record.process_write_bytes is None
    assert record.write_status == "unsupported_platform"


def test_a_refresh_tick_counts_a_publication_and_a_standalone_does_not():
    _counter(*range(0, 10_000, 10))
    standalone = ts.begin_tick(standalone=True)
    standalone.finish(published_ns=1, published_at="2026-10-03T00:00:00Z")
    assert wio.state_for_budget()[2][-1] == 0
    tick = ts.begin_tick()
    tick.finish(published_ns=2, published_at="2026-10-03T00:00:01Z")
    assert wio.state_for_budget()[2][-1] == 1


def test_the_conversation_record_validates_its_write_fields():
    ts.record_conversation_pass(
        seq=1, started_ns=0, ended_ns=1, duration_ns=1, cpu_ns=1,
        status="ok", process_write_bytes=8192, write_status="ok",
        write_overlap=True)
    ts.record_conversation_pass(
        seq=2, started_ns=2, ended_ns=3, duration_ns=1, cpu_ns=1,
        status="ok", process_write_bytes=8192, write_status="counter_error")
    ts.record_conversation_pass(
        seq=3, started_ns=4, ended_ns=5, duration_ns=1, cpu_ns=1,
        status="ok", process_write_bytes=-5, write_status="ok")
    ts.record_conversation_pass(
        seq=4, started_ns=6, ended_ns=7, duration_ns=1, cpu_ns=1,
        status="ok", write_status="/private/leak")
    rows = ts.snapshot().conversation_records
    assert (rows[0].process_write_bytes, rows[0].write_status,
            rows[0].write_overlap) == (8192, "ok", True)
    assert (rows[1].process_write_bytes, rows[1].write_status) == (
        None, "counter_error")
    assert (rows[2].process_write_bytes, rows[2].write_status) == (
        None, "not_sampled")
    assert rows[3].write_status == "not_sampled"
    assert rows[0].write_status in ts.WRITE_STATUSES


def test_an_operation_record_keeps_its_charge_and_a_negative_balance():
    ts.record_maintenance_phase("delete", {
        "op_id": 7, "started_at": "2026-10-03T03:12:00Z", "duration_s": 1.5,
        "rows": 27_395, "pages_reclaimed": 0, "charged_bytes": 336_773_120,
        "process_write_bytes": None, "write_status": "unsupported_platform",
        "write_overlap": True, "balance_before_bytes": 4_194_304,
        "balance_after_bytes": -332_578_816, "outcome": "ok",
        "mode": "spill_free", "page_count": 4_532_015, "usable_size": 4096,
        "page_size": 4096, "pointer_map_cap": 5_529,
        "reservation_version": 2})
    record = ts.snapshot().maintenance_records[-1]
    assert (record.page_count, record.usable_size, record.page_size,
            record.pointer_map_cap, record.reservation_version) == (
        4_532_015, 4096, 4096, 5_529, 2), "Q8: the reservation inputs"
    assert record.phase == "delete"
    assert record.op_id == 7
    assert record.started_at == "2026-10-03T03:12:00Z"
    assert record.duration_ns == 1_500_000_000
    assert record.rows == 27_395
    assert record.charged_bytes == 336_773_120
    assert record.process_write_bytes is None
    assert record.write_status == "unsupported_platform"
    assert record.write_overlap is True
    assert record.balance_before_bytes == 4_194_304
    assert record.balance_after_bytes == -332_578_816
    assert (record.outcome, record.mode, record.pending) == (
        "ok", "spill_free", False)


def test_an_operation_record_coerces_unknown_enums():
    ts.record_maintenance_phase("reclaim", {
        "op_id": 1, "outcome": "exploded", "mode": "/tmp/x",
        "write_status": "weird", "process_write_bytes": 10})
    record = ts.snapshot().maintenance_records[-1]
    assert record.outcome == "ok"
    assert record.mode == ""
    assert (record.write_status, record.process_write_bytes) == (
        "not_sampled", None)
    assert record.pending is True, "a reclaim chunk leaves its episode open"


def test_a_traced_phase_records_its_write_bytes():
    import _lib_perf as perf

    _counter(100, 900)
    previous = perf.enabled()
    perf.set_enabled(True)
    perf.reset_thread()
    try:
        with perf.phase("root"):
            pass
        tree = perf.current_root().to_dict()
    finally:
        perf.set_enabled(previous)
        perf.reset_thread()
    assert tree["write_bytes"] == 800


def test_ring_carries_settlement_fields_within_budget():
    """Non-vacuity: every ring FULL with distinct worst-case values, a full
    timeline, a full exclusion ring, a 25-bucket ledger and a local
    instance. #1136: each maintenance record carries a version-3 receipt's
    settlement fields at their widest (seven int64 byte fields beyond any
    C int, f, T1's duration and the three closed sets). The cap stays frozen
    at 73,728 bytes."""
    _counter(*range(10 ** 9, 10 ** 9 + 4096 * 3000, 4096))
    clock = {"ns": 1000 * S}
    wio.reset_for_tests(
        counter=wio.ProcessWriteCounter(
            platform="darwin",
            darwin_reader=_Counter(*range(10 ** 9, 10 ** 9 + 4096 * 3000, 4096))),
        clock_ns=lambda: clock["ns"])
    longest = "z" * ts.PUBLISHED_AT_MAX_CHARS
    for i in range(ts.RING_CAPACITY * 2):
        tick = ts.begin_tick()
        tick.set_dispatch("full")
        tick.set_codex_regime("active")
        tick.finish(published_ns=i,
                    published_at=f"{i:04d}{longest}"[:len(longest)])
        ts.record_conversation_pass(
            seq=i, started_ns=i * 10, ended_ns=i * 10 + 5, duration_ns=5,
            cpu_ns=1, status="ok", process_write_bytes=10 ** 9 + i,
            write_status="ok", write_overlap=bool(i % 2))
        ts.record_maintenance_phase("delete", {
            "op_id": 10 ** 6 + i,
            "started_at": f"2026-10-{(i % 28) + 1:02d}T00:00:{i % 60:02d}Z",
            "duration_s": 1.0 + i, "rows": 10 ** 5 + i, "pages_reclaimed": 0,
            "charged_bytes": 10 ** 9 + i, "process_write_bytes": 10 ** 9 + i,
            "write_status": "ok", "write_overlap": True,
            "balance_before_bytes": 4 * 1024 * 1024 + i,
            "balance_after_bytes": -(10 ** 9) - i, "outcome": "ok",
            "mode": "spill_free", "page_count": 10 ** 9 + i,
            "usable_size": 65_536 - i, "page_size": 65_536,
            "pointer_map_cap": 10 ** 6 + i, "reservation_version": 2,
            "skip_reason": "wal_endpoint_mismatch", "planner_version": 1,
            "sqlite_source_id": "2026-07-17 12:00:00 " + "f" * 64 + " x" * 6,
            "freelist_count": 10 ** 9 + i, "steps": 16, "kind_free": 4,
            "kind_overflow": 4, "kind_leaf": 4, "kind_interior": 4,
            "identified_pages": 10 ** 5 + i, "unidentified_pages": 10 ** 5 + i,
            "fixed_bytes": 65_536 + i, "plan_digest": f"{i:016x}",
            "reader_status": "read_budget_exhausted",
            "inspected_bytes": 10 ** 9 + i, "inspection_ms": 10 ** 4 + i,
            "freelist_reduction": 10 ** 4 + i,
            "page_count_reduction": 10 ** 4 + i,
            "reserved_bytes": 2 ** 62 + i,
            "interval_write_bytes": 2 ** 62 + i,
            "excluded_bytes": 2 ** 62 + i,
            "frames_written": 2 ** 31 - 1 - i,
            "charge_basis": "measured", "settlement": "settle_failed",
            "settlement_reason": "temp_not_memory",
            "t1_seconds": 9.999 + i})
        obs = wio.end_interval(wio.begin_interval("maintenance"))
        wio.mark_deletion(obs, rows=10 ** 5 + i)
        clock["ns"] += 5 * S
    wio.set_maintenance_record({"ledger": [
        {"hour": f"2026-10-0{1 + h // 24}T{h % 24:02d}:00:00Z",
         "charged": 10 ** 9 + h, "largest": 10 ** 8 + h} for h in range(25)]})
    wio.register_local_instance(instance_id="abcdefabcdefabcd",
                                host="127.0.0.1", port=8789)
    # #939 D5: the hold's fixed published state at its largest (the
    # evaluator itself is dropped at release and is not fixed-size state).
    wio.hold_admission()
    wio.observe_accounting_tick(ended_ns=1, census_complete=True,
                                residuals={"claude": (), "codex": ()})
    wio.observe_conversation_pass({
        "census_complete": True, "certifiable": False,
        "providers": {"claude": {"mode": "full", "residual": (
            ("failed_paths", tuple(f"/p/{i}" for i in range(10 ** 3))),)},
                      "codex": {"mode": "full", "residual": (
                          ("container_pending", 10 ** 9 + 1),
                          ("barrier_keys_deferred", 10 ** 9 + 2))}},
        "deferrals": {f"/d/{i}": (f"id-{i}", True, frozenset({f"k{i}"}))
                      for i in range(10 ** 3)},
        "facts": {}}, started_ns=2, seq=10 ** 9 + 3)
    wio.release_admission("settled")
    assert wio.write_io_payload()["coldStartup"]["residual"]["failed"] == 10 ** 3
    snap = ts.snapshot()
    assert len(snap.records) == ts.RING_CAPACITY
    assert len(snap.conversation_records) == ts.RING_CAPACITY
    assert len(snap.maintenance_records) == ts.MAINTENANCE_RING_CAPACITY
    write_state = wio.state_for_budget()
    assert len(write_state[0]) == wio.TIMELINE_CAPACITY
    assert len(write_state[4]) == wio.EXCLUSION_CAPACITY
    assert len(write_state[3]) == 3 * 25
    assert ts.MEMORY_BUDGET_BYTES == 73728, (
        "the budget is frozen; raising it is a separate reviewed decision")
    newest = snap.maintenance_records[-1]
    assert (newest.reserved_bytes, newest.frames_written, newest.settlement,
            newest.settlement_reason) == (
        2 ** 62 + ts.RING_CAPACITY * 2 - 1, 2 ** 31 - ts.RING_CAPACITY * 2,
        "settle_failed", "temp_not_memory")
    total = ts._deep_size(snap) + ts._deep_size(write_state)
    assert total <= ts.MEMORY_BUDGET_BYTES, total


def test_a_reclaim_record_carries_its_plan_and_coerces_free_text():
    """Q9 (§5.5): a chunk's plan fields ride the record; a skip reason or
    reader status outside the closed set, or a digest that is not hex,
    never reaches the published state."""
    ts.record_maintenance_phase("reclaim", {
        "op_id": 3, "outcome": "ok", "mode": "reclaim", "steps": 16,
        "kind_free": 9, "kind_overflow": 2, "kind_leaf": 4, "kind_interior": 1,
        "identified_pages": 40, "unidentified_pages": 70, "fixed_bytes": 65536,
        "plan_digest": "0123456789abcdef", "reader_status": "ok",
        "inspected_bytes": 9_000_000, "inspection_ms": 41,
        "freelist_reduction": 16, "page_count_reduction": 17,
        "sqlite_source_id": "2026-07-01 abc", "planner_version": 1})
    record = ts.snapshot().maintenance_records[-1]
    assert (record.steps, record.identified_pages, record.unidentified_pages,
            record.freelist_reduction, record.page_count_reduction,
            record.reader_status, record.plan_digest) == (
        16, 40, 70, 16, 17, "ok", "0123456789abcdef")
    ts.record_maintenance_phase("reclaim", {
        "op_id": 4, "outcome": "skipped", "skip_reason": "/etc/passwd",
        "reader_status": "it broke", "plan_digest": "../../x"})
    record = ts.snapshot().maintenance_records[-1]
    assert (record.skip_reason, record.reader_status, record.plan_digest) == (
        "unknown", "unknown", None)


def test_the_skip_reasons_mirror_the_retention_module():
    import _lib_conversation_retention as retention
    assert set(ts.MAINTENANCE_SKIP_REASONS) == set(
        retention.RECLAIM_SKIP_REASONS)


# ── #1136 settlement fields (spec §7.3, §13.7, §14.5) ────────────────────

#: A version-3 receipt as `OperationResult.as_phase_payload` emits it.
_V3 = {
    "op_id": 9, "started_at": "2026-12-08T10:00:00Z", "duration_s": 0.25,
    "rows": 216, "outcome": "ok", "mode": "spill_free",
    "reservation_version": 3, "page_size": 4096, "page_count": 8_016_396,
    "usable_size": 4096, "pointer_map_cap": 9_779,
    "write_status": "ok", "process_write_bytes": 1_486_848,
    "charged_bytes": 1_486_848, "reserved_bytes": 1_234_567_890,
    "interval_write_bytes": 1_486_848, "excluded_bytes": 1_486_848,
    "frames_written": 179, "charge_basis": "measured",
    "settlement": "settled", "settlement_reason": None, "t1_seconds": 0.125,
    "balance_before_bytes": 4_194_304, "balance_after_bytes": 2_707_456,
}
_BYTE_FIELDS = ("charged_bytes", "reserved_bytes", "interval_write_bytes",
                "process_write_bytes", "balance_before_bytes",
                "balance_after_bytes", "excluded_bytes")


def test_three_gigabyte_reservation_round_trips():
    """§13.7: the byte fields are lossless signed 64-bit: a fallback
    reservation above 3 GB (beyond the C-int packing of the other operation
    fields), a balance below -3 GB and an unknown charge (None) all reach
    the record exactly. Detects a byte field clamped at 2**31 - 1, which
    would understate a fallback charge on the wire by a factor of two."""
    big = 3 * 10 ** 9 + 7
    ts.record_maintenance_phase("delete", {
        **_V3, "charged_bytes": big, "reserved_bytes": big,
        "interval_write_bytes": 2 ** 40, "process_write_bytes": 2 ** 40,
        "excluded_bytes": big, "balance_before_bytes": -(2 ** 33),
        "balance_after_bytes": -big - 2 ** 33,
        "charge_basis": "bounded", "settlement_reason": "fallback"})
    record = ts.snapshot().maintenance_records[-1]
    assert (record.charged_bytes, record.reserved_bytes,
            record.interval_write_bytes, record.process_write_bytes,
            record.excluded_bytes, record.balance_before_bytes,
            record.balance_after_bytes) == (
        big, big, 2 ** 40, 2 ** 40, big, -(2 ** 33), -big - 2 ** 33)
    ts.record_maintenance_phase("delete", {
        **_V3, "charged_bytes": None, "balance_after_bytes": None,
        "excluded_bytes": None, "settlement": "record_changed"})
    record = ts.snapshot().maintenance_records[-1]
    assert (record.charged_bytes, record.balance_after_bytes,
            record.excluded_bytes, record.reserved_bytes) == (
        None, None, None, _V3["reserved_bytes"])
    wire = record.as_wire()
    assert all(name in wire for name in _BYTE_FIELDS)
    assert (wire["charged_bytes"], wire["settlement"]) == (None,
                                                           "record_changed")


def test_unknown_settlement_value_normalizes():
    """§7.3: `charge_basis`, `settlement` and `settlement_reason` are closed
    sets; anything else (free text, a path, a number) publishes as
    "unknown", and None stays None. Detects caller text reaching the debug
    endpoint. The sets mirror the retention module's."""
    import _lib_conversation_retention as retention
    assert ts.MAINTENANCE_CHARGE_BASES == retention.CHARGE_BASES
    assert ts.MAINTENANCE_SETTLEMENTS == retention.SETTLEMENTS
    assert ts.MAINTENANCE_SETTLEMENT_REASONS == retention.SETTLEMENT_REASONS
    ts.record_maintenance_phase("delete", {
        **_V3, "charge_basis": "/etc/passwd", "settlement": "it broke",
        "settlement_reason": 5})
    record = ts.snapshot().maintenance_records[-1]
    assert (record.charge_basis, record.settlement,
            record.settlement_reason) == ("unknown", "unknown", "unknown")
    ts.record_maintenance_phase("delete", {
        **_V3, "charge_basis": None, "settlement": None,
        "settlement_reason": None, "t1_seconds": None,
        "frames_written": None})
    record = ts.snapshot().maintenance_records[-1]
    assert (record.charge_basis, record.settlement, record.settlement_reason,
            record.t1_ns, record.frames_written) == (None,) * 5


def test_wire_mixes_v2_and_v3_receipts(monkeypatch, tmp_path, capsys):
    """§7.3: `/api/debug/backend` and `dashboard-perf --json` serve a
    version-2 receipt (no settlement fields) and a version-3 receipt in one
    ring, on the real wire: the v3 fields exactly, T1's duration in ns like
    `duration_ns`, and None (never 0) where the v2 receipt has no value."""
    import json
    from conftest import load_script
    from tests._support_http import stop
    from tests.test_dashboard_perf_cli import _args, _boot

    ns = load_script()
    ts.reset_for_tests()
    ts.record_maintenance_phase("delete", {
        "op_id": 1, "started_at": "2026-12-01T00:00:00Z", "duration_s": 1.0,
        "rows": 50, "outcome": "ok", "mode": "spill_free",
        "reservation_version": 2, "charged_bytes": 700_000,
        "balance_before_bytes": 4_194_304, "balance_after_bytes": 3_494_304,
        "write_status": "ok", "process_write_bytes": 90_000})
    ts.record_maintenance_phase("delete", _V3)
    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        rc = ns["cmd_dashboard_perf"](_args(port=srv.server_address[1],
                                            json=True))
        assert rc == 0
        rows = json.loads(capsys.readouterr().out)["diagnostic"]["tick"][
            "maintenance"]
    finally:
        ts.reset_for_tests()
        stop(srv, srv._test_thread)
    v2, v3 = rows
    assert set(v2) == set(v3)
    for name in _BYTE_FIELDS + ("frames_written",):
        assert v3[name] == _V3[name], name
    assert (v3["charge_basis"], v3["settlement"], v3["settlement_reason"],
            v3["t1_ns"], v3["reservation_version"]) == (
        "measured", "settled", None, 125_000_000, 3)
    assert (v2["reservation_version"], v2["charged_bytes"],
            v2["process_write_bytes"]) == (2, 700_000, 90_000)
    assert all(v2[name] is None for name in (
        "reserved_bytes", "interval_write_bytes", "excluded_bytes",
        "frames_written", "charge_basis", "settlement", "settlement_reason",
        "t1_ns"))
