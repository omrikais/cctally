"""#789 / #863 spec 5.11, §11, F26: the dashboard's `discovery` diagnostics
block carries closed enums, counts, durations and booleans only.

Canary strings ride in the root path, a project directory name, transcript
text, a decode failure, an exception's text and a permission error; none may
reach the block or the producer's log lines.
"""
from __future__ import annotations

import importlib
import json
import os
import pathlib
import sys
import threading
import time

import pytest

from conftest import load_script, redirect_paths

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "bin"))

import _lib_discovery_producer as dp  # noqa: E402
import _lib_fsevents as fse  # noqa: E402
import _lib_ingest_frontier as frontier  # noqa: E402
from _fake_fsevents import FakeFSEvents  # noqa: E402

CANARIES = ("CANARYROOT7", "CANARYPROJ7", "CANARYTEXT7", "CANARYACCT7",
            "CANARYEXC7")

_TOP = {"mechanism", "role", "coverage", "lastReplay", "counts",
        "consumers", "work"}
_COVERAGE = {"state", "streams", "historyStreams", "rootsCovered",
             "incompleteProviders", "secondsSinceHeartbeat"}
_COUNTS = {"recordsWritten", "rescans", "directoryExpansions",
           "rotationsDeferred", "repairs", "rearms", "orphanCandidates"}
_CONSUMER = {"store", "provider", "lagRecords", "lastPlan", "reason",
             "outstanding", "polled"}
_WORK = {"dirEnumerations", "scopeEnumerations", "sourceStats",
         "cursorRows", "rollupChecks"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    base = pathlib.Path(os.path.realpath(tmp_path)) / "CANARYROOT7"
    base.mkdir()
    ns = load_script()
    redirect_paths(ns, monkeypatch, base)
    monkeypatch.delenv("CCTALLY_DISCOVERY_MECHANISM", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(base / "codex"))
    (base / "codex" / "sessions").mkdir(parents=True)
    project = base / ".claude" / "projects" / "-CANARYPROJ7"
    project.mkdir(parents=True, exist_ok=True)
    fake = FakeFSEvents()
    fse.set_backend(fake)
    fake.add_device(1, "VOL-CANARYACCT7", base, history=True,
                    boot_volume=True)
    dash = importlib.import_module("_cctally_dashboard")
    yield ns, dash, fake, base, project
    producer = getattr(dash, "_DISCOVERY_PRODUCER", None)
    if producer is not None:
        producer.close()
    fse.set_backend(None)


def _assert_shape(block):
    assert set(block) == _TOP
    assert block["mechanism"] in ("fsevents", "unavailable")
    assert block["role"] in ("holder", "observer", "none")
    assert set(block["coverage"]) == _COVERAGE
    assert block["coverage"]["state"] in ("live", "released", "absent")
    if block["lastReplay"] is not None:
        assert set(block["lastReplay"]) == {"outcome", "seconds", "events"}
        assert block["lastReplay"]["outcome"] in (
            "complete", "budget", "no_history", "loss", "uncovered_root")
    assert set(block["counts"]) == _COUNTS
    assert set(block["counts"]["rescans"]) == set(frontier.RESCAN_REASONS)
    for consumer in block["consumers"]:
        assert set(consumer) == _CONSUMER
        assert consumer["store"] in ("cache", "conversations")
        assert consumer["provider"] in ("claude", "codex")
        assert consumer["lastPlan"] in ("full", "targeted", "caught_up")
    assert set(block["work"]) == _WORK


def _assert_no_canary(text):
    for canary in CANARIES:
        assert canary not in text, canary


def test_the_block_carries_closed_values_only_through_failures(
        world, monkeypatch, capsys):
    """Detects (F26, §11): a root path, project name, volume label,
    transcript text or exception text reaching `/api/debug/backend`, or a
    block that does not match §5.11's keys."""
    ns, dash, fake, base, project = world
    cache = sys.modules["_cctally_cache"]
    src = project / "CANARYTEXT7.jsonl"
    src.write_text('{"type":"assistant","message":"CANARYTEXT7"}\n'
                   'not json CANARYTEXT7\n')
    producer = dash._DiscoveryProducer(clock=lambda: fake.now)
    monkeypatch.setattr(dash, "_DISCOVERY_PRODUCER", producer)
    producer.step()
    fake.emit(str(src), {"created", "is_file"})
    fake.drop("user_dropped", path=str(project))    # a loss path
    blocked = project / "CANARYPROJ7-locked"
    blocked.mkdir()
    blocked.chmod(0)                                # a permission error
    try:
        fake.now += dp.WATCHDOG_INTERVAL_S + 1
        producer.step()
        conn = ns["open_cache_db"]()
        try:
            frontier_owner = frontier.DashboardIngestFrontier(
                sys.modules["_cctally_core"].APP_DIR)

            def failing_fallback():
                return frontier.FrontierPlan(
                    "claude", "full",
                    reason=f"OSError: [Errno 13] {base}/CANARYEXC7")

            cache.discovery_plan(frontier_owner, "claude", "accounting",
                                 conn, role="holder",
                                 fallback=failing_fallback)
            cache.discovery_sync(conn, "claude", "accounting",
                                 role="explicit")
        finally:
            conn.close()
        block = dash._debug_discovery()
    finally:
        blocked.chmod(0o700)
    _assert_shape(block)
    text = json.dumps(block)
    _assert_no_canary(text)
    # The discovery code's own log lines. (Today's ingest warnings, such as
    # the lazy session_files fallback, name a source path on the local
    # terminal by design; they are unchanged here.)
    _assert_no_canary("\n".join(
        line for line in capsys.readouterr().err.splitlines()
        if line.startswith("[discovery]")))
    assert block["role"] == "holder"
    assert block["counts"]["recordsWritten"] >= 1


def test_a_reason_outside_the_closed_set_maps_to_other():
    """Detects (§5.11): a fallback reason carrying `str(OSError)` (a path)
    passed through to the diagnostics or the plan trace."""
    load_script()
    dash = importlib.import_module("_cctally_dashboard")
    assert dash.discovery_reason_code("OSError: /x/CANARYEXC7") == "other"
    assert dash.discovery_reason_code("covered") == "covered"
    assert dash.discovery_reason_code("source_truncated") == "source_truncated"
    assert dash.discovery_reason_code(None) == "none"
    # #1218: an early walk is named, not folded into ``other``.
    assert (dash.discovery_reason_code("certificate_separated")
            == "certificate_separated")
    for reason in frontier.RESCAN_REASONS:
        code = f"discovery_rescan:{reason}"
        assert dash.discovery_reason_code(code) == code


def test_a_producer_failure_logs_its_type_only(world, monkeypatch, capsys):
    """Detects (F26): a producer failure logging its exception text (which
    may name a root) to the dashboard's stderr."""
    ns, dash, fake, base, project = world

    def failing_factory():
        raise PermissionError(13, "denied", f"{base}/CANARYEXC7")

    producer = dash._DiscoveryProducer(producer_factory=failing_factory,
                                       clock=lambda: fake.now)
    stop = threading.Event()
    real_step = producer.step

    def one_step():
        stop.set()
        real_step()

    producer.step = one_step
    producer.run(stop)
    err = capsys.readouterr().err
    assert "PermissionError" in err
    _assert_no_canary(err)


def test_the_block_fails_closed(world, monkeypatch):
    """Detects (§5.11): a diagnostics failure breaking `/api/debug/backend`
    or leaking its exception."""
    ns, dash, fake, base, project = world

    def broken(*a, **k):
        raise OSError(f"{base}/CANARYEXC7")

    monkeypatch.setattr(dp, "_read_coverage", broken)
    block = dash._debug_discovery()
    _assert_shape(block)
    _assert_no_canary(json.dumps(block))


def _run_producer(dash, fake, monkeypatch, *, step_seconds):
    """A holder producer running its real loop in a thread, with a long
    step so a pump that waits for the step timeout cannot pass for a wake.
    Returns ``(producer, stop, thread, woke, steps)``: ``woke`` is set by
    the producer's consumer wake (a record written), ``steps`` counts the
    loop's iterations."""
    woke = threading.Event()
    producer = dash._DiscoveryProducer(wake=woke.set)
    producer.STEP_SECONDS = step_seconds
    monkeypatch.setattr(dash, "_DISCOVERY_PRODUCER", producer)
    steps = []
    real_step = producer.step

    def counting_step():
        steps.append(time.monotonic())
        real_step()

    producer.step = counting_step
    stop = threading.Event()
    thread = threading.Thread(target=producer.run, args=(stop,), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not (
            producer.holding() and woke.is_set()):
        time.sleep(0.01)
    assert producer.holding(), "the producer never took the lease"
    return producer, stop, thread, woke, steps


def _stop_producer(producer, stop, thread):
    stop.set()
    getattr(producer, "wake", lambda: None)()
    thread.join(timeout=10)
    assert not thread.is_alive()


def test_a_delivery_is_recorded_without_waiting_for_the_step(
        world, monkeypatch):
    """Detects (#789 fix8 R-DURABLE, §9 durable p95 <= 0.2 s): the producer
    pumping on a fixed step wait, so a delivered change reaches the journal
    only when the step timeout expires instead of when it is delivered."""
    ns, dash, fake, base, project = world
    producer, stop, thread, woke, steps = _run_producer(
        dash, fake, monkeypatch, step_seconds=5.0)
    try:
        woke.clear()
        src = project / "durable.jsonl"
        src.write_text('{"type":"user"}\n')
        started = time.monotonic()
        fake.emit(str(src), {"created", "is_file"})
        assert woke.wait(2.0), "the delivery waited for the step timeout"
        assert time.monotonic() - started < 1.0
    finally:
        _stop_producer(producer, stop, thread)


def test_an_idle_producer_wakes_only_on_its_step(world, monkeypatch):
    """Detects (#789 fix8 R-DURABLE): the delivery wake turning the idle
    producer into a busy loop (an event left set, or a wait that returns at
    once), which would raise the dashboard's idle CPU."""
    ns, dash, fake, base, project = world
    producer, stop, thread, woke, steps = _run_producer(
        dash, fake, monkeypatch, step_seconds=0.2)
    try:
        before = len(steps)
        time.sleep(1.0)
        idle = len(steps) - before
    finally:
        _stop_producer(producer, stop, thread)
    assert 2 <= idle <= 8, idle


def test_a_burst_of_deliveries_coalesces_into_few_pumps(world, monkeypatch):
    """Detects (#789 fix8 R-DURABLE): one pump per delivered event (a burst
    of N writes costing N loop iterations), or a burst left waiting for the
    step timeout."""
    ns, dash, fake, base, project = world
    producer, stop, thread, woke, steps = _run_producer(
        dash, fake, monkeypatch, step_seconds=5.0)
    try:
        sources = []
        for index in range(50):
            src = project / f"burst-{index}.jsonl"
            src.write_text('{"type":"user"}\n')
            sources.append(src)
        woke.clear()
        before = len(steps)
        for src in sources:
            fake.emit(str(src), {"created", "is_file"})
        assert woke.wait(2.0), "the burst waited for the step timeout"
        time.sleep(0.3)
        pumps = len(steps) - before
    finally:
        _stop_producer(producer, stop, thread)
    assert 1 <= pumps <= 5, pumps


@pytest.mark.parametrize("refusal", [
    {"deferred_reason": "pricing_write_refused"},
    {"maintenance_failed": True}])
def test_a_withheld_transcripts_pass_lists_its_provider_incomplete(
        world, refusal):
    """Detects (#789 fix9 R-BARRIER (k), §5.5): a transcripts pass refused at
    the pass level (a refused pricing write, a maintenance failure) that
    withholds its ack while the diagnostics still show the provider
    complete under its pre-sync plan, so an operator cannot see why the
    consumer keeps re-walking; or a refusal that outlives the later pass
    that certifies."""
    ns, dash, fake, base, project = world
    cache = sys.modules["_cctally_cache"]
    cache._DISCOVERY_REFUSALS.clear()        # module state of earlier tests
    conv = ns["open_conversations_db"]()
    try:
        owner = cache._discovery_owner("transcripts")
        unproven = dp.Coverage(frozenset(), {}, {"claude": "no_baseline"},
                               None)

        def run(**fields):
            plan = cache.discovery_plan(owner, "claude", "transcripts", conv,
                                        role="holder", coverage=unproven)
            stats = cache.IngestStats()
            for name, value in fields.items():
                setattr(stats, name, value)
            cache.discovery_complete(owner, "claude", "transcripts", conv,
                                     plan, stats)

        def claude_entry(block):
            (entry,) = [c for c in block["consumers"]
                        if (c["store"], c["provider"])
                        == ("conversations", "claude")]
            return entry

        # Codex is always incomplete (``held_open_writers``, #789 fix12).
        run(**refusal)
        block = dash._debug_discovery()
        _assert_shape(block)
        expected = refusal.get("deferred_reason", "maintenance_failed")
        assert block["coverage"]["incompleteProviders"] == 2
        assert claude_entry(block)["reason"] == expected
        run()                                       # a certified pass
        block = dash._debug_discovery()
        assert block["coverage"]["incompleteProviders"] == 1
        assert claude_entry(block)["reason"] != expected
    finally:
        conv.close()
