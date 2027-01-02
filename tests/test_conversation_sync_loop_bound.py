"""#583 S4 (F5) — the conversation loop's duty bound, proven algebraically.

The dashboard runs two work loops. The main one has been bounded since #313.
The second one — transcript ingest — computed its interval once and ended every
pass with a fixed ``wait(interval)``, which prevents literal 100% duty for
finite work but provides no scale-independent ceiling below it: a pass costing
30 s ran 30-on/5-off, about 86% duty, and nothing bounded that as
``conversations.db`` grew.

No wall-clock assertion appears anywhere in this file. A virtual monotonic clock
advances only when the fake pass or the fake wait says it does, so every test
measures the scheduling algebra and never the machine (D-1).

``tests/test_dashboard_sync_cooldown.py`` owns the MAIN loop's contract; this
file is deliberately separate rather than an extension of it.
"""
import argparse
import importlib
import os
import sqlite3
import sys
import threading

import pytest

from conftest import load_script, redirect_paths
from tests._support_http import (PRESENCE_BACKSTOP_SECONDS,
                                 inert_startup_heap_freeze)


def _dash():
    load_script()  # sets sys.path so sibling modules import
    return importlib.import_module("_cctally_dashboard")


class _VirtualClock:
    """A monotonic clock nothing but this test advances."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class _Stop:
    """Stops the loop once the scripted passes are exhausted."""

    def __init__(self, remaining):
        self._remaining = remaining

    def is_set(self):
        return not self._remaining


def _run_loop(dash, *, work_costs, interval, record=None):
    clock = _VirtualClock()
    starts, works = [], []
    remaining = list(work_costs)
    stop = _Stop(remaining)

    def run_iteration():
        starts.append(clock.now)
        cost = remaining.pop(0)
        works.append(cost)
        clock.advance(cost)
        return "ok"

    def wait(seconds):
        clock.advance(max(0.0, seconds))
        return False

    dash._conversation_sync_loop(
        stop=stop,
        interval=interval,
        run_iteration=run_iteration,
        monotonic=clock.monotonic,
        thread_time_ns=lambda: 0,
        wait=wait,
        record=record if record is not None else (lambda **kw: None),
    )
    return starts, works


# --- criterion 1: the duty bound -------------------------------------------


def test_period_is_at_least_twice_work_when_work_exceeds_interval():
    dash = _dash()
    starts, works = _run_loop(
        dash, work_costs=[30.0, 30.0, 30.0, 30.0], interval=5.0
    )
    assert len(starts) == 4
    for i in range(len(starts) - 1):
        assert starts[i + 1] - starts[i] >= 2 * works[i], (
            f"pass {i} ran at >50% duty: period "
            f"{starts[i + 1] - starts[i]} < 2*{works[i]}"
        )


def test_the_bound_holds_for_alternating_pass_costs():
    """A uniform script cannot distinguish a per-pass bound from a constant
    one, so the costs alternate."""
    dash = _dash()
    starts, works = _run_loop(
        dash, work_costs=[30.0, 6.0, 90.0, 7.0, 45.0], interval=5.0
    )
    for i in range(len(starts) - 1):
        assert starts[i + 1] - starts[i] >= 2 * works[i]


def test_light_passes_keep_the_existing_work_plus_interval_cadence():
    """Below the interval the loop must behave exactly as it does today, so a
    small install sees no behavioural change at all."""
    dash = _dash()
    starts, works = _run_loop(
        dash, work_costs=[0.5, 0.5, 0.5, 0.5], interval=5.0
    )
    for i in range(len(starts) - 1):
        assert starts[i + 1] - starts[i] == works[i] + 5.0


def test_cpu_pacing_sleep_is_not_charged_as_work(monkeypatch):
    """#862 Task B: a pass is one paced owner unit. The time the CPU pacer
    kept it asleep is not work, so it neither lengthens the cooldown nor
    shifts the cadence; the recorded duration is still the pass's wall time.
    Charging it would turn the pacer's spreading into a slower cadence (a
    longer mutation-to-render) with no CPU saved."""
    import contextlib
    import types

    import _lib_cpu_pacer

    dash = _dash()
    units = []

    @contextlib.contextmanager
    def owner_unit(name="unit"):
        record = types.SimpleNamespace(name=name, paused=0.0)
        units.append(record)
        yield record

    monkeypatch.setattr(_lib_cpu_pacer, "owner_unit", owner_unit)
    clock = _VirtualClock()
    starts, durations = [], []
    remaining = [3, 3, 3]

    def run_iteration():
        starts.append(clock.now)
        remaining.pop()
        clock.advance(6.0)            # 6 s of work ...
        units[-1].paused = 4.0        # ... of which the pacer slept 4
        return "ok"

    dash._conversation_sync_loop(
        stop=_Stop(remaining), interval=5.0, run_iteration=run_iteration,
        monotonic=clock.monotonic, thread_time_ns=lambda: 0,
        wait=lambda seconds: clock.advance(max(0.0, seconds)),
        record=lambda **kw: durations.append(kw["duration_ns"] / 1e9),
    )
    # Work 2 s < interval: period = (6 s wall) + 5 s - nothing for the pause
    # beyond the wall it already took: next start = t0 + 2 + max(5, 2) = 7.
    assert starts == [0.0, 7.0, 14.0]
    assert durations == [6.0, 6.0, 6.0]
    assert [u.name for u in units] == ["conversation"] * 3


def test_a_bulk_childs_waits_count_as_paused_for_the_duty_floor(monkeypatch):
    """#1157 §3.4: a pass that waited for the shared high-memory slot, or
    whose bulk child paused, reports that time as ``external_paused``. It is
    not this loop's work, so it must not lengthen the cooldown: charging it
    would slow the cadence by the queue wait of an unrelated child."""
    import contextlib
    import types

    import _lib_cpu_pacer

    dash = _dash()
    units = []

    @contextlib.contextmanager
    def owner_unit(name="unit"):
        record = types.SimpleNamespace(name=name, paused=0.0,
                                       external_paused=0.0)
        units.append(record)
        yield record

    monkeypatch.setattr(_lib_cpu_pacer, "owner_unit", owner_unit)
    clock = _VirtualClock()
    starts = []
    remaining = [3, 3, 3]

    def run_iteration():
        starts.append(clock.now)
        remaining.pop()
        clock.advance(20.0)                # 20 s of wall time ...
        units[-1].paused = 2.0             # ... 2 s paced in-process
        units[-1].external_paused = 16.0   # ... 16 s queued or child-paused
        return "ok"

    dash._conversation_sync_loop(
        stop=_Stop(remaining), interval=5.0, run_iteration=run_iteration,
        monotonic=clock.monotonic, thread_time_ns=lambda: 0,
        wait=lambda seconds: clock.advance(max(0.0, seconds)),
        record=lambda **kw: None,
    )
    # Work 2 s < interval: next start = t0 + 2 + max(5, 2) = t0 + 7, never
    # earlier than the 20 s the pass already took (t0 + 20).
    assert starts == [0.0, 20.0, 40.0]


def test_the_two_deadline_helpers_agree_algebraically():
    """A divergence from the main loop's bound must be a deliberate act."""
    dash = _dash()
    for t0, interval, work in [
        (0.0, 5.0, 0.5), (10.0, 5.0, 5.0), (3.0, 5.0, 30.0), (0.0, 0.0, 0.0),
    ]:
        assert (dash._conversation_next_deadline(t0, interval, work)
                == dash._next_deadline(t0, interval, work))


def test_the_deadline_helper_is_a_separate_function():
    """C-2: sharing one helper would let a later change to the main loop's
    scheduling silently remove this thread's bound."""
    dash = _dash()
    assert dash._conversation_next_deadline is not dash._next_deadline


# --- criterion 2: a pass is one visit to the index of each provider --------


class _Owner:
    """An index owner whose visits have the given results, in turn."""

    told = None
    mode = "full"

    def __init__(self, *results, cost=0.0, clock=None):
        self.results = list(results)
        self.visits = 0
        self._charge = (lambda: clock.advance(cost)) if clock else (
            lambda: None)

    def visit(self):
        self.visits += 1
        self._charge()
        result = self.results.pop(0) if len(self.results) > 1 else (
            self.results[0])
        if isinstance(result, Exception):
            raise result
        return result


def _visited(sync=None, **fields):
    """The result of an `owner_pass` that read one file, or as stated."""
    lifecycle = importlib.import_module("_cctally_transcript_lifecycle")
    cache = importlib.import_module("_cctally_cache")
    stats = cache.IngestStats(**{"files_total": 1, "files_processed": 1,
                                 **(sync or {})})
    return lifecycle.OwnerPassResult(sync=stats, **fields)


def _with_owners(dash, monkeypatch, claude, codex, *, worker=False):
    monkeypatch.setattr(dash, "_TRANSCRIPT_OWNERS",
                        {"claude": claude, "codex": codex})
    monkeypatch.setattr(dash, "_codex_worker_in_progress", lambda: worker)


def test_a_pass_charges_both_visits_and_one_failure_costs_only_its_own(
        monkeypatch, capsys):
    """Detects: transcript work outside the duty bound, a file that Claude's
    index cannot take stopping Codex transcripts too, or the loop ending."""
    dash = _dash()
    clock = _VirtualClock()
    claude = _Owner(RuntimeError("injected"), cost=8.0, clock=clock)
    codex = _Owner(_visited(), cost=32.0, clock=clock)
    _with_owners(dash, monkeypatch, claude, codex)
    recorded, remaining = [], [None, None]

    def run_iteration():
        remaining.pop()
        return dash._conversation_sync_pass()

    dash._conversation_sync_loop(
        stop=_Stop(remaining), interval=5.0, run_iteration=run_iteration,
        monotonic=clock.monotonic, thread_time_ns=lambda: 0,
        wait=lambda seconds: clock.advance(max(0.0, seconds)),
        record=lambda **kw: recorded.append(kw))
    assert (claude.visits, codex.visits) == (2, 2)
    assert [r["duration_ns"] for r in recorded] == [int(40e9)] * 2
    assert recorded[1]["started_ns"] - recorded[0]["started_ns"] >= int(80e9)
    assert [r["status"] for r in recorded] == ["error", "error"]
    assert (recorded[0]["codex_mode"], recorded[0]["codex_files"]) == ("full", 1)
    assert "RuntimeError: injected" in capsys.readouterr().err


@pytest.mark.parametrize("result, worker, expected", [
    ({}, False, ("ok", True, True)),
    # A detached Codex worker that still does startup work.
    ({}, True, ("ok", False, False)),
    ({"more": True}, False, ("ok", False, False)),
    ({"busy": True}, False, ("ok", False, False)),
    ({"sync": {"files_failed": 1, "failed_paths": {"/bad"}}}, False,
     ("ok", True, False)),
    ({"state": "disk_full"}, False, ("store_unavailable", True, False)),
])
def test_what_a_pass_says_about_the_end_of_the_startup_writes(
        monkeypatch, result, worker, expected):
    """Detects: the write budget judging a dashboard that is still filling its
    indexes, or never judging one whose disk is full for its whole life."""
    dash = _dash()
    _with_owners(dash, monkeypatch, _Owner(_visited(**result)), _Owner(None),
                 worker=worker)
    status = dash._conversation_sync_pass()
    assert (str(status), status.drain["census_complete"],
            status.drain["certifiable"]) == expected
    assert status.drain["providers"]["codex"]["residual"] is None


def test_a_reader_that_cannot_use_the_kept_store_wakes_an_owner(monkeypatch):
    """Detects: a conversation without its kept text for minutes, because
    nobody is told that the store needs its repair."""
    from types import SimpleNamespace
    dash = _dash()
    owners = {name: SimpleNamespace(asked=threading.Event())
              for name in ("claude", "codex")}
    monkeypatch.setattr(dash, "_TRANSCRIPT_OWNERS", owners)
    monkeypatch.setattr(dash, "_CONVERSATION_WAKE_EVENT", threading.Event())
    dash._dashboard_owner_attention("transcripts-kept", SimpleNamespace(
        readable=False, reason="damaged", obligations=()))
    assert all(owner.asked.is_set() for owner in owners.values())
    assert dash._CONVERSATION_WAKE_EVENT.is_set()


def test_a_trouble_that_lasts_is_printed_once(monkeypatch, capsys):
    """Detects: a full disk filling the terminal with a line every five
    seconds."""
    dash = _dash()
    _with_owners(dash, monkeypatch, _Owner(
        *[_visited(state="old_store")] * 3, _visited(),
        _visited(state="old_store")), _Owner(None))
    for _ in range(5):
        dash._conversation_sync_pass()
    err = capsys.readouterr().err
    assert err.count("the claude index waits: another cctally process") == 2


def test_an_escaping_pass_is_recorded_as_error_and_still_bounded():
    """The loop must outlive one bad pass, charge its cost, and keep waiting."""
    dash = _dash()
    clock = _VirtualClock()
    recorded = []
    remaining = [None, None]
    stop = _Stop(remaining)

    def run_iteration():
        remaining.pop()
        clock.advance(30.0)
        raise RuntimeError("pass exploded")

    def monotonic():
        return clock.now

    def wait(seconds):
        clock.advance(max(0.0, seconds))

    def record(**kw):
        recorded.append(kw)

    dash._conversation_sync_loop(
        stop=stop, interval=5.0, run_iteration=run_iteration,
        monotonic=monotonic, thread_time_ns=lambda: 0, wait=wait,
        record=record,
    )
    assert [r["status"] for r in recorded] == ["error", "error"]
    assert recorded[0]["duration_ns"] == int(30.0 * 1e9)
    starts = [r["started_ns"] for r in recorded]
    assert starts[1] - starts[0] >= int(2 * 30.0 * 1e9)


# --- criterion 3b: production really uses the extracted loop ---------------


class _NoopThread(threading.Thread):
    def __init__(self, *a, **k):
        super().__init__(daemon=True)

    def run(self):
        pass


class _NoopSyncThread:
    """Stand-in for the unrelated main-sync thread in the wiring test."""

    def __init__(self, *a, **k):
        pass

    def start(self):
        pass

    def stop(self):
        pass


def test_shutdown_ends_the_wait_of_both_owner_loops(monkeypatch, tmp_path):
    """#1218. Detects a dashboard that is slow to exit: each loop sleeps on its
    own wake event, so the real `cmd_dashboard` sets that event after the
    loop's stop, and the refresh thread has ended before the shutdown moves on
    from it."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    dash = _dash()
    asleep = {"refresh": threading.Event(), "conversation": threading.Event()}
    refresh_ended, both_ended = threading.Event(), threading.Event()
    seen = {}

    def refresh_loop(**kw):
        asleep["refresh"].set()
        while not kw["stop"].is_set():
            kw["wait_for_wake"](False, 1000.0)
        refresh_ended.set()

    def conversation_loop(**kw):
        asleep["conversation"].set()
        assert kw["stop"].wait(timeout=PRESENCE_BACKSTOP_SECONDS)
        seen["refresh ended first"] = refresh_ended.is_set()
        seen["woken"] = kw["wake"].wait(timeout=PRESENCE_BACKSTOP_SECONDS)
        both_ended.set()

    monkeypatch.setattr(dash, "_dashboard_sync_loop", refresh_loop)
    monkeypatch.setattr(dash, "_conversation_sync_loop", conversation_loop)
    # A wait that is not ended early lasts until the join gives up.
    monkeypatch.setattr(dash, "_LOOP_WAIT_CAP_SECONDS",
                        2 * PRESENCE_BACKSTOP_SECONDS)
    monkeypatch.setattr(dash, "_DashboardUpdateCheckThread", _NoopThread)
    inert_startup_heap_freeze(monkeypatch, dash)
    servers = []
    real_server_cls = dash._QuietThreadingHTTPServer

    class _RecordingServer(real_server_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append(self)

    monkeypatch.setattr(dash, "_QuietThreadingHTTPServer", _RecordingServer)

    def until_both_sleep(*_args):
        for event in asleep.values():
            assert event.wait(timeout=PRESENCE_BACKSTOP_SECONDS)

    monkeypatch.setattr(dash, "_dashboard_wait_for_signal", until_both_sleep)
    args = argparse.Namespace(
        host="127.0.0.1", port=0, no_browser=True, no_sync=False,
        sync_interval=PRESENCE_BACKSTOP_SECONDS, tz=None)
    try:
        assert dash.cmd_dashboard(args) == 0
    finally:
        for server in servers:
            server.server_close()
    assert both_ended.wait(timeout=2 * PRESENCE_BACKSTOP_SECONDS)
    assert seen == {"refresh ended first": True, "woken": True}


def test_no_sync_never_starts_the_conversation_thread(monkeypatch):
    """`--no-sync` leaves the thread unstarted, which is why an empty
    conversation ring is that mode's correct permanent reading."""
    dash = _dash()
    stop = threading.Event()
    assert dash._make_conversation_sync_thread(
        stop=stop, sync_interval=30.0, no_sync=True
    ) is None
    thread = dash._make_conversation_sync_thread(
        stop=stop, sync_interval=30.0, no_sync=False
    )
    assert thread is not None
    assert thread.name == "dashboard-conversations-sync"
    assert thread.daemon is True


# --- #939 D5: the loop feeds writeIo's startup admission hold ---------------


def _release_spy(dash, monkeypatch, verdicts):
    wio = dash._lib_write_io
    observed, released = [], []

    def observe(info, *, started_ns, seq):
        observed.append((info, seq))
        return verdicts.pop(0) if verdicts else None

    monkeypatch.setattr(wio, "observe_conversation_pass", observe)
    monkeypatch.setattr(wio, "release_admission",
                        lambda reason: released.append(reason) or True)
    return observed, released


def test_the_loop_releases_on_the_evaluators_verdict_and_on_exit(monkeypatch):
    """Detects: a verdict the loop never acts on (a permanent hold), or a loop
    that ends without releasing (a dead loop holding admission)."""
    dash = _dash()
    observed, released = _release_spy(dash, monkeypatch, [None, "settled"])
    drain = {"census_complete": True}
    passes = [dash._ConversationPassStatus("ok", drain=drain)] * 3
    stop = _Stop(passes)
    clock = _VirtualClock()

    def run_iteration():
        return passes.pop(0)

    dash._conversation_sync_loop(
        stop=stop, interval=5.0, run_iteration=run_iteration,
        monotonic=clock.monotonic, thread_time_ns=lambda: 0,
        wait=lambda seconds: clock.advance(max(0.0, seconds)),
        record=lambda **kw: None)
    assert [seq for _info, seq in observed] == [1, 2, 3]
    assert all(info is drain for info, _seq in observed)
    assert released == ["settled", "loopExit"]


def test_a_pass_without_drain_information_is_observed_as_incomplete(
        monkeypatch):
    dash = _dash()
    observed, released = _release_spy(dash, monkeypatch, [])
    _run_loop(dash, work_costs=[1.0], interval=5.0)
    assert observed == [(None, 1)]
    assert released == ["loopExit"]


def test_a_base_exception_in_a_pass_still_releases(monkeypatch):
    dash = _dash()
    _observed, released = _release_spy(dash, monkeypatch, [])

    class _Stopper(BaseException):
        pass

    def run_iteration():
        raise _Stopper()

    stop = threading.Event()
    try:
        dash._conversation_sync_loop(
            stop=stop, interval=5.0, run_iteration=run_iteration,
            thread_time_ns=lambda: 0, record=lambda **kw: None)
    except _Stopper:
        pass
    else:
        raise AssertionError("the BaseException must propagate")
    assert released == ["loopExit"]


def test_a_loop_stopped_before_its_first_pass_releases(monkeypatch):
    dash = _dash()
    _observed, released = _release_spy(dash, monkeypatch, [])
    stop = threading.Event()
    stop.set()
    dash._conversation_sync_loop(stop=stop, interval=5.0,
                                 run_iteration=lambda: "ok")
    assert released == ["loopExit"]


@pytest.mark.parametrize("results, expected", [
    # The same trouble at every pass is where this dashboard stays.
    (["disk_full", "disk_full"], "settled"),
    (["ok", "disk_full", "ok"], "loopExit"),
    # A visit that raised can have written before it did.
    (["error", "error"], "loopExit"),
])
def test_a_lasting_trouble_ends_the_startup_hold(monkeypatch, results,
                                                 expected):
    """Detects: a dashboard whose index has the same trouble at every pass
    never judging its writes, or one release across a recovery."""
    dash = _dash()
    wio = dash._lib_write_io
    monkeypatch.setattr(wio, "_STATE", wio._STATE)   # restored at teardown
    wio.reset_for_tests(counter=wio.ProcessWriteCounter(
        platform="darwin", darwin_reader=lambda _pid=None: 0))
    wio.hold_admission()
    wio.observe_accounting_tick(ended_ns=0, census_complete=True,
                                residuals={"claude": (), "codex": ()})
    bad = {"files_failed": 1, "failed_paths": {"/bad"}}
    made = {"ok": lambda: _visited(sync=bad),
            "disk_full": lambda: _visited(state="disk_full"),
            "error": lambda: RuntimeError("injected")}
    remaining = [made[name]() for name in results]
    owner = _Owner(None)
    owner.visit = lambda: _Owner(remaining.pop(0)).visit()
    _with_owners(dash, monkeypatch, owner, _Owner(None))
    clock = _VirtualClock()
    clock.advance(1.0)

    def run_iteration():
        clock.advance(1.0)
        return dash._conversation_sync_pass()

    dash._conversation_sync_loop(
        stop=_Stop(remaining), interval=5.0, run_iteration=run_iteration,
        monotonic=clock.monotonic, thread_time_ns=lambda: 0,
        wait=lambda seconds: clock.advance(max(0.0, seconds)),
        record=lambda **kw: None)
    assert wio.write_io_payload()["coldStartup"]["releasedBy"] == expected


@pytest.mark.parametrize("raising", ["observe", "release"])
def test_an_evaluator_exception_never_stops_ingest(monkeypatch, capsys,
                                                    raising):
    """Detects: a bug in writeIo's evaluator ending the conversation loop, so
    transcript ingest stops for the dashboard's whole life."""
    dash = _dash()
    wio = dash._lib_write_io
    released = []

    def observe(info, *, started_ns, seq):
        if raising == "observe":
            raise RuntimeError("evaluator bug")
        return "settled"

    def release(reason):
        if raising == "release" and reason != "loopExit":
            raise RuntimeError("release bug")
        released.append(reason)
        return True

    monkeypatch.setattr(wio, "observe_conversation_pass", observe)
    monkeypatch.setattr(wio, "release_admission", release)
    starts, _works = _run_loop(dash, work_costs=[1.0, 1.0, 1.0], interval=5.0)
    assert len(starts) == 3
    assert released == ["loopExit"]
    assert capsys.readouterr().err.count("evaluator bug" if raising == "observe"
                                         else "release bug") == 1


@pytest.mark.parametrize("no_sync, reason", [
    (False, "warming_up"), (True, "sync_disabled")])
def test_cmd_dashboard_places_the_hold_before_the_main_sync_thread(
        monkeypatch, tmp_path, no_sync, reason):
    """Detects: a hold placed after the main sync thread already published a
    non-cold snapshot (admitting warm too early), or a hold under --no-sync
    that nothing would ever release. #938: a running --no-sync dashboard whose
    disk-writes statistic still says it is warming up, or a syncing one that
    says sync is off."""
    dash = _dash()      # loads the script; patch the module it registered
    ns = sys.modules["cctally"].__dict__
    redirect_paths(ns, monkeypatch, tmp_path)
    events = []
    monkeypatch.setattr(dash._lib_write_io, "hold_admission",
                        lambda: events.append("hold"))

    class _OrderedSyncThread(_NoopSyncThread):
        def start(self):
            events.append("sync_start")

    monkeypatch.setattr(dash, "_conversation_sync_loop", lambda **kw: None)
    monkeypatch.setattr(dash, "_DashboardUpdateCheckThread", _NoopThread)
    monkeypatch.setitem(ns, "_TuiSyncThread", _OrderedSyncThread)
    inert_startup_heap_freeze(monkeypatch, dash)
    servers = []
    real_server_cls = dash._QuietThreadingHTTPServer

    class _RecordingServer(real_server_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append(self)

    monkeypatch.setattr(dash, "_QuietThreadingHTTPServer", _RecordingServer)
    wio = dash._lib_write_io
    wio.reset_for_tests(counter=wio.ProcessWriteCounter(
        platform="darwin", darwin_reader=lambda _pid=None: 4096))
    reasons = []

    def serving(*_args):
        reasons.append(wio.write_io_payload()["budget"]["reasons"])

    monkeypatch.setattr(dash, "_dashboard_wait_for_signal", serving)
    args = argparse.Namespace(host="127.0.0.1", port=0, no_browser=True,
                              no_sync=no_sync, sync_interval=1000, tz=None)
    try:
        assert dash.cmd_dashboard(args) == 0
        for server in servers:
            server.server_close()
        assert events == ([] if no_sync else ["hold", "sync_start"])
        assert reasons == [[reason]]
        # The mode ends with the dashboard, for a caller in this process.
        assert wio.write_io_payload()["budget"]["reasons"] == ["warming_up"]
    finally:
        wio.reset_for_tests()


# --- #1094 D6: the automatic FTS verification step on the conversation thread


def test_the_owner_looks_through_all_folders_only_when_it_is_due(monkeypatch):
    """Detects: the transcript folders of a user walked at every tick for as
    long as the dashboard runs, an idle dashboard that never rests, or a file
    that the accounting did not name and nobody ever reads."""
    dash = _dash()
    # As the dashboard finds it: `load_script` loads the modules anew.
    lifecycle = importlib.import_module("_cctally_transcript_lifecycle")
    clock = _VirtualClock()
    asked, results = [], []

    def owner_pass(provider, *, only_paths):
        asked.append(only_paths)
        result = results.pop(0) if results else {}
        if isinstance(result, Exception):
            raise result
        return lifecycle.OwnerPassResult(**result)

    monkeypatch.setattr(lifecycle, "owner_pass", owner_pass)
    accounting = sqlite3.connect(":memory:")
    accounting.execute("CREATE TABLE session_files(path PRIMARY KEY, "
                       "size_bytes, mtime_ns, last_byte_offset)")
    held = type("Held", (), {"execute": accounting.execute,
                             "close": lambda self: None})()
    monkeypatch.setattr(dash, "open_cache_db_owner", lambda: held)
    monkeypatch.setattr(dash, "_accounting_store_state",
                        lambda: accounting.total_changes)
    owner = dash._TranscriptOwner("claude")

    def visit(*grown, after=0.0, result=None):
        clock.advance(after)
        for path in grown:
            accounting.execute(
                "INSERT INTO session_files VALUES (?, 1, 1, 1) ON CONFLICT "
                "DO UPDATE SET size_bytes = size_bytes + 1", (path,))
        if result is not None:
            results.append(result)
        del asked[:]
        owner.visit(monotonic=clock.monotonic)
        return asked[0] if asked else "nothing"

    assert visit("a", "b") is None                          # The first look.
    assert visit(after=5.0) == "nothing"
    assert visit("a", after=5.0) == {"a"}
    assert visit(after=5.0) == "nothing"
    owner.asked.set()                                       # By a reader.
    assert visit(after=5.0) is None
    assert visit(after=owner.FULL_EVERY - 1) == "nothing"
    assert visit(after=1.0, result={"more": True}) is None
    assert visit(after=5.0) is None                         # It goes on.
    # A visit that failed is not repeated at every tick, nor forgotten: what
    # grew stays wanted until a visit took it.
    for result in ({"state": "disk_full"}, {"busy": True}):
        assert visit("a", after=5.0, result=result) == {"a"}
        assert visit("b", after=5.0) == {"a", "b"}
        assert visit(after=owner.RETRY) is None
    with pytest.raises(OSError):
        visit("a", after=5.0, result=OSError())
    assert visit(after=5.0) == {"a"}
    assert visit(after=owner.RETRY) is None


def test_every_write_of_the_accounting_wakes_the_owner(monkeypatch, tmp_path):
    """Detects: a transcript that never grows on the page, because the write
    that told of it left the file of the store looking as it did."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    dash = importlib.import_module("_cctally_dashboard")
    conn = ns["open_cache_db"]()
    files = [f"{ns['_cctally_core'].CACHE_DB_PATH}{suffix}"
             for suffix in ("", "-wal")]

    def state():
        # As if the last write was a while ago.
        for path in files:
            st = os.stat(path)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns - 5 * 10 ** 9))
        return dash._accounting_store_state()

    conn.execute("INSERT INTO cache_meta VALUES ('a', '1')")
    conn.commit()
    # Too young to tell a second write of the same moment from the first.
    assert dash._accounting_store_state() is None
    before = state()
    assert before is not None and dash._accounting_store_state() == before
    conn.execute("UPDATE cache_meta SET value = '2' WHERE key = 'a'")
    conn.commit()
    assert dash._accounting_store_state() != before
    conn.close()


# ── #1218 §5.3: both halves of a whole-tree Codex walk pause ───────────────


class _PacedCodex:
    """The real Codex walk over a small synced store, under an enrolled
    owner that always reads over its target, on a virtual clock. ``events``
    records each pause ``(phase, seconds)`` and every wrapped step."""

    def __init__(self, tmp_path, monkeypatch, *, max_pause=0.1):
        from _codex_zstd_fixtures import conversation_records, write_rollout
        from test_codex_bounded_ingest import _auth_json

        self.ns = load_script()
        redirect_paths(self.ns, monkeypatch, tmp_path / "data")
        home = tmp_path / "codex"
        day = home / "sessions" / "2026" / "07" / "20"
        monkeypatch.setenv("CODEX_HOME", str(home))
        self.rollouts = []
        for index in range(8):
            native = f"0199aaaa-bbbb-7ccc-8ddd-eeeeffff000{index}"
            path = day / f"rollout-2026-07-20T11-00-0{index}-{native}.jsonl"
            write_rollout(path, conversation_records(
                1, session_id=native, label=f"p{index}"))
            self.rollouts.append(str(path))
        (home / "auth.json").write_text(_auth_json("acct-a", "a@example.com"))
        self.cache = sys.modules["_cctally_cache"]
        self.quota = importlib.import_module("_cctally_quota")
        self.core = self.cache._cctally_core
        self.pacer = self.cache._lib_cpu_pacer
        self.monkeypatch = monkeypatch
        conn = self.open()
        self.sync(conn)
        conn.close()
        self.conn, self.phase, self.events = None, "before", []
        #: Seconds discovery may find itself over the target for.
        self.discovery_hot_for = float("inf")
        clock = _VirtualClock()

        def sleep(seconds):
            assert self.conn is None or not self.conn.in_transaction
            clock.advance(seconds)
            self.events.append((self.phase, seconds))

        def reading():
            hot = (self.phase != "discovery"
                   or self.paused("discovery") < self.discovery_hot_for - 1e-9)
            return 1.0 if hot else 0.0

        process = self.pacer.CpuPacer(
            monotonic=clock.monotonic, cpu_clock=lambda: 0.0, sleep=sleep,
            reading=reading, max_pause=max_pause, unit_budget=100.0,
            quantum=1.0, check_interval=0.0)
        process.armed = True
        self.process = process
        monkeypatch.setattr(self.pacer, "PACER", process)
        monkeypatch.setattr(self.pacer, "_SAFE_PREDICATE", lambda: False)
        monkeypatch.setattr(self.cache, "_DISCOVERY_PACE_DIRECTORIES", 1)
        real = self.cache._discover_codex_files_with_roots

        def discover(*args, **kwargs):
            self.phase = "discovery"
            try:
                return real(*args, **kwargs)
            finally:
                self.phase = "walk"

        monkeypatch.setattr(
            self.cache, "_discover_codex_files_with_roots", discover)

    def open(self):
        return self.ns["open_cache_db"]()

    def sync(self, conn, **kwargs):
        return self.cache.sync_codex_cache(
            conn, maintenance="caller", **kwargs)

    def locks(self):
        return [self.core.CACHE_LOCK_PATH, self.core.CACHE_LOCK_CODEX_PATH]

    def step(self, name, module, attribute):
        """Record ``module.attribute`` as ``name`` when it starts and ends."""
        real = getattr(module, attribute)

        def recorded(*args, **kwargs):
            self.events.append((name, "start"))
            try:
                return real(*args, **kwargs)
            finally:
                self.events.append((name, "end"))

        self.monkeypatch.setattr(module, attribute, recorded)

    def on_release(self, observe):
        """Call ``observe`` as each of the walk's writer flocks is released."""
        import fcntl
        import os

        wanted = {os.stat(path).st_ino for path in self.locks()}
        real = fcntl.flock

        def flock(fd, operation):
            if operation == fcntl.LOCK_UN and os.fstat(
                    fd if isinstance(fd, int) else fd.fileno()
                    ).st_ino in wanted:
                observe()
            return real(fd, operation)

        self.monkeypatch.setattr(fcntl, "flock", flock)

    def run(self, **kwargs):
        """One walk in an owner unit. Returns its stats."""
        self.conn = self.open()
        try:
            with self.pacer.owner_unit():
                return self.sync(self.conn, **kwargs)
        finally:
            conn, self.conn = self.conn, None
            conn.close()

    def paused(self, *phases):
        return sum(seconds for phase, seconds in self.events
                   if phase in phases and not isinstance(seconds, str))


@pytest.mark.parametrize("discovery", [0.1])
def test_a_codex_walk_paces_discovery_and_what_follows_it(
        tmp_path, monkeypatch, discovery):
    """#1218. Detects the unpaced burst after discovery returning (0.25-0.3 s
    of CPU in the prune plan, the file loop and the rollup reconcile, because
    discovery had used the one bound, or because accounting had none), and
    the two halves together holding the writer flock for more than the locked
    budget. What discovery leaves goes to the walk after it."""
    env = _PacedCodex(tmp_path, monkeypatch)
    monkeypatch.setattr(env.cache, "_LOCKED_WALK_PACE_EVERY", 1)
    env.discovery_hot_for = discovery
    env.on_release(lambda: setattr(env, "phase", "released"))
    env.run()
    assert env.paused("before") == 0
    assert env.paused("discovery") == pytest.approx(discovery)
    assert env.paused("walk") == pytest.approx(
        env.pacer.LOCKED_PAUSE_BUDGET_SECONDS - discovery)
    assert env.process._cap_left() is None


def test_a_codex_walk_in_a_transaction_never_pauses():
    """#1218. Detects a pause that holds a writer transaction open, although
    the caller's caller declared a safe region, and a bound left open for
    the locked checkpoints that follow."""
    import contextlib

    _dash()
    cache = importlib.import_module("_cctally_cache")
    pacer = cache._lib_cpu_pacer
    conn = type("Conn", (), {"in_transaction": True})()
    process = pacer.CpuPacer(
        monotonic=_VirtualClock().monotonic, cpu_clock=lambda: 0.0,
        sleep=lambda _s: pytest.fail("paused"), reading=lambda: 1.0,
        check_interval=0.0)
    process.armed = True
    with pytest.MonkeyPatch.context() as patch, \
            contextlib.ExitStack() as pauses:
        patch.setattr(pacer, "PACER", process)
        patch.setattr(pacer, "_SAFE_PREDICATE", lambda: False)
        with pacer.owner_unit(), pacer.safe_region():
            with cache._paced_codex_walk(conn, pauses):
                pacer.auto_pace()
            assert not process.in_bounded()
            pacer.locked_checkpoint(conn)


@pytest.mark.parametrize("ending", ["walk error"])
def test_no_pause_bound_outlives_the_writer_flock(
        tmp_path, monkeypatch, ending):
    """#1218. Guards an equality with the replaced code, whose bound the
    caller closed. Detects one left open on the owner thread when the walk
    ends: every later checkpoint of that thread would count as a locked one
    and stop pausing once it is spent. Whatever the ending, the caller's own
    bound is the one it had before the flock is released, less what the walk
    used of it, and the flock is released."""
    import fcntl
    import gc

    class _Boom(Exception):
        pass

    env = _PacedCodex(tmp_path, monkeypatch)
    boundaries, releases, reached = [], [], []

    def bound():
        return getattr(env.process._tls, "cap", None)

    real_select = env.cache._select_codex_container
    real_boundary = env.cache._wal_checkpoint.at_boundary

    def select(*args, **kwargs):
        reached.append("file")
        if ending == "walk error":
            raise _Boom
        return real_select(*args, **kwargs)

    def boundary(conn):
        if reached:
            boundaries.append(bound())
            if ending == "cleanup error":
                raise _Boom
        return real_boundary(conn)

    monkeypatch.setattr(env.cache, "_select_codex_container", select)
    monkeypatch.setattr(env.cache._wal_checkpoint, "at_boundary", boundary)
    env.on_release(lambda: releases.append(bound()))

    def at_the_end():
        # The walk's last boundary is its cleanup's.
        assert boundaries and (releases or ending == "cleanup error")
        return [boundaries[-1], *releases]

    def one_walk():
        del boundaries[:], releases[:], reached[:], env.events[:]
        env.phase = "before"
        try:
            env.run()
        except _Boom:
            assert ending != "return"
        else:
            assert ending == "return"
        gc.collect()
        for path in env.locks():
            with open(path, "w") as probe:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    one_walk()
    assert all(cap is None for cap in at_the_end())
    assert bound() is None
    with env.pacer.bounded(0.3):
        caller = bound()
        one_walk()
        assert all(cap is caller for cap in at_the_end())
        assert bound() is caller
        # Shared, not added to: the caller's bound covers the whole walk.
        assert caller[0] == pytest.approx(
            0.3 - env.paused("discovery", "walk"))
        assert env.paused("discovery", "walk") > 0
