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
import pathlib
import sqlite3
import sys
import threading

import pytest

from conftest import load_script, redirect_paths
from tests._support_http import (PRESENCE_BACKSTOP_SECONDS,
                                 inert_startup_heap_freeze)
from _fts5_gate import requires_fts5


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


# --- criterion 2: `work` charges the WHOLE pass ----------------------------


class _FakeConn:
    """A conversations connection whose close() charges the shared clock."""

    def __init__(self, clock, cost):
        self._clock = clock
        self._cost = cost
        self.closed = False

    def close(self):
        self.closed = True
        self._clock.advance(self._cost)


def test_work_charges_open_both_syncs_prune_and_close(monkeypatch):
    """Each component charges a DISTINCT cost, so a missed one is identifiable
    from the total rather than merely making it 'too small'.

    Charges: open 1, claude 2, codex 4, prune 8, close 16 = 31.
    """
    dash = _dash()
    clock = _VirtualClock()
    charged = {}

    def _charge(name, cost, result=None):
        def _fn(*a, **k):
            charged[name] = cost
            clock.advance(cost)
            return result
        return _fn

    conn = _FakeConn(clock, 16.0)
    monkeypatch.setattr(
        dash, "open_conversations_db", _charge("open", 1.0, conn)
    )
    monkeypatch.setattr(
        dash, "sync_claude_conversations", _charge("claude", 2.0)
    )
    monkeypatch.setattr(
        dash, "sync_codex_conversations", _charge("codex", 4.0)
    )
    monkeypatch.setattr(
        dash, "_dashboard_maybe_prune_retention", _charge("prune", 8.0)
    )

    recorded = []
    remaining = [None]
    stop = _Stop(remaining)

    def run_iteration():
        remaining.pop()
        return dash._conversation_sync_pass()

    dash._conversation_sync_loop(
        stop=stop,
        interval=5.0,
        run_iteration=run_iteration,
        monotonic=clock.monotonic,
        thread_time_ns=lambda: 0,
        wait=lambda seconds: clock.advance(max(0.0, seconds)),
        record=lambda **kw: recorded.append(kw),
    )

    assert charged == {"open": 1.0, "claude": 2.0, "codex": 4.0, "prune": 8.0}
    assert conn.closed, "the pass must close the connection it opened"
    assert recorded[0]["duration_ns"] == int(31.0 * 1e9), (
        "work must charge open+claude+codex+prune+close = 1+2+4+8+16"
    )
    assert recorded[0]["status"] == "ok"
    assert recorded[0]["claude_mode"] == "full"
    assert recorded[0]["codex_mode"] == "full"


# --- criterion 3: the prune's placement ------------------------------------


def _install_pass_doubles(
    dash, monkeypatch, *, open_ok=True, sync_raises=None, counters=None
):
    counters = counters if counters is not None else {}
    counters.setdefault("opens", 0)
    counters.setdefault("prunes", 0)
    counters.setdefault("claude", 0)
    counters.setdefault("claude_rollup", 0)

    class _Conn:
        def close(self):
            pass

    def _open(*a, **k):
        counters["opens"] += 1
        if not open_ok:
            raise sqlite3.DatabaseError("unopenable store")
        return _Conn()

    def _claude(conn):
        counters["claude"] += 1
        if sync_raises is not None:
            raise sync_raises

    monkeypatch.setattr(dash, "open_conversations_db", _open)
    monkeypatch.setattr(dash, "sync_claude_conversations", _claude)
    monkeypatch.setattr(
        dash, "sync_claude_rollup",
        lambda conn: counters.__setitem__(
            "claude_rollup", counters["claude_rollup"] + 1))
    monkeypatch.setattr(dash, "sync_codex_conversations", lambda conn: None)
    monkeypatch.setattr(
        dash,
        "_dashboard_maybe_prune_retention",
        lambda: counters.__setitem__("prunes", counters["prunes"] + 1),
    )
    return counters


def test_a_pass_whose_sync_raises_still_prunes(monkeypatch, capsys):
    """Today the prune is the fourth statement inside the same `try` as both
    syncs, so a raising sync skips it. The documented contract is a throttled
    prune driven by this thread, not a prune conditional on a successful
    ingest."""
    dash = _dash()
    counters = _install_pass_doubles(
        dash, monkeypatch, sync_raises=sqlite3.DatabaseError("boom")
    )
    status = dash._conversation_sync_pass()
    assert counters["prunes"] == 1
    assert status == "store_unavailable"


def test_a_pass_whose_generic_sync_error_raises_still_prunes(monkeypatch):
    dash = _dash()
    counters = _install_pass_doubles(
        dash, monkeypatch, sync_raises=ValueError("malformed provider record")
    )
    status = dash._conversation_sync_pass()
    assert counters["prunes"] == 1
    assert status == "error"


def test_a_failed_open_is_not_retried_inside_the_same_pass(monkeypatch):
    """The prune opens its OWN conversations connection and only reaches its
    retention due/throttle check after that open. Pruning after a failed
    primary open would attempt a second open of the same unopenable store on
    every pass, forever, swallowing each failure — the duty bound would cap CPU
    share while doing nothing about the duplicated migration, recovery and I/O
    pressure.

    The invariant proved here is exactly "no SECOND open attempt after a failed
    open", not "at most one open attempt per pass": a pass that opens
    successfully opens the store twice by design, once for the syncs and once
    inside the prune. This test only ever counts one because
    `_install_pass_doubles` replaces the prune wholesale.
    """
    dash = _dash()
    counters = _install_pass_doubles(dash, monkeypatch, open_ok=False)
    status = dash._conversation_sync_pass()
    assert counters["prunes"] == 0
    assert counters["opens"] == 1, "a failed open was retried inside the pass"
    assert counters["claude"] == 0
    assert status == "store_unavailable"


def test_repeated_open_failure_is_never_retried_within_a_pass(monkeypatch):
    """Driven through the real loop, so the per-pass invariant is asserted over
    several consecutive failing passes rather than one. One open per failing
    pass and no prune, however many passes the loop runs."""
    dash = _dash()
    counters = _install_pass_doubles(dash, monkeypatch, open_ok=False)
    clock = _VirtualClock()
    remaining = [None, None, None]
    stop = _Stop(remaining)

    def run_iteration():
        remaining.pop()
        return dash._conversation_sync_pass()

    dash._conversation_sync_loop(
        stop=stop, interval=5.0, run_iteration=run_iteration,
        monotonic=clock.monotonic, thread_time_ns=lambda: 0,
        wait=lambda seconds: clock.advance(max(0.0, seconds)),
        record=lambda **kw: None,
    )
    assert counters["opens"] == 3
    assert counters["prunes"] == 0


def test_a_clean_pass_prunes_and_reports_ok(monkeypatch):
    dash = _dash()
    counters = _install_pass_doubles(dash, monkeypatch)
    assert dash._conversation_sync_pass() == "ok"
    assert counters["prunes"] == 1


def test_caught_up_frontier_skips_both_provider_syncs(monkeypatch):
    """The steady-state pass must not enter either O(files) provider walk."""
    dash = _dash()
    counters = _install_pass_doubles(dash, monkeypatch)

    class _Plan:
        mode = "caught_up"
        paths = frozenset()

    class _FrontierModule:
        @staticmethod
        def conversation_sync_certifiable(mode, stats, **_kwargs):
            return mode == "caught_up" and stats is None

    class _Frontier:
        def commit_provider(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr(
        dash,
        "_conversation_frontier_plans",
        lambda _conn: (
            _FrontierModule(), _Frontier(), object(),
            {
                "claude": ((), (), True),
                "codex": ((), (), True),
            },
            {"claude": _Plan(), "codex": _Plan()},
        ),
    )
    status = dash._conversation_sync_pass()
    assert status == "ok"
    assert status.modes == {"claude": "caught_up", "codex": "caught_up"}
    assert status.files == {"claude": 0, "codex": 0}
    assert counters["claude"] == 0
    # #1072 §4.12: the caught-up Claude tick still runs its rollup-only step.
    assert counters["claude_rollup"] == 1
    assert counters["prunes"] == 1


def test_caught_up_rollup_error_keeps_the_codex_leg(monkeypatch):
    """A `database is locked` from the caught-up Claude rollup step must not
    cost the whole tick: reaching the pass-level handler skipped the Codex
    leg and reported the store unavailable, so a busy conversations store
    starved Codex ingest. The rollup step's durable keys retry it next
    tick."""
    dash = _dash()
    counters = _install_pass_doubles(dash, monkeypatch)
    counters["codex"] = 0

    def locked(_conn):
        raise sqlite3.OperationalError("database is locked")

    def codex(_conn, **_kwargs):
        counters["codex"] += 1

    monkeypatch.setattr(dash, "sync_claude_rollup", locked)
    monkeypatch.setattr(dash, "sync_codex_conversations", codex)

    class _Plan:
        def __init__(self, mode):
            self.mode, self.paths, self.reason = mode, frozenset(), ""

    class _FrontierModule:
        @staticmethod
        def conversation_sync_certifiable(mode, stats, **_kwargs):
            return False

    monkeypatch.setattr(
        dash,
        "_conversation_frontier_plans",
        lambda _conn: (
            _FrontierModule(), object(), object(),
            {"claude": ((), (), True), "codex": ((), (), True)},
            {"claude": _Plan("caught_up"), "codex": _Plan("full")},
        ),
    )
    status = dash._conversation_sync_pass()
    assert status == "ok"
    assert counters["codex"] == 1


def test_targeted_frontier_passes_only_ticketed_paths(monkeypatch):
    dash = _dash()
    counters = {"prunes": 0}

    class _Conn:
        def close(self):
            pass

    class _Plan:
        def __init__(self, provider):
            self.mode = "targeted"
            self.paths = frozenset({f"/{provider}.jsonl"})

    class _Stats:
        lock_contended = False
        files_failed = 0
        files_deferred_torn = 0
        deferred_reason = None
        prune_refused = False
        budget_exhausted = False
        maintenance_failed = False

    class _FrontierModule:
        @staticmethod
        def conversation_sync_certifiable(_mode, _stats, **_kwargs):
            return True

    committed = []

    class _Frontier:
        def commit_provider(self, plan, *_args, **_kwargs):
            committed.append((plan.mode, plan.paths))

    seen = {}
    bounds = {}
    pacer = dash._lib_cpu_pacer

    def _claude(_conn, **kwargs):
        seen["claude"] = kwargs
        bounds["claude"] = pacer.PACER._cap_left()
        return _Stats()

    def _codex(_conn, **kwargs):
        seen["codex"] = kwargs
        bounds["codex"] = pacer.PACER._cap_left()
        return _Stats()

    monkeypatch.setattr(dash, "open_conversations_db", lambda: _Conn())
    monkeypatch.setattr(dash, "sync_claude_conversations", _claude)
    monkeypatch.setattr(dash, "sync_codex_conversations", _codex)
    monkeypatch.setattr(
        dash, "_dashboard_maybe_prune_retention",
        lambda: counters.__setitem__("prunes", counters["prunes"] + 1),
    )
    monkeypatch.setattr(
        dash,
        "_conversation_frontier_plans",
        lambda _conn: (
            _FrontierModule(), _Frontier(), object(),
            {
                "claude": ((), (), True),
                "codex": ((), (), True),
            },
            {"claude": _Plan("claude"), "codex": _Plan("codex")},
        ),
    )

    assert dash._conversation_sync_pass() == "ok"
    assert seen["claude"]["only_paths"] == {"/claude.jsonl"}
    assert seen["codex"]["only_paths"] == {"/codex.jsonl"}
    assert len(committed) == 2
    # #862 Task B: a planned provider sync, like the frontier-less pass
    # (`test_each_provider_sync_runs_inside_the_locked_pause_bound`), runs
    # inside the 0.5 s locked-pause bound its checkpoints share.
    assert bounds == {"claude": pacer.LOCKED_PAUSE_BUDGET_SECONDS,
                      "codex": pacer.LOCKED_PAUSE_BUDGET_SECONDS}
    assert counters["prunes"] == 1


def test_same_size_replacement_plan_rebuilds_only_affected_provider(monkeypatch):
    """A source-replacement full plan must replay from zero, not size-skip."""
    dash = _dash()

    class _Conn:
        def close(self):
            pass

    class _Plan:
        paths = frozenset()
        marker_end = 0

        def __init__(self, provider, *, reason):
            self.provider = provider
            self.mode = "full"
            self.reason = reason

    class _Stats:
        files_total = 1
        files_processed = 1
        files_skipped_unchanged = 0
        lock_contended = False
        files_failed = 0
        files_deferred_torn = 0
        deferred_reason = None
        prune_refused = False
        budget_exhausted = False
        maintenance_failed = False

    class _FrontierModule:
        @staticmethod
        def conversation_sync_certifiable(_mode, _stats, **_kwargs):
            return True

    class _Frontier:
        def seed_provider(self, *_args, **_kwargs):
            pass

    seen = {}

    def _sync(provider):
        def _run(_conn, **kwargs):
            seen[provider] = kwargs
            return _Stats()
        return _run

    monkeypatch.setattr(dash, "open_conversations_db", lambda: _Conn())
    monkeypatch.setattr(dash, "sync_claude_conversations", _sync("claude"))
    monkeypatch.setattr(dash, "sync_codex_conversations", _sync("codex"))
    monkeypatch.setattr(dash, "_dashboard_maybe_prune_retention", lambda: None)
    monkeypatch.setattr(
        dash,
        "_conversation_frontier_plans",
        lambda _conn: (
            _FrontierModule(), _Frontier(), object(),
            {"claude": ((), (), True), "codex": ((), (), True)},
            {
                "claude": _Plan("claude", reason="source_replaced"),
                "codex": _Plan("codex", reason="unseeded"),
            },
        ),
    )

    assert dash._conversation_sync_pass() == "ok"
    assert seen["claude"] == {"rebuild": True}
    assert seen["codex"] == {}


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


def test_production_thread_target_is_the_extracted_loop(monkeypatch, tmp_path):
    """Guards the exact vacuity this extraction invites: a green virtual-clock
    suite over a module-level function `cmd_dashboard` does not call.

    Runs the REAL `cmd_dashboard` up to the HTTP bind — the conversation thread
    is started before it — and asserts the thread's target reached
    `_conversation_sync_loop` with a callable pass and a real recorder.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)   # preserve-item 3
    dash = _dash()
    stats = importlib.import_module("_lib_tick_stats")

    seen = {}
    called = threading.Event()

    def spy(**kw):
        seen.update(kw)
        called.set()
        return None

    monkeypatch.setattr(dash, "_conversation_sync_loop", spy)

    # Neutralize the other background threads so nothing else runs or reaches
    # the network; the conversations thread is the one under test.
    monkeypatch.setattr(dash, "_DashboardUpdateCheckThread", _NoopThread)
    monkeypatch.setitem(ns, "_TuiSyncThread", _NoopSyncThread)
    inert_startup_heap_freeze(monkeypatch, dash)

    servers = []
    real_server_cls = dash._QuietThreadingHTTPServer

    class _RecordingServer(real_server_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append(self)

    monkeypatch.setattr(dash, "_QuietThreadingHTTPServer", _RecordingServer)

    def stop_after_conversation_thread_starts(*_args):
        assert called.wait(timeout=PRESENCE_BACKSTOP_SECONDS), (
            "cmd_dashboard never called _conversation_sync_loop"
        )

    # Let cmd_dashboard enter its real shutdown path after the target is
    # observed. Raising during server construction used to bypass that cleanup
    # and leave daemon threads alive past monkeypatch teardown, where they could
    # write through the restored production paths.
    monkeypatch.setattr(
        dash, "_dashboard_wait_for_signal", stop_after_conversation_thread_starts
    )

    args = argparse.Namespace(host="127.0.0.1", port=0, no_browser=True,
                              no_sync=False, sync_interval=1000, tz=None)
    assert dash.cmd_dashboard(args) == 0
    for server in servers:
        server.server_close()
    assert called.is_set()
    assert callable(seen["run_iteration"])
    assert seen["record"] is stats.record_conversation_pass, (
        "production must pass the real recorder, not None"
    )
    assert seen["interval"] >= 5.0
    assert seen["stop"] is not None
    # #1094 D6: production runs the automatic FTS verification step.
    assert isinstance(seen["fts_step"], dash._ConversationFtsStep)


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


class _D5Stats:
    """A provider result with only the fields the census and residual read."""

    def __init__(self, **fields):
        self.files_total = 1
        self.files_processed = 1
        self.files_skipped_unchanged = 0
        self.__dict__.update(fields)


@pytest.mark.parametrize("worker", [False, True])
def test_a_pass_with_a_worker_in_progress_is_not_census_complete(
        monkeypatch, worker):
    """Detects: a pair of equal passes bracketing a detached Codex worker that
    is still doing startup work (requested, between stages or running)
    settling the hold."""
    dash = _dash()
    _install_pass_doubles(dash, monkeypatch)
    monkeypatch.setattr(dash, "_conversation_frontier_plans", lambda _c: None)
    monkeypatch.setattr(dash, "sync_claude_conversations",
                        lambda _c, **_k: _D5Stats(failed_paths={"/bad"},
                                                  files_failed=1))
    monkeypatch.setattr(dash, "sync_codex_conversations",
                        lambda _c, **_k: _D5Stats())
    lifecycle = importlib.import_module("_lib_codex_worker_lifecycle")
    monkeypatch.setattr(
        lifecycle, "in_progress",
        lambda _app, command, **_k: worker and command == "_codex-prune-drain")
    status = dash._conversation_sync_pass()
    assert status == "ok"
    drain = status.drain
    assert drain["census_complete"] is (not worker)
    assert drain["certifiable"] is False
    assert dict(drain["providers"]["claude"]["residual"]) == {
        "failed_paths": ("/bad",)}
    assert drain["providers"]["codex"]["mode"] == "full"


@pytest.mark.parametrize("failure,status,name", [
    ("sync", "error", "RuntimeError"),
    ("open", "store_unavailable", "DatabaseError"),
])
def test_an_erroring_pass_carries_its_status_and_never_certifies(
        monkeypatch, failure, status, name):
    """Detects: an error that repeats on every pass holding writeIo's
    admission for the dashboard's whole life (its census never complete), or
    an error pass releasing as drained."""
    dash = _dash()
    _install_pass_doubles(dash, monkeypatch, open_ok=failure != "open",
                          sync_raises=RuntimeError("injected"))
    monkeypatch.setattr(dash, "_conversation_frontier_plans", lambda _c: None)
    lifecycle = importlib.import_module("_lib_codex_worker_lifecycle")
    monkeypatch.setattr(lifecycle, "any_in_progress", lambda *_a, **_k: False)
    result = dash._conversation_sync_pass()
    assert result == status
    drain = result.drain
    # A failed open is inconclusive (it may have committed migration work
    # first, #939 R10-01), so only a pass that opened can be census-complete.
    assert drain["census_complete"] is (failure != "open")
    assert drain["certifiable"] is False
    assert set(drain["providers"]) == {"pass"}
    assert drain["providers"]["pass"]["mode"] == "full"
    assert dict(drain["providers"]["pass"]["residual"]) == {
        "status": status, "exception": name}
    monkeypatch.setattr(lifecycle, "any_in_progress", lambda *_a, **_k: True)
    assert dash._conversation_sync_pass().drain["census_complete"] is False


def _loop_over(dash, monkeypatch, outcomes, changed=None):
    """Run the real loop over real passes, each failing or succeeding as
    ``outcomes`` says (an ``error`` pass first changing as many rows on its
    connection as ``changed`` lists), with a placed hold and a
    census-complete accounting tick; return the hold's ``releasedBy`` and the
    passes that ran."""
    wio = dash._lib_write_io
    monkeypatch.setattr(wio, "_STATE", wio._STATE)   # restored at teardown
    wio.reset_for_tests(counter=wio.ProcessWriteCounter(
        platform="darwin", darwin_reader=lambda _pid=None: 0))
    wio.hold_admission()
    wio.observe_accounting_tick(ended_ns=0, census_complete=True,
                                residuals={"claude": (), "codex": ()})
    remaining = list(outcomes)
    rows = list(changed or ())
    ran = []

    def claude(conn, **_k):
        outcome = remaining.pop(0)
        ran.append(outcome)
        if outcome == "error":
            conn.total_changes = (getattr(conn, "total_changes", 0)
                                  + (rows.pop(0) if rows else 0))
            raise RuntimeError("injected")
        return _D5Stats(failed_paths={"/bad"}, files_failed=1)

    _install_pass_doubles(dash, monkeypatch)
    monkeypatch.setattr(dash, "_conversation_frontier_plans", lambda _c: None)
    monkeypatch.setattr(dash, "sync_claude_conversations", claude)
    monkeypatch.setattr(dash, "sync_codex_conversations",
                        lambda _c, **_k: _D5Stats())
    lifecycle = importlib.import_module("_lib_codex_worker_lifecycle")
    monkeypatch.setattr(lifecycle, "any_in_progress", lambda *_a, **_k: False)
    clock = _VirtualClock()
    clock.advance(1.0)

    def run_iteration():
        clock.advance(1.0)
        return dash._conversation_sync_pass()

    released = []
    real_release = wio.release_admission
    monkeypatch.setattr(wio, "release_admission",
                        lambda reason: released.append(reason)
                        or real_release(reason))
    dash._conversation_sync_loop(
        stop=_Stop(remaining), interval=5.0, run_iteration=run_iteration,
        monotonic=clock.monotonic, thread_time_ns=lambda: 0,
        wait=lambda seconds: clock.advance(max(0.0, seconds)),
        record=lambda **kw: None)
    payload = wio.write_io_payload()["coldStartup"]
    return payload["releasedBy"], released, ran


@pytest.mark.parametrize("changed, expected", [
    ([0, 0], "settled"),
    # A failing pass can commit work before the exception propagates (D1's
    # prepared prefix, a Codex publication unit): two such failures of one
    # class are catch-up that may still advance, never a settle (#939 R7-01,
    # R8-01), however their cursors add up.
    ([3, 3], "loopExit"),
    ([3, 0], "loopExit"),
])
def test_two_identical_error_passes_settle_only_without_changed_rows(
        monkeypatch, changed, expected):
    """Detects: a dashboard whose conversation pass fails the same way every
    pass never judging its writes (a permanent hold), and a failure that
    changed rows before raising anchoring a release mid-catch-up."""
    dash = _dash()
    released_by, released, ran = _loop_over(dash, monkeypatch,
                                            ["error", "error"], changed)
    assert ran == ["error", "error"]
    assert released_by == expected
    assert released[0] == expected


_ROW = ("INSERT INTO conversation_source_files (path, size_bytes, mtime_ns,"
        " last_byte_offset, last_ingested_at) VALUES (?,?,?,?,?)")


@pytest.mark.parametrize("work, changed", [
    ("none", False),
    ("pass", True),
    # The store open runs migrations, imports and replays on the pass's own
    # connection, and a resumable migration commits its chunks before it can
    # fail (#939 R9-01).
    ("open", True),
    ("open-then-fail", True),
    # With no connection to ask, a failed open is inconclusive (R10-01).
    ("open-fails", True),
])
def test_a_real_failing_pass_counts_every_row_it_changed(
        monkeypatch, tmp_path, work, changed):
    """Detects: a steady store's open read as progress (a stable failure that
    never settles), or work committed by the pass, by its store open, or by
    an open that then failed, read as no progress."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    dash = _dash()
    cache = importlib.import_module("_cctally_cache")
    cache.open_conversations_db().close()        # the store exists, steady
    lifecycle = importlib.import_module("_lib_codex_worker_lifecycle")
    monkeypatch.setattr(lifecycle, "any_in_progress", lambda *_a, **_k: False)
    monkeypatch.setattr(dash, "_dashboard_maybe_prune_retention", lambda: None)
    seen = []
    real_open = dash.open_conversations_db

    def opening(*a, **k):
        conn = real_open(*a, **k)
        if work in ("open", "open-then-fail"):
            conn.execute(_ROW, (f"/o/{len(seen)}.jsonl", 10, 1, 10, "t"))
            conn.commit()
        if work in ("open-then-fail", "open-fails"):
            conn.close()
            seen.append(1)
            raise sqlite3.OperationalError("database is locked")
        return conn

    def failing(conn, **_k):
        if work == "pass":
            conn.execute(_ROW, (f"/p/{len(seen)}.jsonl", 10, 1, 10, "t"))
            conn.commit()
        seen.append(1)
        raise RuntimeError("injected")

    monkeypatch.setattr(dash, "open_conversations_db", opening)
    monkeypatch.setattr(dash, "sync_claude_conversations", failing)
    monkeypatch.setattr(dash, "sync_codex_conversations", failing)
    for _ in range(2):
        result = dash._conversation_sync_pass()
        assert result == ("store_unavailable"
                          if work in ("open-then-fail", "open-fails")
                          else "error")
        assert result.drain["census_complete"] is (not changed)


def test_an_error_pass_then_an_ok_pass_does_not_settle(monkeypatch):
    """Detects: an ok pass after an error pass read as the same residual (a
    release across the error's recovery)."""
    dash = _dash()
    released_by, released, _ran = _loop_over(dash, monkeypatch,
                                             ["ok", "error", "ok"])
    assert released == ["loopExit"]
    assert released_by == "loopExit"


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


@pytest.mark.parametrize("no_sync", [False, True])
def test_cmd_dashboard_places_the_hold_before_the_main_sync_thread(
        monkeypatch, tmp_path, no_sync):
    """Detects: a hold placed after the main sync thread already published a
    non-cold snapshot (admitting warm too early), or a hold under --no-sync
    that nothing would ever release."""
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
    monkeypatch.setattr(dash, "_dashboard_wait_for_signal", lambda *_a: None)
    args = argparse.Namespace(host="127.0.0.1", port=0, no_browser=True,
                              no_sync=no_sync, sync_interval=1000, tz=None)
    assert dash.cmd_dashboard(args) == 0
    for server in servers:
        server.server_close()
    assert events == ([] if no_sync else ["hold", "sync_start"])


# --- #1094 D6: the automatic FTS verification step on the conversation thread


class _FtsRun:
    """A scripted verification step: each call charges ``cost`` seconds of the
    virtual clock and returns the next outcome; it records which write-I/O
    intervals were open while it ran and whether the startup hold was held."""

    def __init__(self, clock, outcomes, *, cost=100.0, on_run=None):
        self.clock = clock
        self.outcomes = list(outcomes)
        self.cost = cost
        self.on_run = on_run
        self.calls = []

    def __call__(self):
        wio = importlib.import_module("_lib_write_io")
        self.calls.append({
            "at": self.clock.now,
            "open_kinds": [kind for kind, _ in _OPEN_INTERVALS],
            "held": wio.admission_held(),
        })
        self.clock.advance(self.cost)
        outcome = self.outcomes.pop(0)
        if self.on_run is not None:
            self.on_run(outcome)
        return type("R", (), {"outcome": outcome})()


_OPEN_INTERVALS = []


def _track_intervals(dash, monkeypatch):
    """Record the kind of every write-I/O interval open at a moment."""
    wio = dash._lib_write_io
    real_begin, real_end = wio.begin_interval, wio.end_interval

    def begin(kind):
        interval = real_begin(kind)
        _OPEN_INTERVALS.append((kind, interval))
        return interval

    def end(interval):
        _OPEN_INTERVALS[:] = [entry for entry in _OPEN_INTERVALS
                              if entry[1] is not interval]
        return real_end(interval)

    _OPEN_INTERVALS.clear()
    monkeypatch.setattr(wio, "begin_interval", begin)
    monkeypatch.setattr(wio, "end_interval", end)


def _fts_loop(dash, *, clock, passes, step, interval=5.0, work=1.0,
              record=None):
    """Run the real loop over scripted pass statuses with ``step`` as its FTS
    verification step; return each pass's start time."""
    starts = []
    remaining = list(passes)

    def run_iteration():
        starts.append(clock.now)
        clock.advance(work)
        status = remaining.pop(0)
        return status() if callable(status) else status

    dash._conversation_sync_loop(
        stop=_Stop(remaining), interval=interval, run_iteration=run_iteration,
        monotonic=clock.monotonic, thread_time_ns=lambda: 0,
        wait=lambda seconds: clock.advance(max(0.0, seconds)),
        record=record if record is not None else (lambda **kw: None),
        fts_step=step)
    return starts


def _status(dash, *, changed, eligible, drain=None):
    return dash._ConversationPassStatus("ok", drain=drain,
                                        changed_rows=changed,
                                        fts_eligible=eligible)


def test_an_idle_pass_runs_the_fts_step_outside_the_pass_and_its_work(
        monkeypatch):
    """Detects (#1094 D6): the verification's writes counted as a conversation
    pass's (it must run in its own maintenance interval), its seconds charged
    to the scheduler's `work` (ingest then waits twice the maintenance), or
    the next pass scheduled from the pass's end instead of the step's."""
    dash = _dash()
    _track_intervals(dash, monkeypatch)
    clock = _VirtualClock()
    run = _FtsRun(clock, ["verified"], cost=100.0)
    step = dash._ConversationFtsStep(run=run)
    recorded = []
    starts = _fts_loop(
        dash, clock=clock, step=step, record=lambda **kw: recorded.append(kw),
        passes=[_status(dash, changed=True, eligible=True),
                _status(dash, changed=False, eligible=True),
                _status(dash, changed=False, eligible=False)])
    # The changed pass does not run it; the idle one does, once.
    assert len(run.calls) == 1
    call = run.calls[0]
    assert call["open_kinds"] == ["maintenance"]
    assert call["at"] == starts[1] + 1.0           # after the idle pass ended
    # `work` is the pass alone, and the next pass starts one interval after
    # the step's end.
    assert [r["duration_ns"] for r in recorded] == [int(1e9)] * 3
    assert starts[2] == call["at"] + 100.0 + 5.0
    # Without a step the cadence is unchanged: work + interval.
    assert starts[1] - starts[0] == 1.0 + 5.0


@pytest.mark.parametrize("first_outcome", ["verified", "busy"])
def test_the_startup_hold_waits_for_the_fts_step_outcome(monkeypatch,
                                                         first_outcome):
    """Detects (#1094 D6): a catch-up pass followed by an idle pass that
    repairs releasing writeIo's startup hold before the repair, so the
    repair's writes land in the warm window; and a `busy` step (nothing done)
    counted as the step settling."""
    dash = _dash()
    wio = dash._lib_write_io
    monkeypatch.setattr(wio, "_STATE", wio._STATE)   # restored at teardown
    wio.reset_for_tests(counter=wio.ProcessWriteCounter(
        platform="darwin", darwin_reader=lambda _pid=None: 0))
    wio.hold_admission()
    wio.observe_accounting_tick(ended_ns=0, census_complete=True,
                                residuals={"claude": (), "codex": ()})
    clock = _VirtualClock()
    clock.advance(1.0)
    released = []
    real_release = wio.release_admission
    monkeypatch.setattr(wio, "release_admission",
                        lambda reason: released.append((reason, clock.now))
                        or real_release(reason))
    drain = {"census_complete": True, "certifiable": True,
             "providers": {"pass": {"mode": "full", "residual": ()}},
             "deferrals": None, "facts": {}}
    verified = {"done": False}
    outcomes = ([first_outcome, "verified"] if first_outcome == "busy"
                else ["verified"])
    run = _FtsRun(clock, outcomes,
                  on_run=lambda outcome: verified.update(
                      done=outcome == "verified"))
    step = dash._ConversationFtsStep(run=run)

    def idle():
        return _status(dash, changed=False, eligible=not verified["done"],
                       drain=dict(drain))

    passes = [_status(dash, changed=True, eligible=True, drain=dict(drain))]
    # A `busy` step waits out its retry backoff (passes ~6 s apart).
    passes += [idle] * (len(outcomes) + 1
                        + (60 if first_outcome == "busy" else 0))
    _fts_loop(dash, clock=clock, passes=passes, step=step)
    assert len(run.calls) == len(outcomes)
    assert all(call["held"] for call in run.calls), run.calls
    assert [reason for reason, _at in released] == ["drained", "loopExit"]
    assert released[0][1] > run.calls[-1]["at"]
    assert wio.write_io_payload()["coldStartup"]["releasedBy"] == "drained"


def test_passes_that_always_change_rows_reach_the_fts_step_in_an_hour(
        monkeypatch):
    """Detects (#1094 D6): a dashboard that ingests on every pass postponing
    the verification forever, and with it the startup hold."""
    dash = _dash()
    wio = dash._lib_write_io
    monkeypatch.setattr(wio, "_STATE", wio._STATE)   # restored at teardown
    wio.reset_for_tests(counter=wio.ProcessWriteCounter(
        platform="darwin", darwin_reader=lambda _pid=None: 0))
    wio.hold_admission()
    wio.observe_accounting_tick(ended_ns=0, census_complete=True,
                                residuals={"claude": (), "codex": ()})
    clock = _VirtualClock()
    clock.advance(1.0)
    released = []
    real_release = wio.release_admission
    monkeypatch.setattr(wio, "release_admission",
                        lambda reason: released.append((reason, clock.now))
                        or real_release(reason))
    verified = {"done": False}
    run = _FtsRun(clock, ["verified"], cost=30.0,
                  on_run=lambda outcome: verified.update(done=True))
    step = dash._ConversationFtsStep(run=run)
    # A residual that never changes: without the step this settles at once.
    residual = wio.conversation_residual(type("S", (), {
        "failed_paths": {"/bad"}, "files_failed": 1})())

    def changing():
        return _status(dash, changed=True, eligible=not verified["done"],
                       drain={"census_complete": True, "certifiable": False,
                              "providers": {"claude": {
                                  "mode": "full", "residual": residual}},
                              "deferrals": None, "facts": {}})

    starts = _fts_loop(dash, clock=clock, passes=[changing] * 700, step=step)
    assert len(run.calls) == 1
    reached = run.calls[0]["at"]
    first_end = starts[0] + 1.0
    assert reached - first_end >= 3600.0
    assert reached - first_end <= 3600.0 + 2 * 6.0   # the next ok pass
    assert run.calls[0]["held"] is True
    assert released[0][0] == "settled"
    assert released[0][1] > reached


def test_a_failing_fts_step_is_logged_and_never_stops_ingest(monkeypatch,
                                                            capsys):
    """Detects (#1094 D6): an exception in the verification (the store cannot
    be opened) ending transcript ingest, or holding writeIo's startup hold
    for the dashboard's life by never counting as the step's outcome; and the
    production step not calling the kernel in automatic mode with a notice
    sink."""
    dash = _dash()
    fts = importlib.import_module("_lib_conversation_fts_integrity")
    calls = []

    def broken(**kw):
        calls.append(kw)
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(fts, "verify_conversation_fts", broken)
    step = dash._ConversationFtsStep()
    assert step.pending(True) is True
    clock = _VirtualClock()
    starts = _fts_loop(
        dash, clock=clock, step=step,
        passes=[_status(dash, changed=False, eligible=True)] * 3)
    assert len(starts) == 3
    # Still eligible, but a raised step backs off for an hour: one attempt
    # (and one logged line), not one per idle pass.
    assert len(calls) == 1
    assert all(kw["mode"] == "automatic" and callable(kw["notice"])
               for kw in calls)
    assert step.pending(True) is False
    assert "file is not a database" in capsys.readouterr().err


class _RaisingRun:
    """A step that raises on every call, charging ``cost`` seconds."""

    def __init__(self, clock, *, cost=1.0):
        self.clock = clock
        self.cost = cost
        self.calls = []

    def __call__(self):
        self.calls.append({"at": self.clock.now})
        self.clock.advance(self.cost)
        raise sqlite3.OperationalError("disk I/O error")


@pytest.mark.parametrize("outcome, backoff", [
    ("busy", 300.0), ("deferred", 900.0), ("skipped", 900.0),
    ("raised", 3600.0), ("unavailable", None)])
def test_the_fts_step_backs_off_after_an_outcome_that_records_no_attempt(
        monkeypatch, capsys, outcome, backoff):
    """Detects (#1094 F5): an outcome that commits no `lastAttemptAt` (lock
    contention, a pending rebuild, an exception) leaving the store eligible,
    so every idle pass reopens a writer connection and retries (and a raising
    step logs a line every few seconds); and an FTS5-less build retrying at
    all."""
    dash = _dash()
    clock = _VirtualClock()
    if outcome == "raised":
        run = _RaisingRun(clock)
    else:
        run = _FtsRun(clock, [outcome] * 50, cost=1.0)
    step = dash._ConversationFtsStep(run=run)
    span = 4000.0 if backoff is None else backoff * 2.5
    passes = [_status(dash, changed=False, eligible=True)] * int(span / 6.0)
    _fts_loop(dash, clock=clock, passes=passes, step=step)
    times = [call["at"] for call in run.calls]
    if backoff is None:
        assert len(times) == 1, times
        return
    assert len(times) >= 2, times
    for earlier, later in zip(times, times[1:]):
        # Measured from the step's end (cost 1 s).
        assert later - (earlier + 1.0) >= backoff, times
        assert later - (earlier + 1.0) <= backoff + 2 * 6.0, times
    if outcome == "raised":
        failures = [line for line in capsys.readouterr().err.splitlines()
                    if "disk I/O error" in line]
        assert len(failures) == len(times)


@pytest.mark.parametrize("outcome, backoff", [("busy", 300.0),
                                              ("raised", 3600.0)])
def test_a_backoff_counts_toward_the_postponement_bound(monkeypatch, outcome,
                                                        backoff):
    """Detects (review C3): each backoff restarting the 60-minute
    postponement clock, so under passes that always change rows an initial
    `busy` delays the next attempt to about 65 minutes and an exception to
    about two hours, instead of the first pass after both the retry deadline
    and 60 minutes from first eligibility."""
    dash = _dash()
    clock = _VirtualClock()
    if outcome == "raised":
        run = _RaisingRun(clock)
    else:
        run = _FtsRun(clock, [outcome] * 50, cost=1.0)
    step = dash._ConversationFtsStep(run=run)
    passes = ([_status(dash, changed=False, eligible=True)]
              + [_status(dash, changed=True, eligible=True)] * 1500)
    starts = _fts_loop(dash, clock=clock, passes=passes, step=step)
    times = [call["at"] for call in run.calls]
    assert len(times) >= 2, times
    first_eligible = starts[0]
    due = max(times[0] + 1.0 + backoff,
              first_eligible + dash._ConversationFtsStep.POSTPONE_SECONDS)
    assert due <= times[1] <= due + 2 * 6.0, (times, due)


def test_a_step_that_stays_busy_stops_holding_admission_after_an_hour(
        monkeypatch):
    """Detects (#1094 F5): another process holding the conversation locks
    for the dashboard's life keeping writeIo's startup hold placed forever,
    because a `busy` step never counts as settled."""
    dash = _dash()
    wio = dash._lib_write_io
    monkeypatch.setattr(wio, "_STATE", wio._STATE)   # restored at teardown
    wio.reset_for_tests(counter=wio.ProcessWriteCounter(
        platform="darwin", darwin_reader=lambda _pid=None: 0))
    wio.hold_admission()
    wio.observe_accounting_tick(ended_ns=0, census_complete=True,
                                residuals={"claude": (), "codex": ()})
    clock = _VirtualClock()
    clock.advance(1.0)
    released = []
    real_release = wio.release_admission
    monkeypatch.setattr(wio, "release_admission",
                        lambda reason: released.append((reason, clock.now))
                        or real_release(reason))
    drain = {"census_complete": True, "certifiable": True,
             "providers": {"pass": {"mode": "full", "residual": ()}},
             "deferrals": None, "facts": {}}
    run = _FtsRun(clock, ["busy"] * 100, cost=1.0)
    step = dash._ConversationFtsStep(run=run)
    passes = [_status(dash, changed=False, eligible=True, drain=dict(drain))
              for _ in range(800)]
    starts = _fts_loop(dash, clock=clock, passes=passes, step=step)
    assert len(run.calls) >= 2
    first_eligible = starts[0]
    reason, at = released[0]
    assert reason == "drained"
    assert at - first_eligible >= dash._ConversationFtsStep.POSTPONE_SECONDS
    assert at - first_eligible <= (dash._ConversationFtsStep.POSTPONE_SECONDS
                                   + 2 * 7.0)


def test_the_fts_steps_writes_are_excluded_from_steady_writes(monkeypatch):
    """Detects (#1094 F1): a multi-gigabyte index rebuild in a running
    dashboard counted as steady writes (the budget verdict turns `over` and
    Doctor warns about the dashboard's disk writes), or counted as an
    expired-transcript deletion in writeIo's deletion figures; and (review
    C2) the publications evaluated WHILE a long rebuild is still running
    counting its bytes and advancing the excess-write hysteresis, because
    the exclusion existed only once the step had ended."""
    dash = _dash()
    wio = dash._lib_write_io
    budget = importlib.import_module("_lib_write_budget")
    monkeypatch.setattr(wio, "_STATE", wio._STATE)   # restored at teardown
    written = {"bytes": 0}
    now = {"ns": 1000 * 10 ** 9}
    wio.reset_for_tests(
        counter=wio.ProcessWriteCounter(
            platform="darwin",
            darwin_reader=lambda _pid=None: written["bytes"]),
        clock_ns=lambda: now["ns"], wall_s=lambda: 1_700_000_000)

    def advance(seconds, nbytes):
        now["ns"] += int(seconds * 10 ** 9)
        written["bytes"] += nbytes

    during = []

    def rebuild():
        # A ten-minute rebuild writing 200 MiB every 5 s, while the
        # publication thread keeps evaluating the window.
        for _ in range(120):
            advance(5.0, 200 * 1024 * 1024)
            wio.note_publication(cold=False)
            stat, hysteresis = wio.evaluate()
            during.append((stat, hysteresis))
        return type("R", (), {"outcome": "verified"})()

    step = dash._ConversationFtsStep(run=rebuild)
    wio.note_publication(cold=False)
    # 400 s of ordinary writes (a full window), the step, then 250 s more:
    # the last window still overlaps 50 s of the step.
    for i in range(130):
        advance(5.0, 1024 * 1024)
        if i == 130 - 1 - 50:
            assert step.run() == "verified"
        wio.note_publication(cold=False)
    for stat, hysteresis in during:
        # Its bytes are never steady writes: the window either excludes them
        # or (excluded time over the limit) yields no verdict.
        assert (stat.status != "qualified"
                or stat.bytes_written < 1024 ** 3), stat
        assert hysteresis == budget.HysteresisState(), hysteresis
    assert any(stat.status == "qualified" for stat, _h in during[:5]), during
    assert any(stat.reasons == ("excluded_time_over_limit",)
               for stat, _h in during), during
    stat, _ = wio.evaluate()
    assert stat.status == "qualified", stat
    assert stat.bytes_written < 1024 ** 3, stat
    payload = wio.write_io_payload()
    assert payload["excludedDeletions"]["operations"] == 0
    assert payload["excludedIndexMaintenance"]["operations"] == 1
    assert payload["excludedIndexMaintenance"]["bytes"] >= 1024 ** 3
    assert payload["budget"]["verdict"] != "over"


@requires_fts5
def test_an_ok_pass_reports_changed_rows_and_fts_eligibility(monkeypatch,
                                                            tmp_path):
    """Detects (#1094 D6): a pass that never reports whether it changed rows
    or whether the store awaits verification, so the step never runs (or the
    hold never waits for it)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    dash = _dash()
    cache = importlib.import_module("_cctally_cache")
    cache.open_conversations_db().close()        # the store exists, steady
    lifecycle = importlib.import_module("_lib_codex_worker_lifecycle")
    monkeypatch.setattr(lifecycle, "any_in_progress", lambda *_a, **_k: False)
    monkeypatch.setattr(dash, "_dashboard_maybe_prune_retention", lambda: None)
    monkeypatch.setattr(dash, "_conversation_frontier_plans", lambda _c: None)
    monkeypatch.setattr(dash, "sync_claude_conversations",
                        lambda _c, **_k: None)
    monkeypatch.setattr(dash, "sync_codex_conversations",
                        lambda _c, **_k: None)
    status = dash._conversation_sync_pass()
    assert status == "ok"
    assert status.changed_rows is False
    assert status.fts_eligible is True            # a new store is unverified
    fts = importlib.import_module("_lib_conversation_fts_integrity")
    assert fts.verify_conversation_fts(
        mode="force", free_bytes=lambda _p: 1 << 50).outcome == "verified"
    status = dash._conversation_sync_pass()
    assert status.changed_rows is False
    assert status.fts_eligible is False


# --- #1072 T8: rollup work reaches a pass without a transcript change --------
# The Claude plan is `caught_up` whenever no transcript changed, so an
# accounting-only change (a late finalization) and the durable rollup keys must
# be scheduled by the worker itself: the rollup-only step on caught-up ticks,
# and a full plan (no certificate) while a traversal cursor or pending set
# exists. Real stores, real `sync_claude_*` functions; only the frontier plans
# and the Codex/retention legs are stand-ins.

import json as _json

_CURSOR_KEY = "conversation_sessions_rederive_cursor"


def _jsonl(uuid, msg_id, session_id, ts, *, out=5, assistant=True):
    if not assistant:
        return _json.dumps({
            "type": "user", "uuid": uuid, "sessionId": session_id,
            "timestamp": ts, "message": {"role": "user", "content": "hi"},
        }) + "\n"
    return _json.dumps({
        "type": "assistant", "uuid": uuid, "sessionId": session_id,
        "requestId": "r-" + msg_id, "timestamp": ts,
        "message": {
            "role": "assistant", "id": msg_id, "model": "claude-opus-4-7",
            "content": [{"type": "text", "text": "x"}],
            "usage": {"input_tokens": 10, "output_tokens": out,
                      "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0},
        },
    }) + "\n"


@pytest.fixture
def real_worker(tmp_path, monkeypatch):
    from conftest import rollup_fresh_mismatches
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    dash = importlib.import_module("_cctally_dashboard")
    import _cctally_cache as cache
    import _cctally_core as core
    import _lib_ingest_frontier as frontier
    projects = tmp_path / ".claude" / "projects" / "-Users-u-proj"
    projects.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(dash, "sync_codex_conversations",
                        lambda conn, **_kwargs: None)
    monkeypatch.setattr(dash, "_dashboard_maybe_prune_retention", lambda: None)
    a = projects / "a.jsonl"
    a.write_text(_jsonl("a0", "", "s1", "2026-06-01T00:00:00Z", assistant=False)
                 + _jsonl("a1", "m1", "s1", "2026-06-01T00:00:01Z", out=5))
    accounting = cache.open_cache_db()
    try:
        cache.sync_cache(accounting)
    finally:
        accounting.close()
    conn = cache.open_conversations_db()
    cache.sync_claude_conversations(conn)
    assert rollup_fresh_mismatches(conn) == []
    seeds, commits = [], []

    class _Plan:
        def __init__(self, mode, paths=frozenset()):
            self.mode, self.paths, self.reason = mode, frozenset(paths), ""

    class _Frontier:
        def seed_provider(self, provider, *_args, **_kwargs):
            seeds.append(provider)

        def commit_provider(self, plan, *_args, **_kwargs):
            commits.append(plan.mode)

    def plan(claude_mode, paths=()):
        monkeypatch.setattr(
            dash, "_conversation_frontier_plans",
            lambda _conn: (
                frontier, _Frontier(), object(),
                {"claude": ((), (), True), "codex": ((), (), True)},
                {"claude": _Plan(claude_mode, paths),
                 "codex": _Plan("caught_up")},
            ))

    def raw_cache(sql, params=()):
        raw = sqlite3.connect(str(core.CACHE_DB_PATH), timeout=5.0)
        try:
            raw.execute(sql, params)
            raw.commit()
        finally:
            raw.close()

    def rotate():
        import uuid
        raw_cache("UPDATE cache_meta SET value=? "
                  "WHERE key='claude_accounting_generation'",
                  (uuid.uuid4().hex,))

    env = type("Env", (), {})()
    env.__dict__.update(
        dash=dash, cache=cache, frontier=frontier, conn=conn, a=a,
        seeds=seeds, commits=commits, plan=plan, raw_cache=raw_cache,
        rotate=rotate, mismatches=lambda: rollup_fresh_mismatches(conn),
        pending=lambda: frontier._conversation_pending_identity(conn))
    yield env
    conn.close()


def test_caught_up_tick_consumes_accounting_only_change(real_worker):
    """A finalization priced after the transcript pass read its line changes
    no transcript, so the Claude plan stays `caught_up`; without the worker's
    rollup-only step the session's cost would stay stale indefinitely."""
    env = real_worker
    with env.a.open("a") as fh:
        fh.write(_jsonl("a2", "m1", "s1", "2026-06-01T00:00:02Z", out=5000))
    env.cache.sync_claude_conversations(env.conn)
    accounting = env.cache.open_cache_db()
    try:
        env.cache.sync_cache(accounting)
    finally:
        accounting.close()
    assert env.mismatches() != []
    env.plan("caught_up")
    assert env.dash._conversation_sync_pass() == "ok"
    assert env.mismatches() == []


def test_idle_caught_up_tick_writes_nothing(real_worker, monkeypatch):
    """#939's no-catch-up-writes property: an idle dashboard's caught-up tick
    must not open a write transaction on conversations.db every few seconds."""
    env = real_worker

    class _Held:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            pass

    monkeypatch.setattr(env.dash, "open_conversations_db",
                        lambda *a, **k: _Held(env.conn))
    env.plan("caught_up")
    before = env.conn.total_changes
    assert env.dash._conversation_sync_pass() == "ok"
    assert env.conn.total_changes == before
    assert not env.conn.in_transaction


def test_targeted_rotation_forces_next_full_plan(real_worker):
    """A targeted pass that meets a rotated generation cannot run the
    traversal; it must leave the cursor (a frontier pending key, so the next
    plan is full) and must not advance the certificate, or the rotation is
    never consumed."""
    env = real_worker
    env.rotate()
    env.raw_cache("UPDATE session_entries SET output_tokens=4321 "
                  "WHERE msg_id='m1'")
    env.plan("targeted", {str(env.a)})
    assert env.dash._conversation_sync_pass() == "ok"
    assert env.commits == []
    assert _CURSOR_KEY in env.pending()
    env.plan("full")
    assert env.dash._conversation_sync_pass() == "ok"
    assert env.seeds == ["claude"]
    assert _CURSOR_KEY not in env.pending()
    assert env.mismatches() == []


def test_exhausted_traversal_allowance_forces_full_plan(real_worker, monkeypatch):
    """An accounting writer that keeps rotating the generation must not hold a
    full pass forever: after two traversals the pass leaves the cursor and
    reports itself incomplete, so no certificate is seeded and the next plan
    is full."""
    env = real_worker
    real = env.cache._run_rollup_traversal

    def rotating(conn, target, **kwargs):
        done = real(conn, target, **kwargs)
        env.rotate()
        return done

    env.rotate()
    monkeypatch.setattr(env.cache, "_run_rollup_traversal", rotating)
    env.plan("full")
    assert env.dash._conversation_sync_pass() == "ok"
    assert env.seeds == []
    assert _CURSOR_KEY in env.pending()
    monkeypatch.setattr(env.cache, "_run_rollup_traversal", real)
    assert env.dash._conversation_sync_pass() == "ok"
    assert env.seeds == ["claude"]
    assert env.mismatches() == []


def test_mint_failure_full_pass_not_certifiable(real_worker, monkeypatch):
    """A full pass that could not mint the accounting generation consumed no
    accounting version; certifying it would let the frontier skip the work."""
    env = real_worker
    env.raw_cache("DELETE FROM cache_meta "
                  "WHERE key='claude_accounting_generation'")
    real = env.cache._mint_claude_accounting_generation
    monkeypatch.setattr(env.cache, "_mint_claude_accounting_generation",
                        lambda: False)
    env.plan("full")
    assert env.dash._conversation_sync_pass() == "ok"
    assert env.seeds == []
    monkeypatch.setattr(env.cache, "_mint_claude_accounting_generation", real)
    assert env.dash._conversation_sync_pass() == "ok"
    assert env.seeds == ["claude"]


def test_each_provider_sync_runs_inside_the_locked_pause_bound(monkeypatch):
    """#862 Task B. Detects: a provider's locked conversation sync whose
    checkpoints past discovery (M7: 141-229 ms of CPU unpaced after the Codex
    discovery, the "conversation alone" peaks at 52-67) pause without the
    0.5 s bound on a writer flock other processes wait on, or (no bound
    open) never pause at all. And (I8y, Codex Q2): a full pass taking each
    provider's writer flock without first queueing its expected CPU in the
    owner class (only the targeted branch reserved).

    #1218: a whole-tree Codex walk opens its own bound, split between its
    discovery and what follows
    (`test_a_codex_walk_paces_discovery_and_what_follows_it`). One opened
    here as well would leave discovery to use up the allowance of both."""
    dash = _dash()
    pacer = dash._lib_cpu_pacer      # the module the pass itself calls
    clock = _VirtualClock()
    seen = {}
    order = []

    def sync(name):
        def _fn(*a, **k):
            seen[name] = pacer.PACER._cap_left()
            order.append(("sync", name))
        return _fn

    monkeypatch.setattr(pacer, "reserve",
                        lambda seconds: order.append(("reserve", seconds)))
    conn = _FakeConn(clock, 0.0)
    conn.in_transaction = False
    monkeypatch.setattr(dash, "open_conversations_db", lambda *a, **k: conn)
    monkeypatch.setattr(dash, "sync_claude_conversations", sync("claude"))
    monkeypatch.setattr(dash, "sync_codex_conversations", sync("codex"))
    monkeypatch.setattr(dash, "_dashboard_maybe_prune_retention",
                        lambda *a, **k: None)
    dash._conversation_sync_pass()
    assert seen == {"claude": pacer.LOCKED_PAUSE_BUDGET_SECONDS,
                    "codex": None}
    assert pacer.PACER._cap_left() is None
    assert [kind for kind, _x in order] == [
        "reserve", "sync", "reserve", "sync"], order
    assert [x for kind, x in order if kind == "sync"] == ["claude", "codex"]


@pytest.mark.parametrize("planned", [False, True])
def test_an_unmeasured_provider_sync_books_its_mode_cold_cost(
        monkeypatch, planned):
    """#862 Task B (I8z). Detects: a conversation provider's first sync of a
    mode in this process (the startup full pass, the first targeted pass)
    queueing for nothing before its writer flock (it reserved 0.0, which
    books nothing), so a full pass at full size (~0.7 s of the thread's CPU
    across both providers, I8y) runs beside a certificate walk with no
    credit the walk's owner or the requests can see; and a measured mode
    booked at anything but its last measurement."""
    dash = _dash()
    pacer = dash._lib_cpu_pacer
    clock = _VirtualClock()
    booked = []
    monkeypatch.setattr(dash, "_CONVERSATION_SYNC_COSTS", {})
    monkeypatch.setattr(pacer, "reserve", lambda seconds: booked.append(
        seconds))
    conn = _FakeConn(clock, 0.0)
    conn.in_transaction = False
    monkeypatch.setattr(dash, "open_conversations_db", lambda *a, **k: conn)
    monkeypatch.setattr(dash, "sync_claude_conversations",
                        lambda *a, **k: None)
    monkeypatch.setattr(dash, "sync_codex_conversations",
                        lambda *a, **k: None)
    monkeypatch.setattr(dash, "_dashboard_maybe_prune_retention",
                        lambda *a, **k: None)
    modes = ("full", "full")
    if planned:
        import _lib_ingest_frontier as frontier

        class _Plan:
            def __init__(self, mode):
                self.mode, self.paths, self.reason = mode, frozenset(), ""

        modes = ("targeted", "full")
        monkeypatch.setattr(
            dash, "_conversation_frontier_plans",
            lambda _conn: (
                frontier, object(), object(),
                {"claude": ((), (), True), "codex": ((), (), True)},
                {"claude": _Plan(modes[0]), "codex": _Plan(modes[1])}))
    else:
        monkeypatch.setattr(dash, "_conversation_frontier_plans",
                            lambda _conn: None)
    dash._conversation_sync_pass()
    assert booked == [pacer.cold_cost(m) for m in modes]
    measured = [dash._CONVERSATION_SYNC_COSTS[(provider, mode)]
                for provider, mode in zip(("claude", "codex"), modes)]
    booked.clear()
    dash._conversation_sync_pass()
    assert booked == measured
    assert all(s < pacer.COLD_BURST_CPU_SECONDS for s in booked), booked


# ── #1218 §5.3: both halves of a whole-tree Codex walk pause ───────────────


class _PacedCodex:
    """The two real Codex walks over a small synced store, under an enrolled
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
        for walk in ("accounting", "conversation"):
            conn = self.open(walk)
            self.sync(walk, conn)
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

    def open(self, walk):
        return self.ns["open_cache_db" if walk == "accounting"
                       else "open_conversations_db"]()

    def sync(self, walk, conn, **kwargs):
        run = (self.cache.sync_codex_cache if walk == "accounting"
               else self.cache.sync_codex_conversations)
        return run(conn, maintenance="caller", **kwargs)

    def locks(self, walk):
        return ([self.core.CACHE_LOCK_PATH, self.core.CACHE_LOCK_CODEX_PATH]
                if walk == "accounting"
                else [self.core.CONVERSATIONS_LOCK_CODEX_PATH])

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

    def on_release(self, walk, observe):
        """Call ``observe`` as each of the walk's writer flocks is released."""
        import fcntl
        import os

        wanted = {os.stat(path).st_ino for path in self.locks(walk)}
        real = fcntl.flock

        def flock(fd, operation):
            if operation == fcntl.LOCK_UN and os.fstat(
                    fd if isinstance(fd, int) else fd.fileno()
                    ).st_ino in wanted:
                observe()
            return real(fd, operation)

        self.monkeypatch.setattr(fcntl, "flock", flock)

    def run(self, walk, **kwargs):
        """One walk in an owner unit. Returns its stats."""
        self.conn = self.open(walk)
        try:
            with self.pacer.owner_unit():
                return self.sync(walk, self.conn, **kwargs)
        finally:
            conn, self.conn = self.conn, None
            conn.close()

    def paused(self, *phases):
        return sum(seconds for phase, seconds in self.events
                   if phase in phases and not isinstance(seconds, str))


@pytest.mark.parametrize("walk", ["accounting", "conversation"])
@pytest.mark.parametrize("discovery", [0.0, 0.1, 0.25])
def test_a_codex_walk_paces_discovery_and_what_follows_it(
        tmp_path, monkeypatch, walk, discovery):
    """#1218. Detects the unpaced burst after discovery returning (0.25-0.3 s
    of CPU in the prune plan, the file loop and the rollup reconcile, because
    discovery had used the one bound, or because accounting had none), and
    the two halves together holding the writer flock for more than the locked
    budget. What discovery leaves goes to the walk after it."""
    env = _PacedCodex(tmp_path, monkeypatch)
    monkeypatch.setattr(env.cache, "_LOCKED_WALK_PACE_EVERY", 1)
    env.discovery_hot_for = discovery
    env.on_release(walk, lambda: setattr(env, "phase", "released"))
    env.run(walk)
    assert env.paused("before") == 0
    assert env.paused("discovery") == pytest.approx(discovery)
    assert env.paused("walk") == pytest.approx(
        env.pacer.LOCKED_PAUSE_BUDGET_SECONDS - discovery)
    assert env.process._cap_left() is None


def test_the_accounting_walk_pauses_before_each_unpausable_step(
        tmp_path, monkeypatch):
    """#1218. Detects a missing checkpoint: the quota-only statement and the
    file loop then each extend the burst that comes before them, though the
    allowance is there."""
    env = _PacedCodex(tmp_path, monkeypatch, max_pause=0.02)
    env.discovery_hot_for = 0.0
    env.step("quota-only", env.cache, "_codex_without_quota_only_identities")
    env.step("plan", env.cache, "_plan_ordinary_codex_prune")
    env.step("file", env.cache, "_select_codex_container")
    env.run("accounting")
    events = env.events
    for before, after in ((("plan", "start"), ("quota-only", "start")),
                          (("plan", "end"), ("file", "start"))):
        start = events.index(before)
        between = events[start:events.index(after, start)]
        assert any(phase == "walk" for phase, _s in between), events


@pytest.mark.parametrize("budgeted", [False, True])
def test_the_projection_starts_paced_once_the_flocks_are_free(
        tmp_path, monkeypatch, budgeted):
    """#1218. Detects the quota projection extending the walk's burst (75-85
    ms at full size), a pause for it while the writer flocks are still held,
    and a budgeted hook that pauses at all."""
    from _codex_zstd_fixtures import conversation_records, write_rollout

    env = _PacedCodex(tmp_path, monkeypatch)
    env.on_release("accounting", lambda: setattr(env, "phase", "released"))
    # One more turn, so the walk changes the store and owes a projection.
    write_rollout(pathlib.Path(env.rollouts[0]), conversation_records(
        2, session_id="0199aaaa-bbbb-7ccc-8ddd-eeeeffff0000", label="p0"))
    env.step("projection", env.quota, "reconcile_codex_quota_projection")
    env.run("accounting", **({"budget_seconds": 600.0} if budgeted else {}))
    start = env.events.index(("projection", "start"))
    released = [e for e in env.events[:start] if e[0] == "released"]
    assert bool(released) is not budgeted, env.events
    if budgeted:
        # Nor after discovery: a checkpoint there would spend its budget.
        assert env.paused("walk") == 0


@pytest.mark.parametrize("walk", ["accounting", "conversation"])
def test_a_targeted_codex_pass_keeps_its_callers_bound(
        tmp_path, monkeypatch, walk):
    """#1218. Guards an equality with the replaced code: a targeted transcript
    pass still paces its files within the caller's one bound, and a targeted
    accounting pass, which the refresh tick waits for, still never pauses."""
    env = _PacedCodex(tmp_path, monkeypatch)
    env.phase = "walk"
    with env.pacer.bounded(0.3):
        env.run(walk, only_paths=set(env.rollouts),
                **({"quota_reconcile": "defer"} if walk == "accounting"
                   else {}))
        left = env.process._cap_left()
    if walk == "accounting":
        assert env.events == []
    else:
        assert env.paused("walk") > 0
    assert left == pytest.approx(0.3 - env.paused("walk"))


@pytest.mark.parametrize("state", ["open", "unknown"])
def test_a_codex_walk_in_a_transaction_never_pauses(state):
    """#1218. Detects a pause that holds a writer transaction open, although
    the caller's caller declared a safe region, and a bound left open for
    the locked checkpoints that follow."""
    import contextlib

    _dash()
    cache = importlib.import_module("_cctally_cache")
    pacer = cache._lib_cpu_pacer
    conn = _FakeConn(_VirtualClock(), 0.0)
    if state == "open":
        conn.in_transaction = True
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


@pytest.mark.parametrize("walk", ["accounting", "conversation"])
@pytest.mark.parametrize("ending", ["return", "walk error", "cleanup error"])
def test_no_pause_bound_outlives_the_writer_flock(
        tmp_path, monkeypatch, walk, ending):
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
    env.on_release(walk, lambda: releases.append(bound()))

    def at_the_end():
        # The walk's last boundary is its cleanup's. The conversation walk's
        # failed cleanup leaves its lock to the file object (as before).
        assert boundaries and (releases or ending == "cleanup error")
        return [boundaries[-1], *releases]

    def one_walk():
        del boundaries[:], releases[:], reached[:], env.events[:]
        env.phase = "before"
        try:
            env.run(walk)
        except _Boom:
            assert ending != "return"
        else:
            assert ending == "return"
        gc.collect()        # the conversation walk's lock file object
        for path in env.locks(walk):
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
