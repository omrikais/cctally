"""#789 / #863 spec 5.9: record wakes, the startup floor and the deadline
scheduler (F17, F24), on a virtual monotonic clock.

Every bound is asserted on the fake clock; no test measures wall time.
"""
from __future__ import annotations

import datetime as dt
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
