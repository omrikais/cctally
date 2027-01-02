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


def test_both_rings_and_the_write_state_stay_within_the_budget():
    """Non-vacuity: both rings FULL with distinct worst-case values, a full
    timeline and a local instance. The cap stays frozen at 73,728 bytes."""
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
        clock["ns"] += 5 * S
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
                          ("files_deferred_torn", 10 ** 9 + 1),)}}},
        started_ns=2, seq=10 ** 9 + 3)
    wio.release_admission("settled")
    assert wio.write_io_payload()["coldStartup"]["residual"]["failed"] == 10 ** 3
    snap = ts.snapshot()
    assert len(snap.records) == ts.RING_CAPACITY
    assert len(snap.conversation_records) == ts.RING_CAPACITY
    write_state = wio.state_for_budget()
    assert len(write_state[0]) == wio.TIMELINE_CAPACITY
    assert ts.MEMORY_BUDGET_BYTES == 73728, (
        "the budget is frozen; raising it is a separate reviewed decision")
    total = ts._deep_size(snap) + ts._deep_size(write_state)
    assert total <= ts.MEMORY_BUDGET_BYTES, total


# ── #1136 settlement fields (spec §7.3, §13.7, §14.5) ────────────────────
