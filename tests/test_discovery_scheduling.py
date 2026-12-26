"""#789 / #863 spec 5.9: record wakes, the startup floor and the deadline
scheduler (F17, F24), on a virtual monotonic clock.

Every bound is asserted on the fake clock; no test measures wall time.
"""
from __future__ import annotations

import datetime as dt
import functools
import importlib
import threading
import types

import pytest

from conftest import load_script, redirect_paths

UTC = dt.timezone.utc


def _dash():
    load_script()
    return importlib.import_module("_cctally_dashboard")


class _Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0.0, "the loop must never spin on a zero sleep"
        self.now += seconds


def _run_accounting(dash, clock, works, *, interval=5.0, attention=None,
                    initial_population=None, next_due=None, fail_first=False,
                    after=None, between_ticks=None, conversation_duty=None,
                    sleep=None):
    """Drive `_dashboard_sync_loop` for ``len(works)`` iterations; returns the
    start instants."""
    stop = threading.Event()
    starts = []

    def run_iteration():
        i = len(starts)
        starts.append(round(clock.now, 6))
        clock.now += works[i]
        if after is not None:
            after(i)
        if len(starts) >= len(works):
            stop.set()
        if fail_first and i == 0:
            raise RuntimeError("first build failed")
        return {"warnings": []}

    kwargs = {}
    if initial_population is not None:
        kwargs["initial_population"] = initial_population
    if next_due is not None:
        kwargs["next_due"] = next_due
    dash._dashboard_sync_loop(
        stop=stop, interval=interval, run_iteration=run_iteration,
        monotonic=clock.monotonic, sleep=sleep or clock.sleep,
        attention=attention, between_ticks=between_ticks,
        conversation_duty=conversation_duty, **kwargs)
    return starts


# --------------------------------------------------------------------------
# F24 — cold-start pacing (A15)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("wake", [True, False], ids=["attention", "quiet"])
def test_a_hydrated_first_iteration_is_not_charged_to_the_cooldown(wake):
    """Detects (F24): the iteration after a 100 s cold start waiting `2·work`
    from its `t0` (200 s), so hookless usage stays invisible for minutes after
    every dashboard start."""
    dash = _dash()
    clock = _Clock()
    attention = threading.Event()

    def after(i):
        if i == 0 and wake:
            attention.set()

    starts = _run_accounting(
        dash, clock, [100.0, 1.0], attention=attention, after=after,
        initial_population=lambda: True)
    assert starts == [0.0, 100.0 if wake else 105.0]


@pytest.mark.parametrize("case", ["partial", "failed"])
def test_no_exemption_without_the_completion_signal(case):
    """Detects (F24): a partial-hydration or deferral publication, or a failed
    first build, earning the exemption (a crash loop could then spin)."""
    dash = _dash()
    clock = _Clock()
    attention = threading.Event()
    starts = _run_accounting(
        dash, clock, [100.0, 1.0], attention=attention,
        after=lambda i: attention.set(),
        initial_population=lambda: case != "partial",
        fail_first=case == "failed")
    assert starts == [0.0, 200.0]


def test_the_initial_population_signal_needs_a_complete_frame(monkeypatch):
    """Detects (F24): a hydrating frame (the seed, a deferral frame, an A2
    partial copy) or an incoherent one read as the initial population."""
    dash = _dash()
    tui = importlib.import_module("_cctally_tui")
    monkeypatch.setattr(tui, "_tui_dashboard_frame_is_coherent",
                        lambda snap: snap.coherent)
    ref = types.SimpleNamespace(snap=None)
    ref.get = lambda: ref.snap
    signal = dash._initial_population_signal(ref)
    ref.snap = types.SimpleNamespace(hydrating=True, coherent=True)
    assert signal() is False
    ref.snap = types.SimpleNamespace(hydrating=False, coherent=False)
    assert signal() is False
    ref.snap = types.SimpleNamespace(hydrating=False, coherent=True)
    assert signal() is True


def test_the_exemption_is_granted_once():
    """Detects (F24): a steady-state loop exempting every hydrated iteration,
    which removes the #313 duty bound."""
    dash = _dash()
    clock = _Clock()
    attention = threading.Event()
    attention.set()
    starts = _run_accounting(
        dash, clock, [100.0, 100.0, 1.0], attention=attention,
        after=lambda i: attention.set(), initial_population=lambda: True)
    assert starts == [0.0, 100.0, 300.0]


def _run_conversation(dash, clock, works, *, statuses=None, wake=None,
                      initial_population=None, interval=5.0, after=None):
    stop = threading.Event()
    starts = []

    def run_iteration():
        i = len(starts)
        starts.append(round(clock.now, 6))
        clock.now += works[i]
        if after is not None:
            after(i)
        if len(starts) >= len(works):
            stop.set()
        return statuses[i] if statuses else "ok"

    kwargs = {}
    if wake is not None:
        kwargs["wake"] = wake
    if initial_population is not None:
        kwargs["initial_population"] = initial_population
    dash._conversation_sync_loop(
        stop=stop, interval=interval, run_iteration=run_iteration,
        monotonic=clock.monotonic, thread_time_ns=lambda: 0,
        wait=lambda s: clock.sleep(s) if s > 0 else None,
        record=lambda **kw: None, **kwargs)
    return starts


def test_the_conversation_loop_gets_the_same_one_time_exemption():
    """Detects (F24): the conversation loop charging its cold census to the
    cooldown while the accounting loop does not (the two loops' asserted
    agreement breaks)."""
    dash = _dash()
    clock = _Clock()
    wake = threading.Event()
    starts = _run_conversation(
        dash, clock, [100.0, 100.0, 1.0], wake=wake,
        after=lambda i: wake.set(),
        initial_population=lambda status: True)
    assert starts == [0.0, 100.0, 300.0]


def test_the_conversation_initial_population_signal():
    """Detects (F24): a deferred or failed conversation pass earning the
    exemption."""
    dash = _dash()
    ok = dash._ConversationPassStatus("ok", drain={"census_complete": True})
    partial = dash._ConversationPassStatus(
        "ok", drain={"census_complete": False})
    assert dash._conversation_initial_population(ok) is True
    assert dash._conversation_initial_population(partial) is False
    assert dash._conversation_initial_population("error") is False


@pytest.mark.parametrize("loop", ["accounting", "conversation"])
def test_sustained_wakes_keep_the_duty_bound(loop):
    """Detects (F24, #313): continuous discovery records driving back-to-back
    builds past 50 % of one core."""
    dash = _dash()
    clock = _Clock()
    wake = threading.Event()
    wake.set()
    works = [2.0] * 20
    if loop == "accounting":
        starts = _run_accounting(dash, clock, works, attention=wake,
                                 after=lambda i: wake.set())
    else:
        starts = _run_conversation(dash, clock, works, wake=wake,
                                   after=lambda i: wake.set())
    for a, b in zip(starts, starts[1:]):
        assert b - a >= 2 * 2.0 - 1e-9


def test_an_accounting_wake_never_clears_the_conversation_wake():
    """Detects (§5.9): one shared wake event, where the accounting loop's
    clear consumes the conversation loop's record wake."""
    dash = _dash()
    assert dash._CONVERSATION_WAKE_EVENT is not dash._OWNER_ATTENTION_EVENT
    dash._CONVERSATION_WAKE_EVENT.clear()
    dash._discovery_wake()
    assert dash._OWNER_ATTENTION_EVENT.is_set()
    clock = _Clock()
    _run_accounting(dash, clock, [1.0], attention=dash._OWNER_ATTENTION_EVENT)
    assert not dash._OWNER_ATTENTION_EVENT.is_set()
    assert dash._CONVERSATION_WAKE_EVENT.is_set()
    dash._CONVERSATION_WAKE_EVENT.clear()


def test_a_conversation_wake_starts_the_pass_at_the_floor():
    """Detects (§5.9): a conversation loop that ignores record wakes (a new
    transcript waits the full interval) or starts before its duty floor."""
    dash = _dash()
    clock = _Clock()
    wake = threading.Event()
    starts = _run_conversation(dash, clock, [1.0, 1.0], wake=wake,
                               after=lambda i: wake.set())
    assert starts == [0.0, 2.0]


# --------------------------------------------------------------------------
# #1218: both owner loops sleep on their wake event instead of polling
# --------------------------------------------------------------------------


class _WakeWorld(_Clock):
    """The virtual clock behind the loops' real event waits.

    ``waits`` records each wait as ``(began, ended, woken)``; ``arrivals`` are
    events another thread sets at an instant, in order.
    """

    def __init__(self, *arrivals):
        super().__init__()
        self.waits = []
        self.arrivals = list(arrivals)

    def event(self):
        return _WorldEvent(self)


class _WorldEvent(threading.Event):
    """A real event whose waits advance the world's clock."""

    def __init__(self, world):
        super().__init__()
        self.world = world
        self.arrives_after_read_at = None
        self.arrived_at = None

    def is_set(self):
        seen = super().is_set()
        due = self.arrives_after_read_at
        if due is not None and self.world.now >= due:
            # Another thread sets it right after this read.
            self.arrives_after_read_at = None
            self.arrived_at = self.world.now
            self.set()
        return seen

    def wait(self, timeout=None):
        world, began = self.world, self.world.now
        assert len(world.waits) < 1000, "the loop spins on its waits"
        if not super().is_set():
            assert timeout > 0.0, "the loop must never spin on an empty wait"
            end = began + timeout
            while (not super().is_set() and world.arrivals
                   and world.arrivals[0][0] <= end):
                at, event = world.arrivals.pop(0)
                world.now = max(world.now, at)
                event.set()
            if not super().is_set():
                world.now = end
        world.waits.append((began, world.now, super().is_set()))
        return super().is_set()


def _run_waiting(dash, world, loop, works, *, wake, stop=None, after=None,
                 **kwargs):
    """Drive one real loop on its production wait; returns the starts."""
    stop = stop or world.event()
    starts = []

    def run_iteration():
        i = len(starts)
        starts.append(round(world.now, 6))
        world.now += works[i]
        if after is not None:
            after(i)
        if len(starts) >= len(works):
            stop.set()

    if loop == "refresh":
        dash._dashboard_sync_loop(
            stop=stop, interval=5.0, run_iteration=run_iteration,
            monotonic=world.monotonic, attention=wake,
            wait_for_wake=functools.partial(dash._wait_for_wake, stop, wake),
            **kwargs)
    else:
        dash._conversation_sync_loop(
            stop=stop, interval=5.0, run_iteration=run_iteration,
            monotonic=world.monotonic, thread_time_ns=lambda: 0,
            record=lambda **kw: None, wake=wake, **kwargs)
    return starts


LOOPS = pytest.mark.parametrize("loop", ["refresh", "conversation"])


@LOOPS
def test_an_idle_loop_sleeps_toward_its_target(loop):
    """#1218. Detects a loop that wakes many times a second on a dashboard
    with nothing to do, and one whose iterations start at other instants than
    the polled loop's. A wait that reaches the next start is the loop's work;
    any other only looks at the flags."""
    dash = _dash()
    works = [0.5, 0.5, 7.0, 0.5]
    polled = (_run_accounting if loop == "refresh" else _run_conversation)(
        dash, _Clock(), works,
        **{"attention" if loop == "refresh" else "wake": threading.Event()})
    world = _WakeWorld()
    starts = _run_waiting(dash, world, loop, works, wake=world.event())
    assert starts == polled
    for start, following in zip(starts, starts[1:]):
        idle = [wait for wait in world.waits
                if start <= wait[0] and wait[1] < following - 1e-6]
        assert len(idle) <= following - start, idle


def test_scheduled_instants_and_catch_up_steps_keep_their_times():
    """#1218. Guards an equality with the polled loop, so it passes on it too:
    a longer sleep must not run past a scheduled instant, the duty floor or
    the next catch-up step."""
    dash = _dash()

    def run(world, drive):
        steps, dues = [], iter([4.25, None, 13.75, None])

        def between_ticks(**_kw):
            steps.append(round(world.now, 6))
            world.now += 0.1
            return len(steps) % 2 == 0

        return drive(between_ticks=between_ticks,
                     next_due=lambda: next(dues, None)), steps

    works = [0.5, 1.0, 0.5, 0.5]
    clock = _Clock()
    polled = run(clock, lambda **kw: _run_accounting(
        dash, clock, works, attention=threading.Event(), **kw))
    world = _WakeWorld()
    waited = run(world, lambda **kw: _run_waiting(
        dash, world, "refresh", works, wake=world.event(), **kw))
    assert polled[1], "non-vacuity: no catch-up step ran"
    assert 4.25 in polled[0] and 13.75 in polled[0]
    assert waited == polled


@LOOPS
@pytest.mark.parametrize("arrival", ["asleep", "before_the_sleep"])
def test_a_wake_starts_the_next_iteration_at_once(loop, arrival):
    """#1218. Detects a new session that waits for the deadline: a wake that
    does not end the sleep, or one lost because it arrived after the loop had
    read its event and before it began to sleep."""
    dash = _dash()
    world = _WakeWorld()
    wake = world.event()

    def after(i):
        if i == 0 and arrival == "asleep":
            world.arrivals.append((3.35, wake))
        elif i == 0:
            wake.arrives_after_read_at = 2.0

    starts = _run_waiting(dash, world, loop, [0.5, 0.5], wake=wake,
                          after=after)
    expected = 3.35 if arrival == "asleep" else wake.arrived_at
    assert expected is not None and starts == [0.0, round(expected, 6)]


@LOOPS
@pytest.mark.parametrize("arrival", ["during_the_iteration", "asleep"])
def test_a_wake_before_the_floor_waits_for_it_without_spinning(loop, arrival):
    """#1218. Detects a loop that turns over at full speed on an event that
    stays set until its duty floor, one that starts before the floor, and a
    wake during an iteration that the next one does not serve."""
    dash = _dash()
    world = _WakeWorld()
    wake = world.event()

    def after(i):
        if i == 0 and arrival == "asleep":
            world.arrivals.append((2.75, wake))
        elif i == 0:
            wake.set()

    starts = _run_waiting(dash, world, loop, [2.0, 0.5], wake=wake,
                          after=after)
    assert starts == [0.0, 4.0]
    assert all(ended > began for began, ended, _woken in world.waits)
    assert len(world.waits) <= 4


@LOOPS
@pytest.mark.parametrize("held_by_the_floor", [False, True])
def test_a_stop_ends_the_sleep(loop, held_by_the_floor):
    """#1218. Detects a dashboard that is slow to exit: whoever sets the stop
    also sets the wake, and a loop held back by its floor, which has already
    seen its wake, sleeps on the stop itself. The polled loops passed it too:
    it guards what the longer sleep could lose."""
    dash = _dash()
    world = _WakeWorld()
    wake, stop = world.event(), world.event()

    def after(_i):
        world.arrivals.extend([(3.35, stop), (3.35, wake)])
        if held_by_the_floor:
            wake.set()

    starts = _run_waiting(
        dash, world, loop, [2.0 if held_by_the_floor else 0.5, 0.5],
        wake=wake, stop=stop, after=after)
    assert starts == [0.0] and world.now == 3.35


# --------------------------------------------------------------------------
# F17 — the deadline scheduler
# --------------------------------------------------------------------------


@pytest.mark.parametrize("due,expected", [(3.0, 3.0), (1.5, 2.0)],
                         ids=["after_floor", "inside_cooldown"])
def test_a_due_instant_starts_an_iteration_never_before_the_floor(
        due, expected):
    """Detects (F17): a time-driven transition (a 5-hour reset, a week end)
    waiting the whole interval, or a due instant inside the cooldown starting
    a build before the duty floor."""
    dash = _dash()
    clock = _Clock()
    dues = iter([due, None])
    starts = _run_accounting(dash, clock, [1.0, 1.0],
                             next_due=lambda: next(dues, None))
    assert starts == [0.0, expected]


def test_a_latched_due_instant_waits_for_the_floor_then_starts():
    """Detects (F17): a due instant that passed while the loop slept being
    forgotten instead of latched."""
    dash = _dash()
    clock = _Clock()
    dues = iter([0.5, None])
    starts = _run_accounting(dash, clock, [4.0, 1.0], interval=10.0,
                             next_due=lambda: next(dues, None))
    assert starts == [0.0, 8.0]


def test_catch_up_is_admitted_against_a_scheduled_instant_not_yet_latched():
    """Detects (F17): a catch-up step admitted against the automatic deadline
    and running past an earlier instant a scheduled due will admit."""
    dash = _dash()
    clock = _Clock()
    steps = []

    def between_ticks(**kw):
        steps.append(round(clock.now, 6))
        clock.now += 0.1
        return None

    # The first step (at 2.0) fits before the instant scheduled at 3.5; the
    # retry at 3.1 does not, although it would fit before the deadline (6.0).
    dues = iter([3.5, None])
    starts = _run_accounting(
        dash, clock, [1.0, 1.0], interval=5.0, between_ticks=between_ticks,
        next_due=lambda: next(dues, None))
    assert starts == [0.0, 3.5]
    window = dash._CATCH_UP_STEP_WINDOW_SECONDS
    assert steps and all(s + window <= 3.5 + 1e-9 for s in steps)


def test_an_unfunded_step_after_its_wake_sleeps_a_positive_interval():
    """Detects (F17): an expired `next_between` target with the deadline
    seconds away spinning on zero sleeps."""
    dash = _dash()
    clock = _Clock()
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock.sleep(seconds)

    def between_ticks(**kw):
        raise AssertionError("an unfunded step must not run")

    _run_accounting(dash, clock, [1.0, 1.0], interval=5.0,
                    between_ticks=between_ticks,
                    conversation_duty=lambda: 1.0, sleep=sleep)
    assert sleeps and min(sleeps) > 0.0


def _snapshot(now, **kw):
    cw = types.SimpleNamespace(
        week_start_at=kw.get("week_start_at", now - dt.timedelta(days=1)),
        week_end_at=kw.get("week_end_at", now + dt.timedelta(days=3)),
        five_hour_resets_at=kw.get("five_hour_resets_at"),
        latest_weekly_reading_at=kw.get("reading_at"))
    sources = {}
    if "decision_at" in kw or "event_at" in kw:
        clock_data = {}
        if "decision_at" in kw:
            clock_data["codex_next_decision_at"] = kw["decision_at"]
        if "event_at" in kw:
            clock_data["claude_budget_cost_events"] = ((kw["event_at"], 1.0),)
        sources["claude"] = types.SimpleNamespace(clock_data=clock_data)
    return types.SimpleNamespace(
        generated_at=now, current_week=cw,
        evidence_eligible_at=kw.get("evidence_at"),
        source_bundle=types.SimpleNamespace(sources=sources))


_NOW = dt.datetime(2026, 7, 20, 21, 0, tzinfo=UTC)


@pytest.mark.parametrize("field,instant", [
    ("five_hour_resets_at", _NOW + dt.timedelta(minutes=7)),
    ("week_end_at", _NOW + dt.timedelta(minutes=9)),
    ("midnight", dt.datetime(2026, 7, 21, tzinfo=UTC)),
    ("evidence_at", _NOW + dt.timedelta(minutes=2)),
    ("decision_at", _NOW + dt.timedelta(minutes=4)),
    ("event_at", _NOW - dt.timedelta(hours=24) + dt.timedelta(minutes=5)),
    ("reading_at", _NOW - dt.timedelta(seconds=10)),
])
def test_the_next_due_instant_names_each_time_driven_transition(
        field, instant):
    """Detects (F17): a time-driven boundary the scheduler does not name (the
    transition then publishes up to an interval late), or a scheduler that
    disagrees with the idle gate's predicates."""
    dash = _dash()
    tui = importlib.import_module("_cctally_tui")
    kw = {} if field == "midnight" else {field: instant}
    snap = _snapshot(_NOW, **kw)
    due = dash._snapshot_next_due_at(snap, _NOW.timestamp(), display_tz=UTC,
                                     freshness={"fresh_threshold_seconds": 30,
                                                "stale_after_seconds": 90})
    expected = {
        "event_at": instant + dt.timedelta(hours=24),
        "reading_at": instant + dt.timedelta(seconds=30),
    }.get(field, instant)
    assert due == pytest.approx(expected.timestamp())
    if field in ("five_hour_resets_at", "week_end_at", "midnight"):
        before = expected - dt.timedelta(seconds=1)
        assert not tui._snapshot_period_rolled_over(snap, before, UTC)
        assert tui._snapshot_period_rolled_over(snap, expected, UTC)
    if field == "evidence_at":
        assert tui._tui_evidence_matured(snap, expected)
        assert not tui._tui_evidence_matured(
            snap, expected - dt.timedelta(seconds=1))


def test_a_published_codex_decision_deadline_schedules_its_tick_after_the_floor(
        monkeypatch, tmp_path):
    """#888 S2 (W3): a published `SourceDashboardState` freezes `clock_data`
    into a `MappingProxyType`. Detects the scheduler reading only a `dict`, so
    a published capped-selection deadline (the earliest candidate here) never
    schedules its tick and the transition waits a whole interval, and a due
    instant inside the cooldown starting a build before the duty floor."""
    from _lib_dashboard_sources import SourceDashboardState

    # The schedule's `next_due` reads the config, which creates its data
    # directory: never the real one (#529 S4 isolation).
    redirect_paths(load_script(), monkeypatch, tmp_path)
    dash = importlib.import_module("_cctally_dashboard")
    deadline = _NOW + dt.timedelta(seconds=1.5)
    codex = SourceDashboardState(
        source="codex", availability="partial", freshness="fresh",
        warnings=(), data_version="888-w3", last_success_at=None,
        capabilities={}, data={},
        clock_data={"codex_next_decision_at": deadline},
    )
    assert not isinstance(codex.clock_data, dict), (
        "precondition: publication froze the clock data")
    snap = _snapshot(_NOW, five_hour_resets_at=_NOW + dt.timedelta(minutes=7))
    snap.source_bundle.sources["codex"] = codex
    due = dash._snapshot_next_due_at(snap, _NOW.timestamp(), display_tz=UTC,
                                     freshness={"fresh_threshold_seconds": 30,
                                                "stale_after_seconds": 90})
    assert due == pytest.approx(deadline.timestamp())

    clock = _Clock()
    ref = types.SimpleNamespace(get=lambda: snap)
    schedule = dash._make_sync_loop_schedule(
        ref=ref, monotonic=clock.monotonic,
        wall=lambda: _NOW.timestamp() + clock.now)
    # The deadline falls at 1.5 s, inside the 2 x work cooldown of the first
    # iteration, so the duty floor (2.0) still governs when it starts.
    starts = _run_accounting(dash, clock, [1.0, 1.0], interval=5.0,
                             next_due=schedule["next_due"])
    assert starts == [0.0, 2.0]


def test_a_published_budget_s_trailing_day_exit_schedules_its_tick():
    """#888 S2 (the W3 twin in `_snapshot_rolling_exits`): publication
    freezes a bundle's `sources` and every state's `clock_data`, per-account
    carriers included, into `MappingProxyType`s. Detects a scheduler reading
    only `dict`s there, so a published budget's trailing-day exit (a retained
    cost event leaving the rolling 24 h window) never schedules a tick and
    the budget pace waits a whole interval to move."""
    from _lib_dashboard_sources import (
        SOURCE_SCHEMA_VERSION, SourceDashboardBundle, SourceDashboardState,
        compose_all_state,
    )

    dash = _dash()
    claude_event = _NOW - dt.timedelta(hours=24) + dt.timedelta(minutes=5)
    codex_event = _NOW - dt.timedelta(hours=24) + dt.timedelta(minutes=3)

    def state(source, clock_data):
        return SourceDashboardState(
            source=source, availability="partial", freshness="fresh",
            warnings=(), data_version=f"888-twin-{source}",
            last_success_at=None, capabilities={}, data={},
            clock_data=clock_data,
        )

    claude = state("claude", {
        "claude_budget_cost_events": [(claude_event, 1.0)]})
    codex = state("codex", {
        "codex_budget_cost_events_by_account": {
            "acct-888": [(codex_event, 2.0)]}})
    bundle = SourceDashboardBundle(
        source_schema_version=SOURCE_SCHEMA_VERSION, default_source="claude",
        source_order=("claude", "codex", "all"),
        sources={"claude": claude, "codex": codex,
                 "all": compose_all_state(claude, codex)},
    )
    assert not isinstance(bundle.sources, dict), (
        "precondition: publication froze the sources")
    assert not isinstance(codex.clock_data, dict) and not isinstance(
        codex.clock_data["codex_budget_cost_events_by_account"], dict), (
        "precondition: publication froze the clock data and its accounts")
    exits = sorted(dash._snapshot_rolling_exits(bundle))
    assert exits == [codex_event + dt.timedelta(hours=24),
                     claude_event + dt.timedelta(hours=24)], exits
    snap = _snapshot(_NOW, week_end_at=_NOW + dt.timedelta(days=3))
    snap.source_bundle = bundle
    due = dash._snapshot_next_due_at(snap, _NOW.timestamp(), display_tz=UTC,
                                     freshness={"fresh_threshold_seconds": 30,
                                                "stale_after_seconds": 90})
    assert due == pytest.approx(
        (codex_event + dt.timedelta(hours=24)).timestamp())


def test_dense_rolling_exits_wake_the_loop_at_most_once_a_minute():
    """#888 S2 (review F1): once a published budget's retained cost events
    reach the scheduler, each one leaving the trailing day is a due instant.
    Detects a dashboard with a configured budget that wakes once per cost
    event while yesterday's busy hour replays, each wake admitted down to the
    duty floor (up to half a core), where the regular interval already
    reprices the trailing day within one tick."""
    from _lib_dashboard_sources import (
        SOURCE_SCHEMA_VERSION, SourceDashboardBundle, SourceDashboardState,
        compose_all_state,
    )

    dash = _dash()
    first = _NOW - dt.timedelta(hours=24) + dt.timedelta(seconds=10)
    events = [(first + dt.timedelta(seconds=0.5 * i), 1.0) for i in range(120)]

    def state(source, clock_data):
        return SourceDashboardState(
            source=source, availability="partial", freshness="fresh",
            warnings=(), data_version=f"888-f1-{source}",
            last_success_at=None, capabilities={}, data={},
            clock_data=clock_data,
        )

    claude = state("claude", {"claude_budget_cost_events": events})
    codex = state("codex", {})
    bundle = SourceDashboardBundle(
        source_schema_version=SOURCE_SCHEMA_VERSION, default_source="claude",
        source_order=("claude", "codex", "all"),
        sources={"claude": claude, "codex": codex,
                 "all": compose_all_state(claude, codex)},
    )
    snap = _snapshot(_NOW, week_end_at=_NOW + dt.timedelta(days=3))
    snap.source_bundle = bundle
    last_exit = (events[-1][0] + dt.timedelta(hours=24)).timestamp()
    assert len(list(dash._snapshot_rolling_exits(bundle))) == len(events), (
        "precondition: every retained event is a rolling exit")
    now, wakes = _NOW.timestamp(), []
    while True:
        due = dash._snapshot_next_due_at(
            snap, now, display_tz=UTC,
            freshness={"fresh_threshold_seconds": 30,
                       "stale_after_seconds": 90})
        if due is None or due > last_exit + 60:
            break
        wakes.append(due)
        now = due
    assert wakes and wakes[-1] >= last_exit, (
        "every exit is still covered by a wake at or after it")
    assert len(wakes) <= 2, f"{len(wakes)} wakes for one minute of exits"
    assert all(b - a >= 60 for a, b in zip(wakes, wakes[1:])), wakes


def test_a_past_instant_is_never_due():
    dash = _dash()
    snap = _snapshot(_NOW, five_hour_resets_at=_NOW - dt.timedelta(hours=1),
                     evidence_at=_NOW - dt.timedelta(minutes=1))
    due = dash._snapshot_next_due_at(snap, _NOW.timestamp(), display_tz=UTC)
    assert due == pytest.approx(dt.datetime(2026, 7, 21, tzinfo=UTC)
                                .timestamp())


@pytest.mark.parametrize("action", ["set", "unset", "invalid"])
def test_an_external_config_change_nudges_the_dashboard(
        action, monkeypatch, tmp_path, capsys):
    """Detects (F17): `cctally config set` written outside the dashboard
    waiting for the next tick to republish, or the nudge changing the
    command's output or exit code."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    nudges = []
    monkeypatch.setitem(ns, "_nudge_dashboard_repaint",
                        lambda *a, **k: nudges.append(1))
    import sys
    monkeypatch.setattr(sys.modules["cctally"], "_nudge_dashboard_repaint",
                        lambda *a, **k: nudges.append(1), raising=False)
    config_mod = importlib.import_module("_cctally_config")
    key = "display.tz" if action != "invalid" else "no.such.key"
    args = types.SimpleNamespace(
        action="unset" if action == "unset" else "set", key=key,
        value="UTC", json=False)
    rc = config_mod.cmd_config(args)
    captured = capsys.readouterr()
    if action == "invalid":
        assert rc == 2 and nudges == []
    else:
        assert rc == 0 and nudges == [1]
        assert "dashboard" not in captured.out + captured.err
