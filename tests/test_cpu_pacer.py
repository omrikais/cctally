"""#862 Task B: the process-wide CPU pacer (`bin/_lib_cpu_pacer.py`).

The #857 gate reads the maximum sampled macOS ``ps %cpu`` of the dashboard
(<= 50). One owner thread spending more than ~1 s of CPU contiguously reads
~80 (M2). These tests pin, on a virtual clock, what the pacer must guarantee
for that gate to hold: a paced CPU-bound owner stays under the ceiling, an
unpaceable segment can be reserved for, a writer region never sleeps, and a
unit cannot be starved.

The virtual reading is the decayed CPU average with the kernel's time
constant. That is the model the calibration on the full-size runner measured
(`docs/superpowers/specs/862-task-a/m2-addendum-owner-cpu.md`): paced on it at
a target ``t``, real ``ps`` peaked at ``t`` + ~0.02 (1 ms between checkpoints)
and ``t`` + ~0.07 (30 ms).
"""
from __future__ import annotations

import math
import pathlib
import sqlite3
import sys
import threading

import pytest

_BIN = pathlib.Path(__file__).resolve().parents[1] / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

import _lib_cpu_pacer as pacer_mod  # noqa: E402


class _Sim:
    """A virtual process: ``work(d)`` runs one thread for ``d`` seconds,
    ``sleep(d)`` idles it. ``other_rate`` is CPU other threads burn per wall
    second (counted by ``process_time`` and seen by ``ps``)."""

    STEP = 0.001

    def __init__(self, *, other_rate=0.0):
        self.t = 0.0
        self.cpu = 0.0
        self.other_rate = other_rate
        self._avg = 0.0
        self.max_reading = 0.0

    def _advance(self, d, running):
        rate = (1.0 if running else 0.0) + self.other_rate
        while d > 0:
            step = min(d, self.STEP)
            keep = math.exp(-step / pacer_mod.DECAY_TAU_SECONDS)
            self._avg = self._avg * keep + rate * (1.0 - keep)
            self.t += step
            self.cpu += rate * step
            d -= step
            self.max_reading = max(self.max_reading, self._avg)

    def work(self, d):
        self._advance(d, True)

    def sleep(self, d):
        self._advance(d, False)

    def pacer(self, **kw):
        p = pacer_mod.CpuPacer(monotonic=lambda: self.t,
                               cpu_clock=lambda: self.cpu,
                               sleep=self.sleep, **kw)
        p.armed = True
        return p


def _run(sim, pacer, cpu_seconds, step, *, unit="unit"):
    done = 0.0
    with pacer.owner_unit(unit) as record:
        while done < cpu_seconds - 1e-12:
            sim.work(step)
            done += step
            pacer.pace()
    return record


@pytest.mark.parametrize("step", [0.001, 0.030])
def test_paced_cpu_bound_owner_stays_under_the_gate_ceiling(step):
    # Detects the M2 breach: a 1.5 s contiguous refresh burst read 77-81.
    # Checkpoints every 1 ms (progress handler) or after an unpaceable
    # 30 ms C call both keep the reading well under 0.50.
    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    record = _run(sim, p, 1.5, step)
    assert sim.max_reading <= 0.45, sim.max_reading
    # It still finishes, at about the band's average duty.
    assert 1.5 / sim.t >= 0.20
    assert record.paused == pytest.approx(sim.t - 1.5, abs=1e-6)


def test_paced_bursts_are_long_enough_to_keep_the_clock_up():
    # Measured on the full-size runner (Apple M4 Pro, addendum): the same
    # SQLite work run as 2 ms bursts at one-third duty cost 6.3x its flat-out
    # CPU, 20 ms bursts 3.0x and 100 ms bursts 1.5x (the performance
    # controller clocks down a thread that sleeps often). A band so narrow
    # that the owner pauses every ~10 ms of CPU spent 3.5x the CPU of the
    # work, inflating the idle and duty limits it is meant to protect. The
    # pacer must run in bursts of several tens of milliseconds.
    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    record = _run(sim, p, 1.5, 0.001)
    assert record.pauses > 0
    assert 1.5 / record.pauses >= 0.05, record.pauses


def test_unpaced_burst_breaches_the_ceiling():
    # The control: the same burst without checkpoints reads ~1.0.
    sim = _Sim()
    sim.work(1.5)
    assert sim.max_reading > 0.9


def test_unit_budget_bounds_the_added_wall_time_and_never_starves():
    # Another thread pins the process at 100 %: an owner that waited for it
    # to fall would never run. The unit's total pause is bounded and the unit
    # completes.
    sim = _Sim(other_rate=1.0)
    p = sim.pacer(unit_budget=0.5)
    record = _run(sim, p, 0.4, 0.002)
    assert record.paused <= 0.5 + 1e-9
    assert sim.t <= 0.4 + 0.5 + 1e-6
    assert p.exhausted_units == 1


def test_writer_region_never_sleeps():
    # A pause inside a writer transaction or under a writer flock would hold
    # the lock (D4: <= 50 ms per projector transaction).
    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    with p.owner_unit():
        sim.work(1.0)
        with p.held():
            before = sim.t
            assert p.pace() == 0.0
            assert p.auto_pace(lambda: True) == 0.0
            assert sim.t == before
        assert p.pace() > 0.0


def test_automatic_checkpoints_pace_only_in_a_safe_region():
    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    with p.owner_unit():
        sim.work(1.0)
        assert p.auto_pace(None) == 0.0
        assert p.auto_pace(lambda: False) == 0.0
        assert p.auto_pace(lambda: 1 / 0) == 0.0      # unknown is unsafe
        with p.safe_region():
            assert p.auto_pace(None) > 0.0
        sim.work(1.0)
        assert p.auto_pace(lambda: True) > 0.0


def test_unenrolled_or_unarmed_threads_never_pace():
    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    sim.work(1.0)
    assert p.pace() == 0.0                            # not enrolled
    p.armed = False
    with p.owner_unit():
        assert p.pace() == 0.0


def test_progress_handler_checkpoints_a_query_session_statement(tmp_path,
                                                                monkeypatch):
    # A long reader statement is paced from inside SQLite: every query
    # session connection carries the handler (it is mode=ro under the query
    # authorizer, so it can never hold a write).
    from tests._script_loader import load_script_module
    load_script_module()
    import _cctally_store_access as store_access
    path = tmp_path / "cache.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t(x)")
        conn.executemany("INSERT INTO t VALUES (?)",
                         [(i,) for i in range(20000)])
    calls = []
    monkeypatch.setattr(pacer_mod, "_SAFE_PREDICATE", lambda: True)

    class _Fake:
        armed = True

        def enrolled(self):
            return True

        def auto_pace(self, safe):
            calls.append(threading.get_ident())
            return 0.0

    monkeypatch.setattr(pacer_mod, "PACER", _Fake())
    conn = store_access._connect_ro("cache", path, "interactive", "t")
    try:
        conn.execute(
            "SELECT count(*) FROM t a, t b WHERE a.x < 30 AND b.x < 2000"
        ).fetchone()
    finally:
        conn.close()
    assert calls
    # A process that never armed the pacer keeps the handler slot free.
    _Fake.armed = False
    calls.clear()
    conn = store_access._connect_ro("cache", path, "interactive", "t")
    try:
        conn.execute(
            "SELECT count(*) FROM t a, t b WHERE a.x < 30 AND b.x < 2000"
        ).fetchone()
    finally:
        conn.close()
    assert calls == []


def test_install_stays_unarmed_under_pytest(monkeypatch):
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "x")
    try:
        assert pacer_mod.install(lambda: True) is False
        assert pacer_mod.PACER.armed is False
        assert pacer_mod.install(lambda: True, under_test=True) is True
        assert pacer_mod.PACER.armed is True
    finally:
        pacer_mod.uninstall()
    assert pacer_mod.PACER.armed is False


@pytest.mark.parametrize("reserved", [False, True])
def test_reserve_before_an_unpaceable_segment_keeps_its_peak_down(reserved):
    # An ingest leg holds the cache writer flocks for ~100 ms, where no
    # checkpoint may sleep. Entering it from the paced steady state reads
    # above the ceiling; reserving the segment first lowers the start level
    # so the segment's own rise stays under it.
    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    with p.owner_unit():
        for _ in range(500):                      # 0.5 s paced, ~0.35
            sim.work(0.001)
            p.pace()
        sim.max_reading = 0.0
        if reserved:
            p.reserve(0.1)
        sim.work(0.1)                             # unpaceable, flock held
    if reserved:
        assert sim.max_reading <= 0.50, sim.max_reading
    else:
        assert sim.max_reading > 0.50, sim.max_reading


def test_reserving_a_segment_longer_than_the_exponential_range_waits_bounded():
    # Detects: a reservation for a segment of more than ~189 s of CPU (the
    # first full conversation sync of a full-size store) raising
    # OverflowError from exp(s / tau). The dashboard reserves each sync's
    # last cost before running it, so the error failed every later pass of
    # that rail before its sync ran, and the stored cost never changed: the
    # rail stayed wedged for the process's life (#862 I8i: every catch-up
    # pass of three full-size preparations logged "background sync failed:
    # OverflowError: math range error").
    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    with p.owner_unit() as record:
        for _ in range(500):                      # paced, ~0.35
            sim.work(0.001)
            p.pace()
        before = record.paused
        slept = p.reserve(400.0)
        # The longest wait any reservation may take: it seeks the floor.
        assert 0.0 < slept <= pacer_mod.MAX_RESERVE_SECONDS + 0.01
        assert record.paused - before == pytest.approx(slept)


def test_a_bounded_region_caps_the_pauses_inside_it():
    # The Claude discovery walk paces under the cache writer flock, which
    # hook processes wait on: its checkpoints may add at most the bound.
    sim = _Sim(other_rate=1.0)
    p = sim.pacer(unit_budget=10.0)
    with p.owner_unit() as record:
        with p.bounded(0.3):
            for _ in range(200):
                sim.work(0.002)
                p.pace()
                p.reserve(0.05)
        inside = record.paused
        assert inside <= 0.3 + 1e-9
        assert inside > 0.0
        # Outside the region the unit's own budget applies again.
        sim.work(0.01)
        assert p.pace() > 0.0


def _run_paced(sim, p, seconds, *, step=0.002, before=None):
    """Run a pinned owner for ``seconds`` of CPU inside one unit, calling
    ``before(p)`` first; returns the record and each pause (end time, length,
    whether it lay beyond the base budget)."""
    pauses = []
    with p.owner_unit("refresh") as record:
        if before is not None:
            before(p)
        done = 0.0
        while done < seconds - 1e-12:
            sim.work(step)
            done += step
            prior = record.paused
            slept = p.pace()
            if slept:
                pauses.append((sim.t, slept, prior >= p.unit_budget - 1e-9))
    return record, pauses


def test_the_walk_unit_extension_is_bounded_and_granted_once():
    # #862 Task B (Codex Q1, change 3). Detects: the refresh unit that owes
    # the 120 s certificate walk running unpaced at 100 % once its 2.5 s
    # budget is spent (M6 W4b; I8u's traced expiry ticks reached 71-138
    # legal checkpoints with the budget spent and the reading above 0.35),
    # and an extension that could stretch a tick without bound. It is 1.0 s
    # once per unit; each extra wait is at most 250 ms and ends by the
    # unit's start + 5 s; target and resume are unchanged.
    assert (pacer_mod.WALK_EXTENSION_SECONDS,
            pacer_mod.WALK_EXTENSION_DEADLINE_SECONDS) == (1.0, 5.0)
    assert (pacer_mod.TARGET_FRACTION, pacer_mod.RESUME_FRACTION,
            pacer_mod.UNIT_PAUSE_BUDGET_SECONDS) == (0.35, 0.12, 2.5)
    sim = _Sim(other_rate=1.0)
    plain, _ = _run_paced(sim, sim.pacer(), 3.0)
    assert plain.paused == pytest.approx(2.5, abs=1e-6)

    sim = _Sim(other_rate=1.0)
    p = sim.pacer()
    record, pauses = _run_paced(sim, p, 3.0, before=lambda p: (
        p.extend(1.0, within=5.0), p.extend(1.0, within=5.0)))
    assert record.paused == pytest.approx(3.5, abs=1e-6)
    extra = [row for row in pauses if row[2]]
    assert extra and max(length for _end, length, _x in extra) <= 0.25 + 1e-9
    assert record.ran_out["reason"] == "budget"
    assert p.stats()["extendedUnits"] == 1

    # The deadline binds first: every extra wait ends by start + 5 s.
    sim = _Sim(other_rate=1.0)
    p = sim.pacer()

    def late(p):
        sim.work(2.2)          # the unit's base budget runs out late

    record, pauses = _run_paced(sim, p, 3.0, before=lambda p: (
        p.extend(1.0, within=5.0), late(p)))
    assert max(end for end, _l, beyond in pauses if beyond) <= 5.0 + 1e-6
    assert 2.5 < record.paused < 3.5
    assert record.ran_out["reason"] == "deadline"
    assert record.ran_out["atS"] >= 5.0 - 1e-6


def test_the_walk_extension_is_never_spent_under_a_lock():
    # Detects: the extension sleeping where another process waits on this
    # thread (a writer flock, whose discovery keeps its own 0.5 s bound) or
    # inside a writer transaction.
    sim = _Sim(other_rate=1.0)
    p = sim.pacer()
    with p.owner_unit("refresh") as record:
        p.extend(1.0, within=5.0)
        while record.paused < p.unit_budget - 1e-9:
            sim.work(0.002)
            p.pace()
        sim.work(0.01)
        with p.held():
            assert p.pace() == 0.0
            assert p.reserve(0.1) == 0.0
        with p.bounded(pacer_mod.LOCKED_PAUSE_BUDGET_SECONDS):
            assert p.pace() == 0.0
            assert p.reserve(0.1) == 0.0
        assert p.auto_pace(None) == 0.0
        sim.work(0.01)                              # past the check interval
        assert p.auto_pace(lambda: True) > 0.0      # a legal checkpoint
        assert record.ran_out is None


def test_the_tick_grants_the_extension_only_for_an_expired_certificate(
        monkeypatch, tmp_path):
    # Detects: the extension reaching ticks that owe no walk (every other
    # refresh keeps its 2.5 s), or a walk tick that never receives it. One
    # grant serves both providers and the following build.
    from types import SimpleNamespace
    import datetime as dt
    from conftest import load_script, redirect_paths

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    frontier_mod = ns["_load_sibling"]("_lib_ingest_frontier")
    pacer = ns["_load_sibling"]("_lib_cpu_pacer")
    stats = SimpleNamespace(full_walk_complete=False)
    monkeypatch.setitem(ns, "sync_cache", lambda *a, **k: stats)
    monkeypatch.setitem(ns, "sync_codex_cache", lambda *a, **k: stats)
    monkeypatch.setitem(ns, "_tui_build_snapshot",
                        lambda **kwargs: ns["_empty_dashboard_snapshot"]())
    reasons = {}
    monkeypatch.setattr(
        frontier_mod.DashboardIngestFrontier, "plan_provider",
        lambda self, provider, conn, **kw: frontier_mod.FrontierPlan(
            provider, "full", reason=reasons[provider]))
    grants = []
    real_extend = pacer.PACER.extend
    monkeypatch.setattr(pacer.PACER, "extend",
                        lambda seconds, *, within: grants.append(
                            (seconds, within)) or real_extend(
                                seconds, within=within))

    class Hub:
        def publish(self, snapshot):
            pass

    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    locked = ns["_make_run_sync_now_locked"](
        ref=ref, hub=Hub(),
        pinned_now=dt.datetime(2026, 9, 4, tzinfo=dt.timezone.utc),
        display_tz_pref_override="utc")
    for claude, codex, expected in (
            ("unseeded", "activity", 0),
            ("certificate_expired", "certificate_expired", 1),
            ("activity", "certificate_expired", 1)):
        reasons.update(claude=claude, codex=codex)
        grants.clear()
        with pacer.PACER.owner_unit("refresh") as unit:
            locked(skip_sync=False)
        assert bool(grants) == bool(expected), (claude, codex, grants)
        assert unit.extension == (1.0 if expected else 0.0)
        assert all(g == (1.0, 5.0) for g in grants)


def test_a_tick_books_an_unmeasured_sync_by_its_mode(monkeypatch, tmp_path):
    # Detects (I8z): a refresh tick's provider sync of a mode this process
    # has not measured yet (the startup sync, the first certificate walk, the
    # first targeted sync) reported as nothing inside `sync_lock`, so the
    # requests and the conversation owner queue against a booking sized for
    # a targeted tick while a full walk runs; once measured, the measured
    # CPU is what the next sync of that mode books.
    from types import SimpleNamespace
    import datetime as dt
    from conftest import load_script, redirect_paths

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    frontier_mod = ns["_load_sibling"]("_lib_ingest_frontier")
    pacer = ns["_load_sibling"]("_lib_cpu_pacer")
    stats = SimpleNamespace(full_walk_complete=False)
    monkeypatch.setitem(ns, "sync_cache", lambda *a, **k: stats)
    monkeypatch.setitem(ns, "sync_codex_cache", lambda *a, **k: stats)
    monkeypatch.setitem(ns, "_tui_build_snapshot",
                        lambda **kwargs: ns["_empty_dashboard_snapshot"]())
    modes = {}
    monkeypatch.setattr(
        frontier_mod.DashboardIngestFrontier, "plan_provider",
        lambda self, provider, conn, **kw: frontier_mod.FrontierPlan(
            provider, modes[provider], reason="unseeded"))
    booked = []
    monkeypatch.setattr(pacer, "reserve", lambda seconds: booked.append(
        seconds))

    class Hub:
        def publish(self, snapshot):
            pass

    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    locked = ns["_make_run_sync_now_locked"](
        ref=ref, hub=Hub(),
        pinned_now=dt.datetime(2026, 9, 4, tzinfo=dt.timezone.utc),
        display_tz_pref_override="utc")
    modes.update(claude="full", codex="targeted")
    locked(skip_sync=False)
    assert booked == [pacer.cold_cost("full"), pacer.cold_cost("targeted")]
    assert pacer.cold_cost("full") > pacer.COLD_BURST_CPU_SECONDS
    booked.clear()
    locked(skip_sync=False)
    assert len(booked) == 2
    assert all(0.0 <= s < pacer.COLD_BURST_CPU_SECONDS for s in booked), booked


@pytest.mark.skipif(sys.platform != "darwin", reason="libproc reading")
def test_live_thread_reading_follows_ps_construction():
    # H4 (M2): the harness's debug polls ran ~38 % of a core in request
    # threads that exit between `ps` samples. `ps` sums the decayed rates of
    # the LIVE threads only; a reading that kept an exited thread's CPU would
    # throttle the owners for CPU the gate cannot see.
    import hashlib
    import time

    read = pacer_mod._darwin_live_thread_rate()
    assert read is not None

    def burn(seconds):
        end = time.thread_time() + seconds
        while time.thread_time() < end:
            hashlib.sha256(b"x" * 4096).digest()

    worker = threading.Thread(target=burn, args=(0.3,))
    worker.start()
    time.sleep(0.15)
    assert read() > 0.2                 # a live worker counts
    worker.join()
    # The kernel tears an exited thread down just after `join` returns (and
    # `ps` sees it until then too); the reading comes after.
    time.sleep(0.3)
    assert read() < 0.1                 # an exited one drops out
    read()
    t0 = time.monotonic()
    burn(0.3)                           # this live thread
    value = read()
    dt = time.monotonic() - t0
    expected = 0.3 / dt * (1 - math.exp(-dt / pacer_mod.DECAY_TAU_SECONDS))
    assert value == pytest.approx(expected, abs=0.15)
    assert value > 0.2


@pytest.mark.skipif(sys.platform != "darwin", reason="libproc reading")
def test_the_libproc_readers_hold_the_gil_across_each_call(monkeypatch):
    # #862 M3: the reading made one GIL-releasing ctypes call per thread
    # (~90 at 45 threads), and each release handed the GIL to a CPU-bound
    # Python thread for up to a switch interval: p95 35 ms per reading with
    # one busy thread, so a pause's 5 ms quantum became tens of
    # milliseconds and every reading convoyed the busy owner. The libproc
    # calls are microseconds each and are made holding the GIL. Detects: a
    # reader whose libproc calls release the GIL, asserted on the call's own
    # flag (ctypes' FUNCFLAG_PYTHONAPI: called holding the GIL), not on a
    # wall-clock latency a loaded runner stretches (#862 F7).
    import ctypes

    loaded = []
    for name in ("PyDLL", "CDLL"):
        def load(*args, _factory=getattr(ctypes, name), **kwargs):
            lib = _factory(*args, **kwargs)
            loaded.append(lib)
            return lib
        monkeypatch.setattr(ctypes, name, load)
    readers = (pacer_mod._darwin_live_thread_rate(),
               pacer_mod._darwin_thread_cpu())
    assert all(reader is not None for reader in readers)
    libproc = [lib for lib in loaded if "libproc" in str(lib._name)]
    assert len(libproc) == len(readers), loaded
    for lib in libproc:
        assert lib.proc_pidinfo._flags_ & ctypes._FUNCFLAG_PYTHONAPI, lib


# ── #862 Task B (Codex Q2): the process-wide admission arbiter ─────────────
#
# M7 (`docs/superpowers/specs/862-task-a/m7-diagnostic.md`): outside the 120 s
# walk every sample above 50 was two or three threads' bursts landing
# together, each inside its own unit budget, so per-unit pacing never saw
# the sum. These pin the arbiter that makes each finite burst book its
# headroom first.

def _foreign(p, cpu, *, cls=pacer_mod.REQUEST, at=None):
    """A booking held by another thread (``thread`` -1), granted now."""
    booking = pacer_mod._Booking(cls, "foreign", "", cpu,
                                 p._monotonic() if at is None else at, -1,
                                 True)
    with p._arbiter:
        p._bookings.append(booking)
    return booking


def _real_pacer():
    p = pacer_mod.CpuPacer(reading=lambda: 0.0)
    p.armed = True
    return p


def test_two_waiters_are_never_granted_the_same_funded_headroom(monkeypatch):
    # Detects: two request bursts both admitted against one reading (the
    # check and the booking not under one lock, or the booked credit left
    # out of the reading), the overlap M7 measured at 54-76 points.
    monkeypatch.setattr(pacer_mod, "ADMISSION_DEADLINE_SECONDS", 5.0)
    p = _real_pacer()
    p._costs[("op", "")] = 0.1      # rise ~0.31; level floor 0.05
    blocker = _foreign(p, 10.0)
    grants = []
    start = threading.Barrier(3)

    def waiter():
        start.wait()
        with p.admit("op") as booking:
            grants.append((p._monotonic(), booking.funded))
            import time as _t
            _t.sleep(0.3)

    threads = [threading.Thread(target=waiter) for _ in range(2)]
    for t in threads:
        t.start()
    start.wait()
    import time as _t
    _t.sleep(0.05)                   # both are queued behind the blocker
    p._reconcile(blocker, None)
    for t in threads:
        t.join(5)
    assert len(grants) == 2 and all(funded for _at, funded in grants)
    first, second = sorted(at for at, _f in grants)
    # The second is funded only once the first's booked rise has been
    # shown (~87 ms for 0.1 s of CPU against the 0.05 level), not at once.
    assert second - first >= 0.07, (first, second)


def test_grants_alternate_between_classes_and_are_fifo_within_each(
        monkeypatch):
    # Detects: owners starving requests (or the reverse) while both wait, and
    # a later waiter of a class overtaking an earlier one.
    monkeypatch.setattr(pacer_mod, "ADMISSION_DEADLINE_SECONDS", 5.0)
    p = _real_pacer()
    p._costs.update({(name, ""): 0.001 for name in ("r1", "r2", "o1", "o2")})
    blocker = _foreign(p, 10.0)
    p._last_class = pacer_mod.REQUEST
    order = []
    book = p._book_locked

    def recording(cls, op, *args):
        order.append(op)                 # under the arbiter lock
        return book(cls, op, *args)

    p._book_locked = recording

    def waiter(name, cls):
        with p.admit(name, cls=cls):
            pass

    import time as _t
    threads = []
    for name, cls in (("r1", pacer_mod.REQUEST), ("o1", pacer_mod.OWNER),
                      ("r2", pacer_mod.REQUEST), ("o2", pacer_mod.OWNER)):
        t = threading.Thread(target=waiter, args=(name, cls))
        t.start()
        threads.append(t)
        _t.sleep(0.02)               # enqueue in this order
    p._reconcile(blocker, None)
    for t in threads:
        t.join(5)
    assert order == ["o1", "r1", "o2", "r2"], order


def test_credit_is_reconciled_on_completion_exception_and_cancellation():
    # Detects: a booking left behind (its headroom lost for the process's
    # life) by an operation that raised, or by a waiter cancelled in the
    # queue; and an operation's size never learned from its thread CPU.
    p = _real_pacer()
    with p.admit("op"):
        assert len(p._bookings) == 1
    assert p._bookings == [] and p.credit() == 0.0
    assert ("op", "") in p._costs          # measured, replaces the cold one
    with pytest.raises(RuntimeError):
        with p.admit("op"):
            raise RuntimeError("route failed")
    assert p._bookings == []

    sim = _Sim()
    q = sim.pacer()

    def cancel(_d):
        raise KeyboardInterrupt

    q._sleep = cancel
    _foreign(q, 10.0)
    with pytest.raises(KeyboardInterrupt):
        with q.admit("op"):
            pass
    assert not q._queues[pacer_mod.REQUEST]
    assert [b.op for b in q._bookings] == ["foreign"]


def test_the_deadline_covers_nested_admissions_and_unfunded_ones_count():
    # Detects: a logical operation waiting more than 250 ms in all (each
    # nested admission restarting the clock), and a deadline admission that
    # is not recorded (the overrun would be invisible).
    sim = _Sim()
    p = sim.pacer()
    _foreign(p, 100.0)                     # never funded
    with p.admit("outer") as outer:
        waited_outer = sim.t
        with p.admit("inner") as inner:
            pass
    assert waited_outer == pytest.approx(
        pacer_mod.ADMISSION_DEADLINE_SECONDS, abs=0.006)
    assert sim.t == pytest.approx(waited_outer)    # nothing left to wait
    assert not outer.funded and not inner.funded
    stats = p.stats()["admission"][pacer_mod.REQUEST]
    assert stats["unfunded"] == 2 and stats["nested"] == 1
    assert stats["maxWaitS"] <= pacer_mod.ADMISSION_DEADLINE_SECONDS + 0.006


def test_no_admission_waits_inside_a_store_scope():
    # Detects: an admission queueing while its thread holds sync_lock, a
    # writer flock, a transaction or an open store session, which would
    # stretch that hold by the wait.
    sim = _Sim()
    p = sim.pacer()
    _foreign(p, 100.0)
    for scope in (p.store_scope, p.held):
        with scope():
            with p.admit("op") as booking:
                assert booking is not None
    assert sim.t == 0.0
    assert p.stats()["admission"][pacer_mod.REQUEST]["inScope"] == 2


def test_owner_checkpoints_see_the_booked_credit():
    # Detects: owner `pace` and `reserve` deciding on the estimate alone, so
    # a paced owner runs into a request burst already granted (M7's
    # refresh + request peaks at 54-58), and an owner ignoring a request
    # that waits its turn.
    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    with p.owner_unit("refresh"):
        assert p.pace() == 0.0
        sim.work(0.01)
        assert p.reserve(0.02) == 0.0
    booking = _foreign(p, 1.0)
    with p.owner_unit("refresh"):
        sim.work(0.01)
        assert p.pace() > 0.0
        sim.work(0.01)
        assert p.reserve(0.02) > 0.0
    p._reconcile(booking, None)
    p._queues[pacer_mod.REQUEST].append(
        pacer_mod._Waiter(pacer_mod.REQUEST, 0.3, -1))
    with p.owner_unit("conversation") as unit:
        sim.work(0.01)
        assert p.pace() > 0.0                  # yields to the request
        assert unit.paused <= pacer_mod.MAX_PAUSE_PER_CALL_SECONDS + 1e-9


def test_an_owner_reservation_books_its_segment_until_the_next_checkpoint():
    # Detects: an owner's unpaceable segment invisible to request
    # admissions (they would be granted into it), or its booking never
    # released.
    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    with p.owner_unit("conversation") as unit:
        p.reserve(0.3)
        assert unit.booking is not None and unit.booking.cpu == 0.3
        assert p._bookings == [unit.booking]
        sim.work(0.01)
        p.pace()
        assert unit.booking is None and p._bookings == []
        p.reserve(0.3)
    assert p._bookings == []


def test_a_locked_walk_checkpoint_pauses_only_bounded_and_outside_a_transaction(
        monkeypatch):
    # Detects: the locked conversation walk past discovery running unpaced
    # (M7: 141-229 ms of CPU in the Codex full pass; "conversation alone"
    # peaks at 52-67), and a checkpoint that pauses under a writer flock with
    # no bound or inside a transaction. Before each probe the process runs
    # hot for longer than the check interval, so a plain `pace()` there
    # would pause.
    sim = _Sim(other_rate=1.0)
    p = sim.pacer(unit_budget=10.0)
    monkeypatch.setattr(pacer_mod, "PACER", p)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t(x)")
    with p.owner_unit():
        sim.work(0.5)
        assert pacer_mod.locked_checkpoint(conn) == 0.0      # no bound open
        with p.bounded(0.3):
            conn.execute("BEGIN")
            conn.execute("INSERT INTO t VALUES (1)")
            sim.work(0.5)
            assert pacer_mod.locked_checkpoint(conn) == 0.0  # in a txn
            conn.commit()
            total = 0.0
            for _ in range(20):
                sim.work(0.05)
                total += pacer_mod.locked_checkpoint(conn)
            assert 0.0 < total <= 0.3 + 1e-9


# ── #862 Task B (I8y): owner admission before the lock, consumption pricing ─
#
# I8x's arbiter let the refresh tick book its ingest inside `sync_lock` (a
# store scope), so it never queued with requests, and it priced a booking's
# remaining rise by the wall time since its grant. HEAD's highest
# outside-walk sample (56.8) was a refresh build (26.6 points) beside a live
# tail (29.7 points).

def test_a_booking_owes_its_rise_until_its_thread_has_used_the_cpu():
    # Detects: a booking priced by wall time since its grant (straight-line
    # decay), whose credit runs out while its thread is blocked (the live
    # tail waiting on the cache writer flock the refresh ingest holds, M6's
    # stacks) or descheduled; its burst then lands on an owner that resumed
    # against zero credit, two bursts funded beyond the target. Also: an
    # exited thread owing nothing (it has left `ps`).
    clock = [0.0]
    used = {"cpu": 0.0}
    p = pacer_mod.CpuPacer(monotonic=lambda: clock[0], reading=lambda: 0.0)
    p.armed = True
    p._thread_cpu = lambda native: used["cpu"]
    p._costs[("live-tail", "")] = 0.1
    entered, release = threading.Event(), threading.Event()

    def request():
        with p.admit("live-tail"):
            entered.set()
            release.wait(5)

    worker = threading.Thread(target=request)
    worker.start()
    try:
        assert entered.wait(5)
        tau = pacer_mod.DECAY_TAU_SECONDS
        clock[0] += 0.5                      # blocked: no CPU used yet
        assert p.credit() == pytest.approx(1 - math.exp(-0.1 / tau))
        used["cpu"] = 0.04
        assert p.credit() == pytest.approx(1 - math.exp(-0.06 / tau))
        used["cpu"] = 0.1
        assert p.credit() == pytest.approx(0.0, abs=1e-12)
        used["cpu"] = None                   # the thread is gone
        assert p.credit() == 0.0

        # Detects (#862 F6): a failed per-thread read taken as a thread that
        # has gone, its booking's credit dropped to zero while its burst may
        # still run. A failed read prices the booking by the wall time since
        # its grant, the conservative bound.
        def failed(_native):
            raise OSError("libproc")

        p._thread_cpu = failed
        booking = _foreign(p, 0.1, at=clock[0] - 0.03)
        booking.native, booking.cpu0 = 1, 0.0
        assert p.credit() == pytest.approx(1 - math.exp(-0.07 / tau))
    finally:
        release.set()
        worker.join(5)


def test_an_owner_admission_queues_before_its_scope_and_reports_inside_it():
    # Detects: an owner unit booking its burst only inside `sync_lock` (no
    # queue, so it starts beside a request burst already granted), and a
    # report inside the scope that waits or leaves the admission's booking
    # behind (a second booking, or the first one released early).
    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    _foreign(p, 0.3)                         # a request burst granted now
    with p.owner_unit("refresh") as unit:
        waited = p.admit_owner(0.05, "refresh")
        assert waited >= 0.2 and unit.paused == pytest.approx(waited)
        booking = unit.booking
        assert booking is not None and booking.cls == pacer_mod.OWNER
        assert booking.funded
        before = sim.t
        with p.store_scope():
            assert p.reserve(0.2) == 0.0      # a consumption report
            assert sim.t == before
            assert unit.booking is booking
            assert booking.cpu == pytest.approx(0.2)
            assert [b for b in p._bookings if b.cls == pacer_mod.OWNER] == [
                booking]
    assert all(b.cls != pacer_mod.OWNER for b in p._bookings)
    owner = p.stats()["admission"][pacer_mod.OWNER]
    assert owner["admitted"] == 1 and owner["reported"] == 1
    assert owner["unfunded"] == 0


def test_a_paced_owner_holding_a_booking_does_not_yield_to_its_own_credit():
    # Detects: an owner pausing at a checkpoint inside its booked segment for
    # a waiting request that its own booking keeps unfunded, so both wait out
    # the request's 250 ms deadline for nothing.
    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    with p.owner_unit("conversation") as unit:
        p.admit_owner(0.3, "conversation")
        p._queues[pacer_mod.REQUEST].append(
            pacer_mod._Waiter(pacer_mod.REQUEST, 0.3, -1))
        with p.bounded(0.5):
            sim.work(0.01)
            assert p.pace() == 0.0           # below the target: no yield
            assert unit.booking is not None  # kept across a bounded pace


def test_waits_are_attributed_to_their_cause():
    # Detects: an admission diagnostic that cannot tell a wait caused by the
    # decayed reading from one caused by credit other bookings hold (the
    # evidence the booking-pricing decision rests on).
    sim = _Sim(other_rate=0.5)
    p = sim.pacer()
    sim.sleep(2.0)                          # reading ~0.5: above any level
    with p.admit("op"):
        pass
    sim.other_rate = 0.0
    sim.sleep(5.0)
    _foreign(p, 0.2)
    with p.admit("op"):
        pass
    cause = p.stats()["admission"][pacer_mod.REQUEST]["waitCause"]
    assert cause["estimate"] == 1 and cause["credit"] == 1


@pytest.mark.parametrize("held_by", [pacer_mod.OWNER, pacer_mod.REQUEST])
def test_booked_credit_holds_back_both_classes_and_unfunded_ones_count(
        held_by):
    # Detects: a booking one class holds left out of the other class's
    # admissions (an owner's unreported ingest invisible to a request, or a
    # request burst invisible to an owner queueing before its lock), and an
    # admission the deadline let through without being counted.
    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    _foreign(p, 100.0, cls=held_by)          # never shown in time
    with p.admit("op") as request:
        pass
    with p.owner_unit("refresh") as unit:
        p.admit_owner(0.05, "refresh")
        owner = unit.booking
    assert not request.funded and not owner.funded
    stats = p.stats()["admission"]
    for cls in (pacer_mod.REQUEST, pacer_mod.OWNER):
        assert stats[cls]["unfunded"] == 1
        assert stats[cls]["waitCause"]["credit"] == 1
        assert stats[cls]["maxWaitS"] == pytest.approx(
            pacer_mod.ADMISSION_DEADLINE_SECONDS, abs=0.006)


def test_an_unmeasured_full_pass_is_booked_as_a_saturated_burst():
    # Detects (I8z): a provider's first full pass in a process (its startup
    # sync, its first certificate walk, a conversation provider's full
    # pass) booked like a short request, so the other owner and the
    # requests see no credit while it runs. At full size a full pass costs
    # 0.3-0.8 s of one thread's CPU (I8u, I8y); the seed's booking must
    # already owe nearly the whole rise any longer pass could, so a larger
    # store is not under-booked, and it must wait for the same level.
    full, other = pacer_mod.cold_cost("full"), pacer_mod.cold_cost("targeted")
    assert other == pacer_mod.COLD_BURST_CPU_SECONDS
    p = pacer_mod.CpuPacer(reading=lambda: 0.0)
    assert p._rise(full) >= 0.97
    assert p._level(full) == p._level(100.0) == pacer_mod.RESERVE_FLOOR_FRACTION
    assert full >= 0.8


class _GatedLock:
    """A lock whose first acquisition by the thread named ``who`` sets
    ``mine`` and then waits (bounded) for ``other``: a forced interleaving."""

    def __init__(self, who, mine, other=None):
        self._inner = threading.Lock()
        self._who, self._mine, self._other = who, mine, other
        self._fired = False

    def acquire(self, blocking=True, timeout=-1):
        got = self._inner.acquire(blocking, timeout)
        if (got and not self._fired
                and threading.current_thread().name == self._who):
            self._fired = True
            self._mine.set()
            if self._other is not None:
                self._other.wait(2.0)
        return got

    def release(self):
        self._inner.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_exc):
        self.release()


def test_stats_never_waits_for_the_arbiter_holding_the_estimate_lock():
    # Detects (#862 F1): `stats()` (the dashboard's /api/debug/backend GET)
    # holding `_lock` while it takes the arbiter, while an admission at the
    # head of its queue holds the arbiter and folds the estimate under
    # `_lock`: both threads wedge, and with them every later admission and
    # every owner checkpoint. The interleaving is forced, not raced: the
    # admitter stops holding the arbiter just before its fold until `stats`
    # holds `_lock`.
    p = _real_pacer()
    admitter_holds_arbiter = threading.Event()
    stats_holds_lock = threading.Event()
    p._lock = _GatedLock("stats", stats_holds_lock)
    clock = p._monotonic

    def monotonic():
        # The head waiter reads the clock holding the arbiter, then folds.
        if (threading.current_thread().name == "admitter"
                and p._arbiter._lock.locked()
                and not admitter_holds_arbiter.is_set()):
            admitter_holds_arbiter.set()
            stats_holds_lock.wait(2.0)
        return clock()

    p._monotonic = monotonic
    results = {}

    def admit():
        with p.admit("op") as booking:
            results["funded"] = booking.funded

    def stats():
        admitter_holds_arbiter.wait(2.0)
        results["stats"] = p.stats()

    threads = [threading.Thread(target=admit, name="admitter", daemon=True),
               threading.Thread(target=stats, name="stats", daemon=True)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert admitter_holds_arbiter.is_set() and stats_holds_lock.is_set(), (
        "non-vacuity: the interleaving was forced")
    assert not any(thread.is_alive() for thread in threads), "deadlocked"
    assert results["funded"] is True
    assert results["stats"]["admission"][pacer_mod.REQUEST]["admitted"] == 1


def test_the_arbiter_is_never_taken_inside_the_estimate_lock():
    # Detects (#862 F1): any path that takes the arbiter while holding
    # `_lock`. The documented order is arbiter, then `_lock` (a grant folds
    # the estimate under the arbiter); the reverse nesting anywhere is the
    # deadlock above waiting for its interleaving. Every entry point that
    # takes either lock runs here on recording locks.
    held = threading.local()
    nested, inversions = [], []

    class Recording:
        def __init__(self, name):
            self._inner, self._name = threading.Lock(), name

        def acquire(self, blocking=True, timeout=-1):
            got = self._inner.acquire(blocking, timeout)
            if got:
                stack = held.__dict__.setdefault("stack", [])
                if self._name == "arbiter" and "lock" in stack:
                    inversions.append(list(stack))
                if self._name == "lock" and "arbiter" in stack:
                    nested.append(list(stack))
                stack.append(self._name)
            return got

        def release(self):
            held.stack.remove(self._name)
            self._inner.release()

        __enter__ = acquire

        def __exit__(self, *_exc):
            self.release()

    sim = _Sim()
    p = sim.pacer(unit_budget=10.0)
    p._lock = Recording("lock")
    p._arbiter = threading.Condition(Recording("arbiter"))
    p.stats()
    with p.admit("op"):
        p.credit()
        with p.admit("nested"):
            pass
    with p.owner_unit("refresh") as unit:
        p.extend(1.0, within=5.0)
        p.admit_owner(0.01)
        with p.store_scope():
            p.reserve(0.02)               # the in-scope report
        p.pace()
        p._charge(unit, 0.001)
        p.requests_waiting()
        p._owner_granted()
        p.stats()
    assert nested, "non-vacuity: a grant folds the estimate under the arbiter"
    assert inversions == []
