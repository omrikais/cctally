"""#313 P2 (F10): dashboard sync-thread work-proportional cooldown.

The automatic sync thread must sleep to a monotonic deadline
``t0 + max(interval, work)`` so its CPU duty is bounded (worst case 50% of one
core when work >= interval), while normal-cadence operation (work < interval)
is byte-for-byte unchanged.

#583 S2 adds the request-driven half. A queued request may start a rebuild
earlier than the automatic deadline, but never before ``t0 + 2*work`` — the
same ``period >= 2*work`` that caps duty at 50% of one core. The loop's
injected collaborator therefore changed from a test-and-clear
``take_sync_request`` to a peek-then-capture pair, and it gained a failure
boundary so an escaped exception still settles the batch it had captured.

Every bound here is asserted algebraically on a virtual clock. No test
measures elapsed wall-clock time.
"""
import importlib
import threading
import time
import types

from conftest import load_script


def _dash():
    load_script()  # sets sys.path so sibling modules import
    return importlib.import_module("_cctally_dashboard")


def test_next_deadline_normal_case_period_is_work_plus_interval():
    dash = _dash()
    # work < interval → period = work + interval (byte-identical to old loop):
    # deadline = (t0 + work) + max(interval, work) = 100 + 2 + 5 = 107.
    assert dash._next_deadline(100.0, 5.0, 2.0) == 107.0


def test_next_deadline_slow_work_period_is_double_work():
    dash = _dash()
    # work >= interval → period = 2*work → CPU duty capped at 50%:
    # deadline = (t0 + work) + max(interval, work) = t0 + 2*work.
    assert dash._next_deadline(100.0, 5.0, 8.0) == 116.0   # 100 + 8 + 8
    assert dash._next_deadline(100.0, 5.0, 5.0) == 110.0   # equal boundary: 100 + 5 + 5


def test_sync_loop_sleeps_to_work_proportional_deadline():
    dash = _dash()
    clock = [0.0]
    seen_sleeps = []

    def monotonic():
        return clock[0]

    def sleep(d):
        assert d >= 0.0, "cooldown must never sleep a negative duration"
        seen_sleeps.append(d)
        clock[0] += d

    stop = threading.Event()
    starts = []
    n = [0]

    def run_iteration():
        starts.append(round(clock[0], 6))  # round off float-accumulated sleep dust
        n[0] += 1
        clock[0] += 3.0  # slow work: 3s > interval 1s
        if n[0] >= 3:
            stop.set()

    dash._dashboard_sync_loop(
        stop=stop, interval=1.0, run_iteration=run_iteration,
        take_sync_request=lambda: False, monotonic=monotonic, sleep=sleep,
    )
    # Slow work (3s) > interval (1s): period = 2*work = 6, so each iteration
    # starts 6s after the previous — CPU duty capped at 50%.
    assert starts == [0.0, 6.0, 12.0]
    # A genuine cooldown sleep happened (deadline was beyond the work-end).
    assert seen_sleeps, "slow work must still cool down to cap CPU duty"


def test_sync_loop_cooldown_excludes_cpu_pacing_sleep(monkeypatch):
    """#862 Task B: an iteration is one paced owner unit; the seconds the CPU
    pacer slept are not work. Slow work of 3 s plus 2 s asleep keeps the
    2x-work period of 6 s, not 10 s: pacing spreads a tick's CPU without
    slowing the cadence (mutation-to-render) or loosening the duty bound."""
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
    clock = [0.0]
    stop = threading.Event()
    starts = []

    def run_iteration():
        starts.append(round(clock[0], 6))
        if len(starts) >= 3:
            stop.set()
        clock[0] += 3.0                    # work
        clock[0] += 2.0                    # asleep in the pacer ...
        units[-1].paused = 2.0             # ... as its unit records

    def sleep(d):
        assert d >= 0.0
        clock[0] += d

    dash._dashboard_sync_loop(
        stop=stop, interval=1.0, run_iteration=run_iteration,
        take_sync_request=lambda: False, monotonic=lambda: clock[0],
        sleep=sleep,
    )
    assert starts == [0.0, 6.0, 12.0]
    assert [u.name for u in units] == ["refresh"] * 3


def test_sync_loop_normal_cadence_unchanged():
    dash = _dash()
    clock = [0.0]

    def monotonic():
        return clock[0]

    def sleep(d):
        assert d >= 0.0
        clock[0] += d

    stop = threading.Event()
    starts = []
    n = [0]

    def run_iteration():
        starts.append(round(clock[0], 6))
        n[0] += 1
        clock[0] += 0.2  # fast work < interval 1.0
        if n[0] >= 2:
            stop.set()

    dash._dashboard_sync_loop(
        stop=stop, interval=1.0, run_iteration=run_iteration,
        take_sync_request=lambda: False, monotonic=monotonic, sleep=sleep,
    )
    assert starts[0] == 0.0
    # Fast work (0.2s) < interval (1.0s): period = work + interval = 1.2 — the
    # same cadence as the prior "rebuild then sleep interval" loop.
    assert starts[1] == 1.2


def test_sync_loop_take_sync_request_breaks_cooldown_early():
    dash = _dash()
    clock = [0.0]

    def monotonic():
        return clock[0]

    def sleep(d):
        clock[0] += max(d, 0.001)

    stop = threading.Event()
    starts = []
    n = [0]
    polls = [False, True]  # second cooldown poll requests a force-refresh

    def take_sync_request():
        return polls.pop(0) if polls else False

    def run_iteration():
        starts.append(clock[0])
        n[0] += 1
        clock[0] += 0.1  # fast work; interval is very long
        if n[0] >= 2:
            stop.set()

    dash._dashboard_sync_loop(
        stop=stop, interval=100.0, run_iteration=run_iteration,
        take_sync_request=take_sync_request, monotonic=monotonic, sleep=sleep,
    )
    # A force-refresh request breaks the 100s cooldown almost immediately.
    assert starts[1] < 1.0


def test_sync_loop_stop_exits_promptly():
    dash = _dash()
    clock = [0.0]

    def monotonic():
        return clock[0]

    def sleep(d):
        clock[0] += max(d, 0.001)

    stop = threading.Event()
    n = [0]

    def run_iteration():
        n[0] += 1
        stop.set()  # request stop during the first iteration

    dash._dashboard_sync_loop(
        stop=stop, interval=100.0, run_iteration=run_iteration,
        take_sync_request=lambda: False, monotonic=monotonic, sleep=sleep,
    )
    assert n[0] == 1  # the stop event prevents a second iteration


# ----------------------------------------------------------------------
# #583 S2: the request-driven floor, coalescing, and the failure boundary.
# ----------------------------------------------------------------------
def test_request_driven_start_respects_the_two_times_work_floor():
    """#583 S2 — the #313 duty bound, asserted algebraically.

    Under sustained requests the pre-#583 loop would begin iteration i+1 the
    instant iteration i ended, so the period equalled ``work`` and CPU duty
    approached 100% of one core. The floor puts the earliest request-driven
    start at ``s + 2w``, which is exactly the ``period >= 2*work`` that caps
    duty at 50% of one core, scale-independently.
    """
    dash = _dash()
    clock = [0.0]

    def monotonic():
        return clock[0]

    def sleep(d):
        clock[0] += max(d, 0.001)

    stop = threading.Event()
    starts, works = [], []
    pending = [True, True, False]

    def pending_request():
        return pending[min(len(starts) - 1, len(pending) - 1)] if starts else True

    def capture_batch():
        return (len(starts), False)

    def run_iteration(batch=None):
        starts.append(clock[0])
        clock[0] += 2.0          # slow work; interval is smaller
        works.append(2.0)
        if len(starts) >= 3:
            stop.set()

    dash._dashboard_sync_loop(
        stop=stop, interval=1.0, run_iteration=run_iteration,
        monotonic=monotonic, sleep=sleep,
        pending_request=pending_request, capture_batch=capture_batch,
        settle=lambda *a, **k: None,
    )
    assert len(starts) >= 2, "the loop must have serviced more than one batch"
    for i in range(len(starts) - 1):
        assert starts[i + 1] - starts[i] >= 2 * works[i] - 1e-9


def test_request_driven_start_beats_a_long_automatic_deadline():
    """The floor is a floor, not the deadline.

    With a 0.5s rebuild and a 100s interval the automatic deadline is 100.5s;
    a queued request is serviced at 1.0s instead. Without this the floor would
    be indistinguishable from leaving the cooldown alone.
    """
    dash = _dash()
    clock = [0.0]

    def sleep(d):
        clock[0] += max(d, 0.001)

    stop = threading.Event()
    starts = []

    def pending_request():
        # A request arrives during the first cooldown and stays outstanding
        # until the loop captures it.
        return len(starts) == 1

    def run_iteration(batch=None):
        starts.append(clock[0])
        clock[0] += 0.5
        if len(starts) >= 2:
            stop.set()

    dash._dashboard_sync_loop(
        stop=stop, interval=100.0, run_iteration=run_iteration,
        monotonic=lambda: clock[0], sleep=sleep,
        pending_request=pending_request,
        capture_batch=lambda: (1, False),
        settle=lambda *a, **k: None,
    )
    assert starts[1] >= 1.0 - 1e-9      # never before s + 2w
    assert starts[1] < 2.0              # and far before the 100.5s deadline


def test_many_requests_before_the_floor_become_one_batch():
    dash = _dash()          # this file's existing module-loading helper
    ref = dash._SnapshotRef(dash._empty_dashboard_snapshot())
    for _ in range(25):
        ref.request_sync()
    ref.request_sync(refresh=True)
    batch_id, refresh = ref.capture_batch()
    assert batch_id == 26
    assert refresh is True
    assert ref.pending_request() is False


def test_escaped_iteration_exception_settles_the_batch_as_failed():
    """An accepted request must always reach a terminal state.

    Parts of the locked rebuild run before the builder's own ``try`` (owner
    marking and tick setup), so an exception can escape the iteration. Before
    #583 that killed the only drainer silently; now a client holding an
    accepted 202 would wait forever for a settlement no surviving thread could
    publish.
    """
    dash = _dash()
    clock = [0.0]
    stop = threading.Event()
    settled = []
    calls = [0]

    def run_iteration(batch=None):
        calls[0] += 1
        clock[0] += 0.5
        if calls[0] == 1:
            raise RuntimeError("builder exploded before its own try")
        stop.set()

    dash._dashboard_sync_loop(
        stop=stop, interval=1.0, run_iteration=run_iteration,
        monotonic=lambda: clock[0],
        sleep=lambda d: clock.__setitem__(0, clock[0] + max(d, 0.001)),
        pending_request=lambda: calls[0] == 0,
        capture_batch=lambda: (1, False),
        settle=lambda bid, status, warnings=(): settled.append((bid, status)),
    )
    assert settled and settled[0] == (1, "failed")
    assert calls[0] >= 2          # the loop survived and kept draining


def test_a_serviced_batch_settles_ok_and_carries_its_warnings():
    """A queued refresh has no HTTP response, so its warnings ride the
    settlement instead."""
    dash = _dash()
    clock = [0.0]
    stop = threading.Event()
    settled = []
    calls = [0]

    def run_iteration(batch=None):
        calls[0] += 1
        clock[0] += 0.5
        stop.set()
        return {"warnings": [{"code": "rate_limited"}]}

    dash._dashboard_sync_loop(
        stop=stop, interval=1.0, run_iteration=run_iteration,
        monotonic=lambda: clock[0],
        sleep=lambda d: clock.__setitem__(0, clock[0] + max(d, 0.001)),
        pending_request=lambda: calls[0] == 0,
        capture_batch=lambda: (4, True),
        settle=lambda bid, status, warnings=(): settled.append(
            (bid, status, tuple(warnings))),
    )
    assert settled == [(4, "ok", ({"code": "rate_limited"},))]


def test_an_automatic_tick_never_settles_a_batch():
    """Nothing was captured, so nothing may be reported as settled."""
    dash = _dash()
    clock = [0.0]
    stop = threading.Event()
    settled = []

    def run_iteration(batch=None):
        assert batch is None
        clock[0] += 0.2
        stop.set()

    dash._dashboard_sync_loop(
        stop=stop, interval=1.0, run_iteration=run_iteration,
        monotonic=lambda: clock[0],
        sleep=lambda d: clock.__setitem__(0, clock[0] + max(d, 0.001)),
        pending_request=lambda: False,
        capture_batch=lambda: (1, False),
        settle=lambda *a, **k: settled.append(a),
    )
    assert settled == []


def test_the_loop_peeks_and_never_consumes_the_pending_request():
    """#583 S2 spec 5.2. A poll firing before the floor must not clear the
    request — the old test-and-clear collaborator would discard it."""
    dash = _dash()
    clock = [0.0]
    stop = threading.Event()
    peeks = [0]
    captured = []

    def pending_request():
        peeks[0] += 1
        return True

    def run_iteration(batch=None):
        captured.append(batch)
        clock[0] += 2.0          # work >= interval, so floor == deadline
        if len(captured) >= 2:
            stop.set()

    dash._dashboard_sync_loop(
        stop=stop, interval=1.0, run_iteration=run_iteration,
        monotonic=lambda: clock[0],
        sleep=lambda d: clock.__setitem__(0, clock[0] + max(d, 0.001)),
        pending_request=pending_request,
        capture_batch=lambda: (len(captured) + 1, False),
        settle=lambda *a, **k: None,
    )
    # The cooldown polled many times without consuming; both iterations still
    # serviced a batch.
    assert peeks[0] > 2
    assert captured == [(1, False), (2, False)]


def test_sync_loop_catch_up_step_runs_in_the_cooldown_without_moving_cadence():
    """#862 M1 D3: at full size the read-model bootstrap got one 250 ms owner
    tick per ~5.9 s iteration (815 s for Claude against a 55 s continuous
    loop). The catch-up step must run only in the cooldown, from the duty
    floor and spaced, and leave the iteration cadence where it was."""
    dash = _dash()
    clock = [0.0]
    stop = threading.Event()
    starts, steps = [], []

    def run_iteration():
        starts.append(round(clock[0], 6))
        clock[0] += 0.2
        if len(starts) >= 2:
            stop.set()

    def between_ticks():
        steps.append(round(clock[0], 6))
        clock[0] += 0.25

    dash._dashboard_sync_loop(
        stop=stop, interval=5.0, run_iteration=run_iteration,
        monotonic=lambda: clock[0],
        sleep=lambda d: clock.__setitem__(0, clock[0] + d),
        between_ticks=between_ticks, between_ticks_spacing=1.0,
    )
    # Work 0.2 s < interval 5 s: the next start is 5.2 s, as without a step.
    assert starts == [0.0, 5.2]
    assert steps and all(0.4 <= at < 5.2 for at in steps)
    assert all(b - a >= 1.25 - 1e-6 for a, b in zip(steps, steps[1:]))


def test_catch_up_step_is_a_bounded_paced_owner_unit(monkeypatch):
    """#862 Task B: the read-model catch-up step runs on the refresh thread
    between iterations. Outside an owner unit its projector ticks were
    unpaced: at full size the 0.25 s sampler read the refresh thread alone
    at 51-58 % between ticks (bothActive and idle) while every tick it paced
    stayed near 35. The step is its own unit, and its pauses are capped so
    it cannot push the next iteration back by more than the cap."""
    import contextlib

    import _lib_cpu_pacer

    dash = _dash()
    active, seen = [], []

    @contextlib.contextmanager
    def owner_unit(name="unit"):
        record = types.SimpleNamespace(name=name, paused=0.0)
        active.append(name)
        try:
            yield record
        finally:
            active.pop()

    @contextlib.contextmanager
    def bounded(seconds):
        active.append(("bounded", seconds))
        try:
            yield
        finally:
            active.pop()

    monkeypatch.setattr(_lib_cpu_pacer, "owner_unit", owner_unit)
    monkeypatch.setattr(_lib_cpu_pacer, "bounded", bounded)
    clock = [0.0]
    stop = threading.Event()

    def run_iteration():
        clock[0] += 0.2
        if clock[0] > 4.0:
            stop.set()

    def between_ticks():
        seen.append(tuple(active))
        clock[0] += 0.25

    dash._dashboard_sync_loop(
        stop=stop, interval=5.0, run_iteration=run_iteration,
        monotonic=lambda: clock[0],
        sleep=lambda d: clock.__setitem__(0, clock[0] + d),
        between_ticks=between_ticks, between_ticks_spacing=1.0,
    )
    assert seen
    for stack in seen:
        assert "catch-up" in stack
        caps = [item[1] for item in stack if isinstance(item, tuple)]
        assert caps and max(caps) <= 0.5


def test_read_model_catch_up_step_ticks_only_while_catching_up(monkeypatch):
    """#862 M1 D3: outside a bootstrap or backlog the step does nothing (the
    steady-state duty is unchanged), and it never overlaps an iteration."""
    dash = _dash()
    import _cctally_read_model_owner as rm
    ticks = []
    monkeypatch.setattr(rm, "owner_tick", lambda: ticks.append(1))
    monkeypatch.setattr(rm, "_CATCH_UP_PENDING", [False])
    lock = threading.Lock()
    step = dash._make_read_model_catch_up_step(sync_lock=lock)
    step()
    assert ticks == []
    rm._CATCH_UP_PENDING[0] = True
    step()
    assert ticks == [1]
    with lock:
        step()
    assert ticks == [1]


# ── #862 Task B (I8y, Codex Q2): owner admission before the lock ────────────

class _PacerSim:
    """A virtual clock the pacer sleeps on: nothing else advances it."""

    def __init__(self):
        self.t = 0.0

    def pacer(self):
        import _lib_cpu_pacer
        p = _lib_cpu_pacer.CpuPacer(monotonic=lambda: self.t,
                                    cpu_clock=lambda: 0.0, sleep=self.sleep,
                                    unit_budget=10.0)
        p.armed = True
        return p

    def sleep(self, d):
        self.t += d


class _RecordingLock:
    """`sync_lock` that records the virtual time and the owner admissions at
    each acquire and release."""

    def __init__(self, sim, pacer):
        self._lock = threading.Lock()
        self._sim, self._pacer = sim, pacer
        self.events = []

    def _owner(self):
        import _lib_cpu_pacer
        return self._pacer.stats()["admission"][_lib_cpu_pacer.OWNER]

    def acquire(self, blocking=True, timeout=-1):
        got = self._lock.acquire(blocking, timeout)
        if got:
            owner = self._owner()
            self.events.append(("acquire", self._sim.t,
                                owner["admitted"] - owner["inScope"]))
        return got

    def release(self):
        self.events.append(("release", self._sim.t))
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def _locked_body():
    """What an owner does under the lock: reserve an unpaceable segment and
    admit a nested operation while another thread's burst, just granted,
    owes its whole rise. Neither may wait there."""
    import _lib_cpu_pacer
    p = _lib_cpu_pacer.PACER
    with p._arbiter:
        p._bookings.append(_lib_cpu_pacer._Booking(
            _lib_cpu_pacer.REQUEST, "other", "", 1.0, p._monotonic(), -1,
            True))
    _lib_cpu_pacer.reserve(0.2)
    with _lib_cpu_pacer.admit("nested", cls=_lib_cpu_pacer.OWNER):
        pass


def _site_refresh_tui(monkeypatch, lock):
    load_script()
    tui = importlib.import_module("_cctally_tui")

    def factory(**_kw):
        def locked(skip_sync, separate_walks=False):
            _locked_body()
        locked._ingest_prediction = lambda skip_sync: 0.05
        return locked

    monkeypatch.setattr(tui, "_make_run_sync_now_locked", factory)
    public = tui._make_run_sync_now(sync_lock=lock, ref=None, hub=None,
                                    pinned_now=None,
                                    display_tz_pref_override=None)
    import _lib_cpu_pacer
    with _lib_cpu_pacer.owner_unit("refresh"):
        public(False)


def _site_refresh_dashboard_batch(monkeypatch, lock):
    dash = _dash()
    monkeypatch.setattr(dash, "_refresh_usage_inproc",
                        lambda: types.SimpleNamespace(status="ok"))

    def locked(skip_sync):
        _locked_body()
    locked._ingest_prediction = lambda skip_sync: 0.05
    run_iteration = dash._make_dashboard_run_iteration(
        sync_lock=lock, run_sync_now=lambda **k: None,
        run_sync_now_locked=locked, skip_sync=False,
        monotonic=lambda: 0.0)
    import _lib_cpu_pacer
    with _lib_cpu_pacer.owner_unit("refresh"):
        run_iteration(batch=(1, True))


def _site_catch_up(monkeypatch, lock):
    dash = _dash()
    import _cctally_read_model_owner as rm
    monkeypatch.setattr(rm, "catch_up_pending", lambda: True)
    monkeypatch.setattr(rm, "owner_tick", _locked_body)
    step = dash._make_read_model_catch_up_step(sync_lock=lock)
    import _lib_cpu_pacer
    with _lib_cpu_pacer.owner_unit("catch-up"):
        step()


def _site_frozen_settle(monkeypatch, lock):
    dash = _dash()
    ran = []

    def run_locked(skip_sync):
        _locked_body()
        ran.append(skip_sync)

    dash._frozen_deferral_settle_loop(
        stop=threading.Event(), interval=0.0,
        ref=types.SimpleNamespace(get=lambda: None), sync_lock=lock,
        run_locked=run_locked, mark_rebuilding=None,
        is_deferred=lambda _snap: not ran, wait=lambda _s: False)
    assert ran == [True]


def _site_doctor_recovery(monkeypatch, lock):
    dash = _dash()
    tui = dash._cctally()._cctally_tui
    monkeypatch.setattr(tui, "_tui_doctor_payload_needs_owner",
                        lambda _snap: True)
    monkeypatch.setattr(tui, "_tui_precompute_doctor_payload",
                        lambda *a, **k: {})
    ref = types.SimpleNamespace(get=lambda: None,
                                replace_fields=lambda **k: None)
    hub = types.SimpleNamespace(publish=lambda _snap: _locked_body())
    dash._dashboard_doctor_recovery(ref=ref, hub=hub, sync_lock=lock,
                                    runtime_bind="127.0.0.1")


import pytest  # noqa: E402


@pytest.mark.parametrize("site", [
    _site_refresh_tui, _site_refresh_dashboard_batch, _site_catch_up,
    _site_frozen_settle, _site_doctor_recovery,
], ids=lambda f: f.__name__[len("_site_"):])
def test_every_owner_site_queues_before_sync_lock_and_never_waits_under_it(
        monkeypatch, site):
    """#862 Task B (Codex Q2: queue before `sync_lock`; inside it an owner
    reports against its booking without waiting). Detects, per site: an
    owner taking `sync_lock` without first queueing in the owner class
    behind a request burst already granted (I8x: the refresh tick booked its
    ingest inside the lock and never queued; HEAD's outside-walk maximum was
    a refresh build beside a live tail), and any admission or reservation
    wait while the lock is held (it would stretch the hold by the wait)."""
    import _lib_cpu_pacer
    sim = _PacerSim()
    p = sim.pacer()
    monkeypatch.setattr(_lib_cpu_pacer, "PACER", p)
    # A request granted just now for 0.3 s of CPU: an owner queueing for a
    # 50 ms burst is funded only once ~0.24 s of it has been shown.
    burst = _lib_cpu_pacer._Booking(_lib_cpu_pacer.REQUEST, "live-tail", "",
                                    0.3, 0.0, -1, True)
    p._bookings.append(burst)
    lock = _RecordingLock(sim, p)
    site(monkeypatch, lock)
    acquires = [e for e in lock.events if e[0] == "acquire"]
    releases = [e for e in lock.events if e[0] == "release"]
    assert acquires and len(acquires) == len(releases), lock.events
    for (_a, at, owner_admitted), (_r, released) in zip(acquires, releases):
        assert owner_admitted >= 1, "no owner admission before sync_lock"
        assert at >= 0.2, "admitted beside the granted request burst"
        assert released == at, "a wait while sync_lock was held"


# ── #862 §1 Amendment F1 (F1.4): catch-up in a long cooldown ────────────────


def _recording_owner_units(monkeypatch):
    """`_lib_cpu_pacer.owner_unit` replaced by one recording each unit, so a
    fake iteration can state the seconds its unit slept in the pacer."""
    import contextlib

    import _lib_cpu_pacer
    units = []

    @contextlib.contextmanager
    def owner_unit(name="unit"):
        record = types.SimpleNamespace(name=name, paused=0.0)
        units.append(record)
        yield record

    monkeypatch.setattr(_lib_cpu_pacer, "owner_unit", owner_unit)
    return units


def _fake_thread_time(monkeypatch):
    """The process's `time.thread_time`, advanced only by the test."""
    import time as _time
    cpu = [0.0]
    monkeypatch.setattr(_time, "thread_time", lambda: cpu[0])
    return cpu


def test_catch_up_steps_are_spaced_from_actual_returns_in_a_long_cooldown(
        monkeypatch):
    """#862 §1 F1.4: a refresh whose work (30 s) reaches the interval (5 s)
    no longer starves the catch-up. Its refresh slept 1.5 s in the pacer, so
    it returns at 31.5 s, not t0 + work: the first step comes one spacing
    after that return and the second one spacing after the first step's own
    return, while the next refresh keeps its 2x-work deadline. Detects: the
    loop placing the first step at the duty floor (`next_between ==
    deadline`, so no step ever runs: the successor advanced ~5 rows/s), or
    spacing steps from `t0 + work` rather than from actual returns."""
    dash = _dash()
    units = _recording_owner_units(monkeypatch)
    clock = [0.0]
    stop = threading.Event()
    starts, steps = [], []

    def run_iteration():
        starts.append(round(clock[0], 6))
        if len(starts) >= 2:
            stop.set()
        clock[0] += 30.0                    # work
        clock[0] += 1.5                     # asleep in the pacer ...
        units[-1].paused = 1.5              # ... as its unit records

    def between_ticks():
        steps.append(round(clock[0], 6))
        clock[0] += 0.4                     # the step's own wall time

    dash._dashboard_sync_loop(
        stop=stop, interval=5.0, run_iteration=run_iteration,
        monotonic=lambda: clock[0],
        sleep=lambda d: clock.__setitem__(0, clock[0] + d),
        between_ticks=between_ticks, between_ticks_spacing=1.0,
    )
    assert starts == [0.0, 60.0]
    assert steps[:2] == [32.5, 33.9], steps
    window = dash._CATCH_UP_STEP_WINDOW_SECONDS
    assert all(at + window <= 60.0 for at in steps), steps


def test_a_due_requested_refresh_runs_before_a_pending_catch_up_step():
    """#862 §1 F1.4: a refresh that is due takes priority over catch-up. A
    request pending at the refresh's return makes the duty floor (2 s) the
    due time, so a step whose 0.75 s window would cross it is not started;
    a request arriving inside a step starts the refresh at that step's
    return, with no further step. Between them, steps start one spacing
    after the refresh's return (3.3 s), not at the floor. Detects: a step
    that delays a requested refresh past its floor or past the next loop
    poll, or catch-up still pinned to the floor."""
    dash = _dash()
    clock = [0.0]
    stop = threading.Event()
    starts, steps = [], []
    pending = [False]
    batches = [0]

    def run_iteration(batch=None):
        starts.append((round(clock[0], 6), batch))
        if len(starts) >= 3:
            stop.set()
        clock[0] += 1.0
        pending[0] = len(starts) == 1      # a request arrives mid-build

    def capture_batch():
        pending[0] = False
        batches[0] += 1
        return (batches[0], False)

    def between_ticks():
        steps.append(round(clock[0], 6))
        clock[0] += 0.1
        if len(steps) == 3:
            pending[0] = True               # a request arrives mid-step

    dash._dashboard_sync_loop(
        stop=stop, interval=5.0, run_iteration=run_iteration,
        monotonic=lambda: clock[0],
        sleep=lambda d: clock.__setitem__(0, clock[0] + d),
        pending_request=lambda: pending[0], capture_batch=capture_batch,
        settle=lambda *a, **k: None,
        between_ticks=between_ticks, between_ticks_spacing=0.3,
    )
    assert starts == [(0.0, None), (2.0, (1, False)), (4.2, (2, False))]
    assert steps == [3.3, 3.7, 4.1], steps


@pytest.mark.parametrize("case", ["headroom", "slot", "conversation"])
def test_catch_up_does_no_work_without_a_funded_slot(monkeypatch, case):
    """#862 §1 F1.4: a step is admitted only from the combined-duty headroom
    the refresh and the conversation loop leave (0.25 of the slot), and only
    when its owner tick, its pause budget and its admission wait fit before
    the next due refresh. Detects: catch-up CPU spent past the 0.25 combined
    duty (the refresh used the slot's whole allowance, or the conversation
    loop did), or a step started too close to the deadline to finish."""
    dash = _dash()
    cpu = _fake_thread_time(monkeypatch)
    clock = [0.0]
    stop = threading.Event()
    starts, steps = [], []
    work, interval, spacing, refresh_cpu = {
        # 6 s slot: the refresh's 1.5 s of CPU is the whole 0.25 allowance.
        "headroom": (1.0, 5.0, 0.25, 1.5),
        # 0.8 s slot: no 1 s step window fits it, though the old floor-and-
        # spacing rule started one at 0.4 s.
        "slot": (0.2, 0.6, 0.1, 0.0),
        "conversation": (1.0, 5.0, 0.25, 0.0),
    }[case]
    extra = ({"conversation_duty": lambda: 0.25}
             if case == "conversation" else {})

    def run_iteration():
        starts.append(round(clock[0], 6))
        if len(starts) >= 2:
            stop.set()
        clock[0] += work
        cpu[0] += refresh_cpu

    def between_ticks():
        steps.append(round(clock[0], 6))
        clock[0] += 0.05

    dash._dashboard_sync_loop(
        stop=stop, interval=interval, run_iteration=run_iteration,
        monotonic=lambda: clock[0],
        sleep=lambda d: clock.__setitem__(0, clock[0] + d),
        between_ticks=between_ticks, between_ticks_spacing=spacing, **extra,
    )
    assert steps == [], steps
    assert starts == [0.0, round(work + max(interval, work), 6)]


def test_a_catch_up_steps_cpu_funds_the_next_admission(monkeypatch):
    """#862 §1 F1.4: the step's actual thread CPU is charged against the
    slot's allowance with the refresh's, so a 0.2 s step leaves too little of
    a 0.3 s allowance for another. Detects: catch-up CPU that no admission
    sees (steps run back to back however much the slot has spent)."""
    dash = _dash()
    cpu = _fake_thread_time(monkeypatch)
    clock = [0.0]
    stop = threading.Event()
    starts, steps = [], []

    def run_iteration():
        starts.append(round(clock[0], 6))
        if len(starts) >= 2:
            stop.set()
        clock[0] += 1.0
        cpu[0] += 1.2          # 6 s slot: 0.25 * 6 - 1.2 = 0.3 s allowance

    def between_ticks():
        steps.append(round(clock[0], 6))
        clock[0] += 0.1
        cpu[0] += 0.2

    dash._dashboard_sync_loop(
        stop=stop, interval=5.0, run_iteration=run_iteration,
        monotonic=lambda: clock[0],
        sleep=lambda d: clock.__setitem__(0, clock[0] + d),
        between_ticks=between_ticks, between_ticks_spacing=0.25,
    )
    assert starts == [0.0, 6.0]
    assert steps == [1.25], steps


def test_catch_up_cpu_is_charged_once_to_the_record_whose_period_spans_it(
        monkeypatch):
    """#862 §1 F1.4: an admitted step between two publications charges its
    actual thread CPU to the main-duty series exactly once, on the tick
    record whose backward `period_ns` contains it, and books it for the
    step's next admission. A busy `sync_lock` charges nothing and does not
    block. Detects: catch-up CPU invisible to the combined-duty gate (tick
    records count only the tick's own thread CPU), or a charge on the
    record before or after the one whose period it ran in."""
    dash = _dash()
    import _lib_cpu_pacer
    import _lib_tick_stats as ts
    import _cctally_read_model_owner as rm
    assert dash._lib_tick_stats is ts and dash._lib_cpu_pacer is _lib_cpu_pacer
    cpu = _fake_thread_time(monkeypatch)
    admitted = []
    monkeypatch.setattr(_lib_cpu_pacer, "admit_owner",
                        lambda seconds, op="owner": admitted.append(
                            (op, seconds)) or 0.0)
    monkeypatch.setattr(rm, "catch_up_pending", lambda: True)

    def owner_tick():
        cpu[0] += 0.2

    monkeypatch.setattr(rm, "owner_tick", owner_tick)
    ts.reset_for_tests()
    clock_ns = [0]

    def publish_tick():
        tick = ts.begin_tick(monotonic_ns=lambda: clock_ns[0],
                             thread_time_ns=lambda: 1_000_000)
        clock_ns[0] += 1_000_000_000
        tick.finish(published_ns=clock_ns[0], published_at="t")

    lock = threading.Lock()
    step = dash._make_read_model_catch_up_step(sync_lock=lock)
    try:
        publish_tick()                      # A
        step()                              # runs between A and B
        with lock:
            step()                          # busy: no tick, no charge
        publish_tick()                      # B: its period spans the step
        publish_tick()                      # C
        records = ts.snapshot().records
    finally:
        ts.reset_for_tests()
    assert [r.catch_up_cpu_ns for r in records] == [0, 200_000_000, 0]
    assert records[1].period_ns == 1_000_000_000
    assert [seconds for op, seconds in admitted if op == "catch-up"][1] == (
        pytest.approx(0.2)), admitted


def test_an_out_of_tick_publish_charges_its_sizing_walk_once(monkeypatch):
    """#862 §1 F1.1, F1.4: `SSEHub.publish` sizes every snapshot once on
    the publishing thread. A publish outside an open tick record (the
    activity, rebuilding, settle and capture-batch publishes) charges that
    walk's thread CPU to main duty exactly once, on the tick record whose
    backward `period_ns` contains it; a publish inside a tick is already in
    that tick's `cpu_ns` and charges nothing more. Detects: the sizing CPU
    F1.1 moved from request threads onto the publishing thread falling
    outside every main-duty record, so the combined-duty gate misses it."""
    dash = _dash()
    import _lib_tick_stats as ts
    assert dash._lib_tick_stats is ts
    cpu = _fake_thread_time(monkeypatch)

    def sizing(snapshot, *, now_utc, monotonic_now):
        cpu[0] += 0.3  # the walk's known CPU cost
        return None

    monkeypatch.setattr(dash, "_snapshot_wire_bound", sizing)
    hub = dash.SSEHub()
    ts.reset_for_tests()
    clock_ns = [0]

    def publish_tick(inside=False):
        tick = ts.begin_tick(monotonic_ns=lambda: clock_ns[0],
                             thread_time_ns=lambda: 1_000_000)
        if inside:
            hub.publish(object())          # inside the tick: its own cpu_ns
        clock_ns[0] += 1_000_000_000
        tick.finish(published_ns=clock_ns[0], published_at="t")

    try:
        publish_tick()                      # A
        hub.publish(object())               # outside every tick record
        # A request thread's publish (`_handle_post_sync`) is that route's
        # `requestCpu`, never main duty: charging it too would double-count.
        dash._REQUEST_CPU_LOCAL.route = "sync"
        try:
            hub.publish(object())
        finally:
            dash._REQUEST_CPU_LOCAL.route = None
        publish_tick(inside=True)           # B: its period spans it
        publish_tick()                      # C
        records = ts.snapshot().records
    finally:
        ts.reset_for_tests()
    assert [r.catch_up_cpu_ns for r in records] == [0, 300_000_000, 0]
    assert records[1].period_ns == 1_000_000_000


# ── #862 §1 F3.10 (Q11): accelerated catch-up while a backlog progresses ─────


class _CatchUpWorld:
    """The production catch-up step (`_make_read_model_catch_up_step`) in
    the production loop on one virtual clock the CPU pacer sleeps on: the
    owner tick is a fake of known wall time and thread CPU, the backlog
    stays pending, and every step attempt, owner tick and admission is
    recorded."""

    def __init__(self, monkeypatch, *, tick_wall=0.4, tick_cpu=0.12):
        self.dash = _dash()    # first: loading the script re-imports these
        import _lib_cpu_pacer
        import _lib_tick_stats as ts
        import _cctally_read_model_owner as rm
        self.pacer_mod = _lib_cpu_pacer
        self.sim = _PacerSim()
        self.pacer = self.sim.pacer()
        monkeypatch.setattr(_lib_cpu_pacer, "PACER", self.pacer)
        self.cpu = _fake_thread_time(monkeypatch)
        self.ts = ts
        ts.reset_for_tests()
        monkeypatch.setattr(rm, "catch_up_pending", lambda: True)
        monkeypatch.setattr(rm, "last_tick_advanced", lambda: True,
                            raising=False)
        self.tick_wall, self.tick_cpu = tick_wall, tick_cpu
        self.ticks, self.attempts, self.inside = [], [], []
        monkeypatch.setattr(rm, "owner_tick", self._owner_tick)
        self.lock = threading.Lock()
        step = self.dash._make_read_model_catch_up_step(sync_lock=self.lock)

        def between_ticks(**kwargs):
            self.attempts.append((round(self.sim.t, 6),
                                  bool(kwargs.get("accelerated"))))
            try:
                return step(**kwargs)
            finally:
                self.returns.append(round(self.sim.t, 6))

        progressing = getattr(step, "progressing", None)
        if progressing is not None:
            between_ticks.progressing = progressing
        self.between_ticks = between_ticks
        self.returns = []

    def _owner_tick(self):
        self.ticks.append(round(self.sim.t, 6))
        for hook in self.inside:
            hook(len(self.ticks))
        self.sim.t += self.tick_wall
        self.cpu[0] += self.tick_cpu

    def owner_admission(self):
        return self.pacer.stats()["admission"][self.pacer_mod.OWNER]

    def run(self, run_iteration, *, interval, **kwargs):
        self.dash._dashboard_sync_loop(
            stop=kwargs.pop("stop"), interval=interval,
            run_iteration=run_iteration,
            monotonic=lambda: self.sim.t, sleep=self.sim.sleep,
            between_ticks=self.between_ticks, between_ticks_spacing=1.0,
            **kwargs)

    def charged_ns(self):
        return self.ts.snapshot().pending_catch_up_cpu_ns


def _two_slot_refresh(world, stop, starts, *, work=1.0, refresh_cpu=0.3):
    def run_iteration(**_kw):
        starts.append(round(world.sim.t, 6))
        if len(starts) >= 2:
            stop.set()
        world.sim.t += work
        world.cpu[0] += refresh_cpu
    return run_iteration


def test_catch_up_returns_to_its_next_step_sooner_while_the_backlog_progresses(
        monkeypatch):
    """#862 §1 F3.10 (Q11): D-R3B measured catch-up bound by the loop's 1 s
    return-to-start spacing (2.40 steps per 5.42 s slot, 5.3 % duty against
    the 0.25 allowance, none of 474 slots out of allowance), so the
    dashboard reached both heads at 1.28x the control. With a 5.5 s slot, a
    refresh returning at 1.0 s and funded steps of 400 ms wall and 120 ms
    CPU, the 1 s spacing fits two steps; while the backlog progresses and
    the pacer is quiet the steps start 250 ms after the refresh's actual
    return and after each step's return, every whole 750 ms window ends by
    the deadline, each step is a funded owner tick, and each step's thread
    CPU is charged exactly once. Detects: the 1 s spacing kept while the
    backlog is progressing (catch-up left most of the funded slot idle)."""
    world = _CatchUpWorld(monkeypatch)
    stop = threading.Event()
    starts = []
    world.run(_two_slot_refresh(world, stop, starts), interval=4.5,
              stop=stop)
    assert starts == [0.0, 5.5], starts
    first = [at for at, _acc in world.attempts if at < 5.5]
    assert len(world.ticks) >= 4, world.attempts
    assert first[0] == pytest.approx(1.25), world.attempts
    for prior_return, at in zip(world.returns, first[1:]):
        assert at == pytest.approx(prior_return + 0.25), (
            world.attempts, world.returns)
    window = world.dash._CATCH_UP_STEP_WINDOW_SECONDS
    assert all(at + window <= 5.5 + 1e-9 for at in first), first
    assert world.ticks == first, "an admitted step did not tick"
    admission = world.owner_admission()
    assert admission["unfunded"] == 0, admission
    assert world.charged_ns() == round(len(world.ticks) * 0.12 * 1e9), (
        world.charged_ns(), len(world.ticks))


@pytest.mark.parametrize("case", ["allowance", "slot", "due_refresh", "lock",
                                  "unfunded", "parked"])
def test_accelerated_catch_up_yields_and_charges_exactly(monkeypatch, case):
    """#862 §1 F3.10 (Q11): the shorter spacing spends only the funded,
    windowed, uncontended slot. A spent allowance (the refresh's CPU is the
    slot's whole 0.25) and a slot too short for one 750 ms window admit no
    owner tick; a refresh requested inside a step starts at that step's
    return with no further step; a busy `sync_lock` and an accelerated step
    whose pacer grant timed out unfunded each yield without ticking, and
    the next attempt comes the 1 s retry after the return of the refresh
    (or step) the yielded attempt followed, the cadence without
    acceleration, so a yield never slows catch-up; a delivery that
    an install parked gets its turn before the next accelerated step's
    announcement closes the gate again. Each case's charge is exactly the
    thread CPU of the owner ticks it ran. Detects: acceleration spending CPU
    the allowance, the window, the request floor or the lock does not fund,
    an unfunded grant run as an accelerated tick, a contended step retried
    every 250 ms, a yielded accelerated attempt that delays the next step
    past the unaccelerated cadence, or a second announcement that re-parks a delivery before
    its turn."""
    world = _CatchUpWorld(monkeypatch)
    stop = threading.Event()
    starts = []
    kwargs = {"stop": stop}
    interval, work, refresh_cpu = 4.5, 1.0, 0.3
    if case == "allowance":
        refresh_cpu = 0.25 * 5.5          # the slot's whole allowance
    elif case == "slot":
        interval, work = 0.4, 0.2         # 0.6 s slot: no 0.75 s window fits
    elif case == "due_refresh":
        pending = [False]
        batches = []

        def capture_batch():
            pending[0] = False
            batches.append(len(batches) + 1)
            return (batches[-1], False)

        def request_inside_second(n):
            if n == 2:
                pending[0] = True
        world.inside.append(request_inside_second)
        kwargs.update(pending_request=lambda: pending[0],
                      capture_batch=capture_batch,
                      settle=lambda *a, **k: None)
    elif case == "lock":
        assert world.lock.acquire(blocking=False)
    elif case == "unfunded":
        def burst_at_refresh_return(**_kw):
            starts.append(round(world.sim.t, 6))
            if len(starts) >= 2:
                stop.set()
            world.sim.t += work
            world.cpu[0] += refresh_cpu
            if len(starts) == 1:
                # A request burst granted as the refresh returns: the next
                # owner admission cannot be funded within its deadline.
                p = world.pacer
                with p._arbiter:
                    p._bookings.append(world.pacer_mod._Booking(
                        world.pacer_mod.REQUEST, "burst", "", 50.0,
                        world.sim.t, -1, True))
    elif case == "parked":
        import _lib_dashboard_json
        gate = _lib_dashboard_json.DeliveryGate()
        order, threads = [], []

        def deliver():
            gate.enter()
            order.append("delivery resumed")
            gate.exit()

        def install(n):
            assert gate.begin_install(("tick", n))
            if n == 1:
                assert gate.announce(allowance=1.0)
                delivery = threading.Thread(target=deliver)
                delivery.start()
                threads.append(delivery)
                deadline = time.monotonic() + 5.0
                while gate._parked == 0 and time.monotonic() < deadline:
                    time.sleep(0.001)
                assert gate._parked == 1, "non-vacuity: a delivery parked"
                gate.reopen()
                assert gate.end_install() is True
                return
            if n == 2:
                order.append("announce" if gate.announce(allowance=1.0)
                             else "withdrawn")
                gate.reopen()
            gate.end_install()
        world.inside.append(install)
    run_iteration = (burst_at_refresh_return if case == "unfunded" else
                     _two_slot_refresh(world, stop, starts, work=work,
                                       refresh_cpu=refresh_cpu))
    world.run(run_iteration, interval=interval, **kwargs)
    if case == "parked":
        for delivery in threads:
            delivery.join(5.0)
    deadline = work + max(interval, work)
    if case in ("allowance", "slot"):
        assert world.ticks == [], world.attempts
        assert starts == [0.0, round(deadline, 6)], starts
    elif case == "due_refresh":
        assert len(world.ticks) == 2, world.attempts
        assert starts == [0.0, world.returns[1]], (starts, world.returns)
    elif case == "lock":
        # The yielded accelerated attempt's retry keeps the 1 s cadence of
        # the refresh it followed; every later retry is 1 s after the
        # contended attempt before it, never 250 ms.
        assert world.ticks == [] and len(world.attempts) >= 3, world.attempts
        assert world.attempts[0][1] is True, world.attempts
        assert world.attempts[1][0] == pytest.approx(work + 1.0), (
            world.attempts, world.returns)
        for prior_return, (at, accelerated) in zip(world.returns[1:],
                                                   world.attempts[2:]):
            assert at >= prior_return + 1.0 - 1e-9, world.attempts
        assert not any(acc for _at, acc in world.attempts[1:]), world.attempts
    elif case == "unfunded":
        assert world.attempts[0][1] is True, world.attempts
        assert world.ticks and world.ticks[0] > world.attempts[0][0], (
            "an unfunded accelerated grant ticked", world.attempts,
            world.ticks)
        assert world.owner_admission()["unfunded"] >= 1
        # Its retry is the 1 s retry after the refresh's return, the cadence
        # without acceleration, not 1 s after the 250 ms the unfunded
        # admission waited: an unfunded attempt never slows catch-up.
        assert world.returns[0] > world.attempts[0][0], (
            "non-vacuity: the unfunded admission waited", world.returns)
        assert world.attempts[1][0] == pytest.approx(starts[0] + work + 1.0), (
            world.attempts, world.returns)
        assert world.attempts[1][1] is False, world.attempts
    elif case == "parked":
        assert world.attempts[1][1] is True, world.attempts
        assert order == ["delivery resumed", "announce"], order
    assert world.charged_ns() == round(len(world.ticks) * 0.12 * 1e9), (
        world.charged_ns(), world.ticks)
