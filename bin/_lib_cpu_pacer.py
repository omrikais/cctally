"""Process-wide CPU pacer for the dashboard's owner threads (#862 Task B).

Stdlib-only. The #857 harness gates the dashboard on the MAXIMUM of its 1 s
``ps -o %cpu`` samples (<= 50). On macOS that column is the sum, over the
process's LIVE threads, of each thread's scheduler ``cpu_usage``: a decayed
average the kernel ages by 5/8 on every 125 ms scheduler tick (XNU
``sched_average``), so a thread that runs flat out reads ~100 % within about
0.3 s. One owner thread spending 1.4-1.8 s of CPU contiguously (one full
refresh tick, M2) therefore reads ~77-81 however low the process's average is.

The pacer makes the process pace itself so that no sample exceeds the ceiling,
whatever the burst. Its one estimate follows ``ps``'s own construction:

* **Darwin**: every live thread's CPU rate, decayed with the kernel's time
  constant (``DECAY_TAU_SECONDS``) from that thread's CPU-time deltas (libproc
  ``PROC_PIDTHREADINFO``, no privilege), summed over the threads alive now.
  A short request thread enters it only with the little average it built up
  while alive and leaves it when it exits, exactly as in ``ps``. (A
  process-wide CPU clock was measured and rejected: it charges every request
  thread's whole CPU as if it persisted, and under the harness's debug
  polling, ~38 % of a core in such threads, it paced an owner down to a duty
  of 0.03-0.11 while ``ps`` read 23-35.)
* **Elsewhere**: the same decayed rate folded from ``time.process_time()``.

Measured against real ``ps`` on the full-size runner (the addendum's
calibration table), a thread paced at a target ``t`` reads a maximum ``ps``
of about ``t`` plus 0.02 with 1 ms between checkpoints and plus 0.07 with
30 ms. The kernel's per-thread ``cpu_usage`` figure itself was measured too
and rejected as the reading: it runs well below ``ps`` while a thread is
paced, and a pacer deciding on it let ``ps`` reach 0.54-0.63 at a 0.28-0.40
target.

Owner threads enrol for one unit of work (``owner_unit``: one refresh tick,
one conversation pass) and call ``pace()`` at points where they hold no write
lock and no writer transaction. While the estimate is above
``TARGET_FRACTION`` the call sleeps (releasing the GIL) until it falls below
``RESUME_FRACTION``. Two automatic checkpoints cover long work without
scattering calls: every ``_lib_perf.phase`` entry, and an SQLite progress
handler on every query-session connection (``mode=ro`` under the query
authorizer, so it can never hold a write). Both pace only on an enrolled
thread inside a region its owner declared safe (``safe_region``, or the query
authority the snapshot build narrows to), never inside a writer transaction
or while a writer flock is held.

Every pause is bounded: at most ``MAX_PAUSE_PER_CALL_SECONDS`` per call, and
at most ``UNIT_PAUSE_BUDGET_SECONDS`` per unit, after which the unit runs
unpaced to its end. A unit therefore always finishes, and the latency pacing
adds to one publication is bounded by a constant. The one exception is the
refresh unit that owes the 120 s certificate walk: it is granted
``WALK_EXTENSION_SECONDS`` more (``extend``), spent at the same legal
checkpoints, each extra wait ending by the unit's start plus
``WALK_EXTENSION_DEADLINE_SECONDS``, and the pacer records where it ran out.
The pause a unit took is returned to its owner, so a scheduler that bounds
duty by measured work can exclude time spent asleep.

Owner and request bursts share one reservation (Codex Q2, I8x). ``admit``
wraps one logical request operation (a conversation browse, detail, direct
outline, outline producer, or one live-tail ingest with its accounting and
transcript phases) and ``reserve`` is the owner's admission. Under one short
arbiter lock a waiter folds the estimate, adds the rise other threads booked
but ``ps`` does not show yet (``credit``), and books its own burst before
the lock is released, so two bookings never spend the same headroom. Grants
alternate between owners and requests while both wait, FIFO within each, and
an owner's ``pace`` also yields to a request whose turn it is. A logical
operation waits at most ``ADMISSION_DEADLINE_SECONDS`` from its first
admission, nested ones included; past it, it runs once, recorded as unfunded
in ``stats()["admission"]``. Nothing waits inside a store scope
(``store_scope``, ``held``): there an admission books without queueing. A
locked conversation walk checkpoints through ``locked_checkpoint``, only
with no transaction open and inside the ``bounded`` region its owner opened
around the locked sync.

An owner unit that takes ``sync_lock`` or a writer flock queues *before* it
(``admit_owner``, I8y): the refresh tick, the read-model catch-up, the
conversation pass's locked syncs (their ``reserve`` before the flock), the
frozen dashboard's settle and the Doctor recovery. Inside the lock its
``reserve`` is a consumption report against that booking: it re-sizes the
booking to the coming segment and never waits. A booking owes the rise of
the CPU its thread has not used yet, read per thread (``thread_cpu``), not of
the wall time since its grant: a thread blocked on a lock or descheduled
still owes its whole burst.

None of this is a setting: the constants are calibrated against the gate's
own sampling (``docs/superpowers/specs/862-task-a/m2-addendum-owner-cpu.md``).
"""
from __future__ import annotations

import collections
import contextlib
import math
import os
import sys
import threading
import time

# ── calibration (named constants, not settings) ────────────────────────────

#: XNU ages a thread's ``cpu_usage`` by 5/8 on every scheduler tick of
#: 1/8 s, so the decay's time constant is 0.125 / ln(8/5) ~= 0.266 s. The
#: estimate uses the same constant, so it rises and falls as ``ps`` does.
DECAY_TAU_SECONDS = 0.125 / math.log(8 / 5)
#: Pause when the estimate is above this fraction of one core. The gate's
#: ceiling is 0.50; calibration put the paced maximum at the target plus
#: ~0.07 for 30 ms between checkpoints, and the remaining margin covers the
#: live request threads the pacer does not control and the rise of one
#: reserved unpaceable segment.
TARGET_FRACTION = 0.35
#: Resume once the estimate has decayed to this fraction. The wide band
#: makes each burst ~80 ms of CPU and each pause ~0.25 s. Apple Silicon
#: clocks down a thread that sleeps often: on the full-size runner (M4 Pro)
#: the same SQLite work run as 2 ms bursts at one-third duty cost 6.3x its
#: flat-out CPU, 20 ms bursts 3.0x and 100 ms bursts 1.5x. Paced at
#: 0.35 / 0.32 (~10 ms bursts) a fixed workload cost 3.46x its CPU and read a
#: maximum `ps` of 36.8; at 0.35 / 0.12 it cost 2.25x, finished ~10 % sooner
#: and read 34.0 (the addendum's calibration table).
RESUME_FRACTION = 0.12
#: ``reserve`` waits for a level no higher than this before a segment it
#: cannot pace (the narrow band's resume level, so a reservation waits only as
#: long as it must, whatever the pacing band).
RESERVE_CEILING_FRACTION = 0.32
#: One call never sleeps longer than this, so a thread re-checks its own
#: deadlines (pin deadline, stop events) at least this often.
MAX_PAUSE_PER_CALL_SECONDS = 0.25
#: A unit (one refresh tick, one conversation pass) pauses at most this long
#: in total; past it the unit runs unpaced to its end. It bounds the latency
#: pacing can add to one publication (mutation-to-render <= 10 s) and is the
#: anti-starvation guarantee: no unit waits forever on CPU it cannot see.
UNIT_PAUSE_BUDGET_SECONDS = 2.5
#: Sleep granularity while paused.
SLEEP_QUANTUM_SECONDS = 0.005
#: A remainder below this ends a pause (a clock that cannot advance by less
#: would otherwise never reach its limit).
_MIN_SLEEP_SECONDS = 1e-6
#: The cheap path: an enrolled thread re-reads the CPU clock no more often
#: than this, so a checkpoint inside a hot loop costs a monotonic read (one
#: live-thread reading is a libproc call per thread, ~2 us each).
CHECK_INTERVAL_SECONDS = 0.005
#: ``reserve`` never waits for a level below this (the estimate's own
#: floor while other threads idle), nor longer than ``MAX_RESERVE_SECONDS``
#: per call.
RESERVE_FLOOR_FRACTION = 0.05
MAX_RESERVE_SECONDS = 0.6
#: Largest exponent `reserve` hands `math.exp` (its range ends near 709).
_MAX_EXPONENT = 700.0
#: The most a checkpoint inside a region holding a lock other processes wait
#: on (the cache writer flock across a discovery walk) may add to that hold.
LOCKED_PAUSE_BUDGET_SECONDS = 0.5
#: SQLite VM instructions between two progress-handler checkpoints on a
#: query-session connection (~0.1-0.5 ms of statement work).
PROGRESS_HANDLER_STEPS = 4000
#: #862 Task B (Codex Q1): the refresh unit that owes the 120 s certificate
#: walk may pause this much beyond ``UNIT_PAUSE_BUDGET_SECONDS``, once across
#: both providers and the build that follows (3.5 s in all). At full size
#: under 1+1 appends that unit spent its 2.5 s about 3.6 s in, during the
#: build, and then reached 71-138 legal checkpoints reading above the target
#: (I8u's traced expiry ticks), so the end of the walk tick ran unpaced.
WALK_EXTENSION_SECONDS = 1.0
#: Every extra wait ends by the unit's start plus this, so the extension can
#: lengthen a walk tick by at most its 1.0 s and never past 5 s of pausing
#: into it.
WALK_EXTENSION_DEADLINE_SECONDS = 5.0
#: Extension outcomes the pacer keeps for its diagnostics.
_EXTENSION_LOG = 8
#: #862 Task B (Codex Q2): the most one logical operation may wait for its
#: admission, queueing and decay together, measured from its first admission
#: and shared by every admission nested inside it. An owner's reservation is
#: one such operation (it used to wait up to ``MAX_RESERVE_SECONDS``). At the
#: deadline the operation is admitted unfunded, counted, and runs once.
ADMISSION_DEADLINE_SECONDS = 0.25
#: The burst an operation never measured is booked at (a nonzero cold
#: estimate, so a first request cannot take headroom for free).
COLD_BURST_CPU_SECONDS = 0.05
#: #862 Task B (I8z): the burst an owner books for a provider's exhaustive
#: (``full``) pass it has not measured yet in this process: the refresh
#: tick's startup sync and first certificate walk, a conversation provider's
#: first full sync. Booked at the cold burst, such a pass looked like a short
#: request to everything queueing beside it. At full size a full pass costs
#: 0.3-0.8 s of its thread's CPU (I8u's walk ingests 0.31-0.48 s per
#: provider; I8y's conversation full passes 0.71-0.77 s for both). This seed
#: is past where a booking's effect saturates: it already owes ~98 % of the
#: rise any longer pass could (``1 - exp(-1.0 / tau)``), and like every burst
#: over ~0.16 s it waits for the floor level, so a larger store gains nothing
#: from a larger seed. Its cost on a small store is one wait of at most
#: ``ADMISSION_DEADLINE_SECONDS`` per provider and mode, once per process.
COLD_FULL_PASS_CPU_SECONDS = 1.0
#: The weight a new measurement of an operation's thread CPU gets in the
#: estimate its next admission is sized from.
_COST_WEIGHT = 0.5
#: The two admission classes, granted alternately while both wait.
OWNER, REQUEST = "owner", "request"


def cold_cost(mode: str) -> float:
    """The thread CPU an owner books for a provider pass of ``mode`` it has
    not measured in this process (#862 Task B, I8z): the full-pass seed for
    an exhaustive (``full``) pass, the cold burst for any other, never
    nothing (Codex Q2: a nonzero cold estimate)."""
    return (COLD_FULL_PASS_CPU_SECONDS if mode == "full"
            else COLD_BURST_CPU_SECONDS)


# ── the live-thread CPU clock (Darwin) ─────────────────────────────────────

def _darwin_live_thread_rate(*, monotonic=time.monotonic,
                             tau: float = DECAY_TAU_SECONDS):
    """A reading of ``ps``'s own construction, or None when libproc is
    unavailable: every live thread's CPU rate decayed with the kernel's time
    constant, summed over the threads alive now. Each reading folds each
    thread's CPU-time delta since the previous reading into that thread's
    average (a thread first seen folds all of its CPU into the interval it
    appeared in); a thread that has exited drops out with its average, as it
    drops out of ``ps``. Read-only on the process itself."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        # PyDLL, not CDLL: each call is a microseconds-long syscall made
        # holding the GIL. A GIL-releasing call per thread (~90 per reading
        # at 45 threads) handed the GIL to any CPU-bound Python thread for
        # up to a switch interval each time: a reading took p95 35 ms (M3)
        # with one busy thread, the pause loop's 5 ms quantum became tens of
        # milliseconds, and every reading convoyed the busy owner.
        lib = ctypes.PyDLL("/usr/lib/libproc.dylib", use_errno=True)
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int,
                                     ctypes.c_uint64, ctypes.c_void_p,
                                     ctypes.c_int]
        lib.proc_pidinfo.restype = ctypes.c_int
    except (OSError, AttributeError):
        return None
    PROC_PIDTHREADINFO = 5
    PROC_PIDLISTTHREADS = 6

    class _ThreadInfo(ctypes.Structure):
        _fields_ = [("pth_user_time", ctypes.c_uint64),
                    ("pth_system_time", ctypes.c_uint64),
                    ("pth_cpu_usage", ctypes.c_int32),
                    ("pth_policy", ctypes.c_int32),
                    ("pth_run_state", ctypes.c_int32),
                    ("pth_flags", ctypes.c_int32),
                    ("pth_sleep_time", ctypes.c_int32),
                    ("pth_curpri", ctypes.c_int32),
                    ("pth_priority", ctypes.c_int32),
                    ("pth_maxpriority", ctypes.c_int32),
                    ("pth_name", ctypes.c_char * 64)]

    pid = os.getpid()
    info = _ThreadInfo()
    info_size = ctypes.sizeof(info)
    state = {"capacity": 128, "threads": None, "wall": None, "rate": 0.0}
    guard = threading.Lock()

    def snapshot() -> "dict[int, int] | None":
        count = state["capacity"]
        while True:
            handles = (ctypes.c_uint64 * count)()
            size = lib.proc_pidinfo(pid, PROC_PIDLISTTHREADS, 0, handles,
                                    ctypes.sizeof(handles))
            if size <= 0:
                return None
            n = size // 8
            if n < count:
                break
            count *= 2
            state["capacity"] = count
        times = {}
        for handle in handles[:n]:
            if lib.proc_pidinfo(pid, PROC_PIDTHREADINFO, handle,
                                ctypes.byref(info), info_size) == info_size:
                times[int(handle)] = (int(info.pth_user_time)
                                      + int(info.pth_system_time))
        return times

    def read() -> float:
        with guard:
            wall = monotonic()
            times = snapshot()
            if times is None:
                raise OSError("PROC_PIDLISTTHREADS failed")
            prior, last = state["threads"], state["wall"]
            if prior is None:            # the baseline: no interval yet
                state["threads"] = {h: (cpu, 0.0) for h, cpu in times.items()}
                state["wall"] = wall
                return 0.0
            dt = wall - last
            if dt <= 0:
                return state["rate"]
            keep = math.exp(-dt / tau)
            threads = {}
            total = 0.0
            for handle, cpu in times.items():
                before, rate = prior.get(handle, (0, 0.0))
                used = max(0, cpu - before) / 1e9
                rate = rate * keep + (used / dt) * (1.0 - keep)
                threads[handle] = (cpu, rate)
                total += rate
            state["threads"], state["wall"], state["rate"] = (
                threads, wall, total)
            return total

    try:
        read()
    except Exception:  # noqa: BLE001 — an unusable meter is simply absent
        return None
    return read


def _darwin_thread_cpu():
    """A reader of one thread's CPU seconds by its native thread id
    (``threading.get_native_id``, libproc ``PROC_PIDTHREADID64INFO``), or
    None when libproc is unavailable. The reader returns None for a thread
    that has exited. Read-only on the process itself, about 1 us a call."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        lib = ctypes.PyDLL("/usr/lib/libproc.dylib", use_errno=True)
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int,
                                     ctypes.c_uint64, ctypes.c_void_p,
                                     ctypes.c_int]
        lib.proc_pidinfo.restype = ctypes.c_int
    except (OSError, AttributeError):
        return None
    PROC_PIDTHREADID64INFO = 15

    class _ThreadInfo(ctypes.Structure):
        _fields_ = [("pth_user_time", ctypes.c_uint64),
                    ("pth_system_time", ctypes.c_uint64),
                    ("pth_cpu_usage", ctypes.c_int32),
                    ("pth_policy", ctypes.c_int32),
                    ("pth_run_state", ctypes.c_int32),
                    ("pth_flags", ctypes.c_int32),
                    ("pth_sleep_time", ctypes.c_int32),
                    ("pth_curpri", ctypes.c_int32),
                    ("pth_priority", ctypes.c_int32),
                    ("pth_maxpriority", ctypes.c_int32),
                    ("pth_name", ctypes.c_char * 64)]

    pid = os.getpid()
    size = ctypes.sizeof(_ThreadInfo)
    guard = threading.Lock()
    info = _ThreadInfo()

    def read(native: int) -> "float | None":
        with guard:
            if lib.proc_pidinfo(pid, PROC_PIDTHREADID64INFO, int(native),
                                ctypes.byref(info), size) != size:
                return None
            return (int(info.pth_user_time)
                    + int(info.pth_system_time)) / 1e9

    try:
        if read(threading.get_native_id()) is None:
            return None
    except Exception:  # noqa: BLE001 — an unusable meter is simply absent
        return None
    return read


class CpuPacer:
    """One process's pacer. Every clock is injectable so the decisions can be
    tested on a virtual clock; production uses the module's ``PACER``."""

    def __init__(self, *, monotonic=time.monotonic,
                 cpu_clock=time.process_time, sleep=time.sleep,
                 tau: float = DECAY_TAU_SECONDS,
                 target: float = TARGET_FRACTION,
                 resume: float = RESUME_FRACTION,
                 max_pause: float = MAX_PAUSE_PER_CALL_SECONDS,
                 unit_budget: float = UNIT_PAUSE_BUDGET_SECONDS,
                 quantum: float = SLEEP_QUANTUM_SECONDS,
                 check_interval: float = CHECK_INTERVAL_SECONDS,
                 reading=None, thread_cpu=None) -> None:
        self._monotonic = monotonic
        self._cpu_clock = cpu_clock
        #: A direct reading of the decayed rate (Darwin: ``ps``'s own
        #: construction); when set, ``cpu_clock`` is not used.
        self._reading = reading
        #: One thread's CPU seconds by native id (None: exited), so a
        #: booking owes what its thread has not used yet; None prices a
        #: booking by the wall time since its grant (no per-thread meter).
        self._thread_cpu = thread_cpu
        self._sleep = sleep
        self._tau = tau
        self.target = target
        self.resume = resume
        self._max_pause = max_pause
        self.unit_budget = unit_budget
        self._quantum = quantum
        self._check_interval = check_interval
        #: The estimate's and the diagnostic counters' lock. Lock order (#862
        #: F1): ``_arbiter``, then ``_lock``, then a per-thread CPU reader's
        #: own guard. A grant folds the estimate under the arbiter, so
        #: ``_arbiter`` may be held while ``_lock`` is taken, never the
        #: reverse; under ``_lock`` only the reading, the clocks and the
        #: counters run, and the libproc reader's guard is innermost.
        self._lock = threading.Lock()
        # The baseline is taken now, so the first reading already covers
        # the CPU spent since the pacer was built.
        self._last_wall = monotonic()
        self._last_cpu = cpu_clock()
        self._ewma = 0.0
        self._tls = threading.local()
        #: Nothing paces until the owner process arms its pacer (``install``).
        self.armed = False
        #: Diagnostic counters (debug only): pauses taken, seconds asleep,
        #: units whose budget ran out.
        self.pauses = 0
        self.paused_seconds = 0.0
        self.exhausted_units = 0
        #: Units granted an extension, and the last few outcomes: what was
        #: granted and used, and where it ran out.
        self.extended_units = 0
        self.extensions = collections.deque(maxlen=_EXTENSION_LOG)
        # ── the admission arbiter (Codex Q2) ──
        #: The one short arbiter lock: a grant folds the estimate, adds the
        #: credit already booked and books its own burst under it. Never
        #: held across store work, and never taken inside ``self._lock``.
        self._arbiter = threading.Condition(threading.Lock())
        self._queues = {OWNER: collections.deque(),
                        REQUEST: collections.deque()}
        self._last_class = None
        self._bookings: "list[_Booking]" = []
        #: Thread CPU per (operation, mode), the size of its next booking.
        self._costs: "dict[tuple[str, str], float]" = {}
        self._admission = {cls: _admission_counters() for cls in (OWNER,
                                                                  REQUEST)}
        #: #1157 §3.4: in a `_bulk-pass` child, the parent arbiter's state as
        #: last forwarded (`apply_forwarded`): its reading and credit join
        #: this process's own, so the tree paces against one target.
        self._forwarded: "dict | None" = None
        #: Seconds owner work spent waiting outside this process's own
        #: sleeps (a bulk child's queue wait and pauses, `note_external_pause`).
        self.external_paused_seconds = 0.0

    # ── the estimate ──────────────────────────────────────────────────────

    def _fold(self) -> float:
        """Fold the CPU used since the last fold into the decayed rate."""
        with self._lock:
            if self._reading is not None:
                try:
                    self._ewma = float(self._reading())
                except Exception:  # noqa: BLE001 — keep the last reading
                    pass
                return self._ewma
            wall = self._monotonic()
            try:
                cpu = self._cpu_clock()
            except Exception:  # noqa: BLE001 — a failed reading never fails
                return self._ewma   # an owner; the next one folds the gap
            dt = wall - self._last_wall
            if dt <= 0:
                return self._ewma
            used = max(0.0, cpu - self._last_cpu)
            keep = math.exp(-dt / self._tau)
            # The exact discretization of an EWMA of a rate held constant
            # over the interval.
            self._ewma = self._ewma * keep + (used / dt) * (1.0 - keep)
            self._last_wall, self._last_cpu = wall, cpu
            return self._ewma

    def estimate(self) -> float:
        """The decision's reading: the process's decayed CPU rate."""
        return self._fold()

    # ── the admission arbiter (#862 Task B, Codex Q2) ─────────────────────
    #
    # Per-unit pacing cannot see a sum: M7 found every outside-walk sample
    # above 50 to be two or three threads' bursts landing together, each
    # inside its own unit budget (the refresh unit had 2.25-2.50 s left at
    # nine of ten peaks) and the request threads not paced at all. The
    # arbiter makes every finite burst, an owner's or a request's, book the
    # headroom it will use before it runs, against one reading: the decayed
    # estimate plus the rise still owed by bursts already granted and not yet
    # reflected in it. Two waiters therefore never receive the same funded
    # headroom, and the owners' own checkpoints see the same credit.

    def _rise(self, cpu: float) -> float:
        """What a burst of ``cpu`` seconds run on one thread adds to the
        decayed reading by its end."""
        return 1.0 - math.exp(-max(0.0, cpu) / self._tau)

    def _level(self, cpu: float) -> float:
        """The reading a burst of ``cpu`` seconds may start from and still
        end at or below the target (``reserve``'s rule), clamped to the
        reachable band."""
        level = 1.0 - (1.0 - self.target) * math.exp(
            min(max(0.0, cpu) / self._tau, _MAX_EXPONENT))
        return min(RESERVE_CEILING_FRACTION,
                   max(RESERVE_FLOOR_FRACTION, level))

    def _thread_used(self, native: "int | None") -> "float | None":
        """A thread's CPU seconds from the per-thread meter, or None (no
        meter, a failed read, or the thread has exited)."""
        if self._thread_cpu is None or native is None:
            return None
        try:
            used = self._thread_cpu(native)
        except Exception:  # noqa: BLE001 — a failed read prices by wall time
            return None
        return None if used is None else float(used)

    def _shown(self, booking: "_Booking", now: float) -> float:
        """The CPU of ``booking`` the reading already shows: what its thread
        has used since the grant (I8y), or, with no per-thread meter or when
        the read fails, the wall time since the grant (#862 F6: a failed
        read is not an exited thread). A thread that has exited has left the
        reading: it owes nothing more."""
        if booking.cpu0 is not None:
            try:
                used = self._thread_cpu(booking.native)
            except Exception:  # noqa: BLE001 — a failed read prices by wall time
                return max(0.0, now - booking.granted_at)
            if used is None:
                return booking.cpu
            return max(0.0, float(used) - booking.cpu0)
        return max(0.0, now - booking.granted_at)

    def _credit_locked(self, now: float, exclude: "int | None") -> float:
        """The rise booked bursts still owe the reading, the arbiter lock
        held. A burst booked for ``c`` seconds of CPU whose thread has used
        ``u`` of it still owes ``rise(c - u)``: a thread at any decayed rate
        that runs ``r`` more seconds flat out raises the reading by at most
        ``1 - exp(-r / tau)`` (the rise is concave), so the estimate plus
        every booking's owed rise bounds the reading those bursts can reach.
        Pricing by wall time instead (``u`` = seconds since the grant) owes
        less than that whenever the thread was blocked or descheduled, so
        two bursts could both be funded beyond the target (I8y). A thread's
        own bookings are excluded from its own decisions."""
        owed = 0.0
        for booking in self._bookings:
            if exclude is not None and booking.thread == exclude:
                continue
            owed += self._rise(booking.cpu - self._shown(booking, now))
        return owed

    def credit(self) -> float:
        """The rise other threads' bookings still owe (diagnostics, and the
        owners' checkpoints)."""
        with self._arbiter:
            return self._credit_locked(self._monotonic(),
                                       threading.get_ident())

    def _owner_reading(self) -> float:
        """The owners' decision reading: the estimate plus the credit other
        threads booked (Codex Q2: owner ``pace`` and ``reserve`` consult the
        same outstanding credit the arbiter grants against), plus, in a bulk
        child, the parent's forwarded reading (#1157 §3.4)."""
        return self.estimate() + self.credit() + self._forwarded_reading()

    # ── #1157 §3.4: the arbiter across a bulk child ─────────────────────

    def _forwarded_reading(self) -> float:
        state = self._forwarded
        if not state:
            return 0.0
        try:
            return max(0.0, float(state.get("reading", 0.0)))
        except (TypeError, ValueError):
            return 0.0

    def arbiter_snapshot(self, *, exclude_thread: "int | None" = None) -> dict:
        """The state a parent forwards to its bulk child: its reading (the
        decayed estimate plus every booking's owed rise, ``exclude_thread``'s
        own excepted: the thread waiting for the child books the child's
        burst, which the child measures itself), its target and whether a
        request waits its turn. The arbiter lock is held only to read."""
        estimate = self.estimate()
        with self._arbiter:
            credit = self._credit_locked(self._monotonic(), exclude_thread)
            waiting = (bool(self._queues[REQUEST])
                       and self._last_class != REQUEST)
        return {"reading": round(estimate + credit, 4),
                "target": self.target, "requestsWaiting": waiting}

    def apply_forwarded(self, state: "dict | None") -> None:
        """Adopt the parent's forwarded state (a bulk child's control
        reader). ``None`` drops it."""
        if state is not None and not isinstance(state, dict):
            return
        self._forwarded = None if state is None else dict(state)
        if state and "target" in state:
            try:
                self.target = float(state["target"])
            except (TypeError, ValueError):
                pass

    def reconcile_external(self, cpu_s: float, op: str = "bulk-pass",
                           mode: str = "") -> None:
        """A bulk child's actual CPU (its user + system time from
        ``wait4``): it reconciles the calling owner thread's open booking in
        place of that thread's own (idle) CPU, and sizes the next booking of
        ``(op, mode)``."""
        used = max(0.0, float(cpu_s))
        unit = getattr(self._tls, "unit", None)
        booking = None if unit is None else unit.booking
        if booking is not None:
            unit.booking = None
            self._reconcile(booking, used)
        with self._arbiter:
            key = (op, mode)
            prior = self._costs.get(key)
            self._costs[key] = (used if prior is None else
                                prior + _COST_WEIGHT * (used - prior))
            self._arbiter.notify_all()

    def note_external_pause(self, seconds: float) -> None:
        """Seconds the calling owner unit waited outside its own sleeps (a
        bulk child's admission queue and the child's own pauses): they count
        as paused for the unit's duty floor."""
        seconds = max(0.0, float(seconds))
        unit = getattr(self._tls, "unit", None)
        if unit is not None:
            unit.external_paused += seconds
        with self._lock:
            self.external_paused_seconds += seconds

    def _turn(self) -> "str | None":
        """The class the next grant goes to: alternating while both wait,
        otherwise whichever waits."""
        owners, requests = self._queues[OWNER], self._queues[REQUEST]
        if owners and requests:
            return REQUEST if self._last_class == OWNER else OWNER
        if owners:
            return OWNER
        if requests:
            return REQUEST
        return None

    def requests_waiting(self) -> bool:
        """Whether a request waits and the next grant is its (an owner
        checkpoint yields to it); in a bulk child, also the parent's."""
        forwarded = self._forwarded
        if forwarded and forwarded.get("requestsWaiting"):
            return True
        with self._arbiter:
            return bool(self._queues[REQUEST]) and self._last_class != REQUEST

    def _owner_granted(self) -> None:
        """An owner's pause ended: it ran, so the next grant alternates to a
        waiting request."""
        with self._arbiter:
            if self._queues[REQUEST]:
                self._last_class = OWNER

    @contextlib.contextmanager
    def store_scope(self):
        """Mark that this thread holds ``sync_lock``, a writer flock, a
        transaction or an open store session: an admission inside it books
        without waiting (Codex Q2: queue before such a scope; an owner
        already inside one reports against its booking)."""
        self._tls.scope = getattr(self._tls, "scope", 0) + 1
        try:
            yield
        finally:
            self._tls.scope -= 1

    def in_store_scope(self) -> bool:
        return bool(getattr(self._tls, "scope", 0)
                    or getattr(self._tls, "held", 0))

    def cost(self, op: str, mode: str = "") -> float:
        """The thread CPU the next admission of ``(op, mode)`` books."""
        with self._arbiter:
            return self._costs.get((op, mode), COLD_BURST_CPU_SECONDS)

    def _book_locked(self, cls: str, op: str, mode: str, cpu: float,
                     now: float, funded: bool) -> "_Booking":
        native = threading.get_native_id()
        booking = _Booking(cls, op, mode, cpu, now, threading.get_ident(),
                           funded, native=native,
                           cpu0=self._thread_used(native))
        self._bookings.append(booking)
        self._last_class = cls
        counters = self._admission[cls]
        counters["admitted"] += 1
        if not funded:
            counters["unfunded"] += 1
        return booking

    def _rebase_locked(self, booking: "_Booking", cpu: float,
                       now: float) -> None:
        """A consumption report (I8y): the booking now covers ``cpu``
        seconds from here, its thread's CPU so far counted as shown."""
        booking.cpu = max(0.0, float(cpu))
        booking.granted_at = now
        booking.cpu0 = self._thread_used(booking.native)

    def _queue_for(self, cls: str, op: str, mode: str, cpu: float,
                   deadline: float, started: float) -> "_Booking":
        """Wait in ``cls``'s FIFO until this waiter's turn and its burst is
        funded, or until ``deadline`` (then admitted unfunded). The arbiter
        lock is held only to decide; never across a wait. A thread inside a
        store scope never waits here: it books at once (counted)."""
        if self.in_store_scope():
            with self._arbiter:
                self._admission[cls]["inScope"] += 1
                return self._book_locked(cls, op, mode, cpu,
                                         self._monotonic(), True)
        waiter = _Waiter(cls, self._level(cpu), threading.get_ident())
        with self._arbiter:
            self._queues[cls].append(waiter)
        cause = None
        try:
            while True:
                with self._arbiter:
                    now = self._monotonic()
                    head = (self._queues[cls] and self._queues[cls][0] is waiter
                            and self._turn() == cls)
                    if head:
                        estimate = self.estimate()
                        credit = self._credit_locked(now, waiter.thread)
                        if estimate + credit <= waiter.level:
                            self._queues[cls].remove(waiter)
                            booking = self._book_locked(
                                cls, op, mode, cpu, now, True)
                            self._note_wait(cls, now - started)
                            self._arbiter.notify_all()
                            return booking
                        if cause is None:
                            cause = ("estimate" if estimate > waiter.level
                                     else "credit")
                            self._admission[cls]["waitCause"][cause] += 1
                    elif cause is None:
                        cause = "turn"
                        self._admission[cls]["waitCause"][cause] += 1
                    if now >= deadline - _MIN_SLEEP_SECONDS:
                        self._queues[cls].remove(waiter)
                        booking = self._book_locked(
                            cls, op, mode, cpu, now, False)
                        self._note_wait(cls, now - started)
                        self._arbiter.notify_all()
                        return booking
                    timeout = min(self._quantum, deadline - now)
                    if self._sleep is time.sleep:
                        # Woken early by a reconciliation or a grant.
                        self._arbiter.wait(timeout)
                        continue
                self._sleep(timeout)
        except BaseException:
            with self._arbiter:
                if waiter in self._queues[cls]:
                    self._queues[cls].remove(waiter)
                self._arbiter.notify_all()
            raise

    def _note_wait(self, cls: str, waited: float) -> None:
        counters = self._admission[cls]
        if waited > _MIN_SLEEP_SECONDS:
            counters["waited"] += 1
            counters["waitedSeconds"] += waited
            counters["maxWaitS"] = max(counters["maxWaitS"], waited)

    def _reconcile(self, booking: "_Booking | None",
                   used: "float | None") -> None:
        """Release a booking (completion, cancellation or an exception):
        its unused credit returns at once, the measured thread CPU sizes the
        operation's next booking, and the next waiter is woken."""
        if booking is None:
            return
        with self._arbiter:
            try:
                self._bookings.remove(booking)
            except ValueError:
                return
            if used is not None:
                key = (booking.op, booking.mode)
                prior = self._costs.get(key)
                self._costs[key] = (used if prior is None else
                                    prior + _COST_WEIGHT * (used - prior))
                counters = self._admission[booking.cls]
                counters["usedSeconds"] += used
                counters["heldSeconds"] += max(
                    0.0, self._monotonic() - booking.admitted_at)
            self._arbiter.notify_all()

    @contextlib.contextmanager
    def admit(self, op: str, mode: str = "", *, cls: str = REQUEST):
        """Admit one finite operation (a request's read, a live-tail ingest)
        before it opens any store: wait, FIFO in its class and alternating
        with the other, until its burst (its last measured thread CPU, or the
        cold estimate) is funded, then book it until the block ends. One
        logical operation waits at most ``ADMISSION_DEADLINE_SECONDS`` from
        its first admission, nested admissions included; at the deadline it
        is admitted unfunded, counted, and runs once. Inside a store scope it
        books without waiting. Unarmed (CLI, tests), nothing is admitted.
        Yields the booking (None when unarmed)."""
        if not self.armed:
            yield None
            return
        now = self._monotonic()
        outer = getattr(self._tls, "op_deadline", None)
        deadline = (now + ADMISSION_DEADLINE_SECONDS if outer is None
                    else outer)
        cpu = self.cost(op, mode)
        if outer is not None:
            with self._arbiter:
                self._admission[cls]["nested"] += 1
        # Inside a store scope `_queue_for` books at once, without waiting.
        booking = self._queue_for(cls, op, mode, cpu, deadline, now)
        if outer is None:
            self._tls.op_deadline = deadline
        cpu0 = time.thread_time()
        used = None
        try:
            yield booking
            used = max(0.0, time.thread_time() - cpu0)
        finally:
            if outer is None:
                self._tls.op_deadline = None
            self._reconcile(booking, used)

    def _close_owner_booking(self, unit: "_UnitRecord | None") -> None:
        """An owner's reservation covers its segment up to its next
        checkpoint (or the unit's end), where it is reconciled."""
        if unit is not None and unit.booking is not None:
            booking, unit.booking = unit.booking, None
            used = None
            if booking.thread_cpu0 is not None:
                used = max(0.0, time.thread_time() - booking.thread_cpu0)
            self._reconcile(booking, used)

    def admit_owner(self, seconds: float, op: str = "owner") -> float:
        """#862 Task B (I8y, Codex Q2): an owner unit's admission *before* it
        takes ``sync_lock`` or a writer flock. Queues in the owner class,
        FIFO and alternating with waiting requests, until a burst of
        ``seconds`` of CPU (at least the cold estimate) is funded, within the
        unit's budget and ``ADMISSION_DEADLINE_SECONDS`` (then admitted
        unfunded, counted). The booking lasts to the unit's next checkpoint
        outside a ``bounded`` region, or its end; inside the lock the
        owner's ``reserve`` re-sizes it without waiting. The wait is charged
        to the unit's budget. Returns the seconds slept."""
        unit = getattr(self._tls, "unit", None)
        if unit is None or not self.armed or getattr(self._tls, "held", 0):
            return 0.0
        self._close_owner_booking(unit)
        started = self._monotonic()
        cpu = max(float(seconds), COLD_BURST_CPU_SECONDS)
        if unit.paused >= self.unit_budget and self._spent(unit):
            limit = 0.0
        else:
            limit = self._wait_limit(unit, started,
                                     ADMISSION_DEADLINE_SECONDS)
        cpu0 = time.thread_time()
        booking = self._queue_for(OWNER, op, "admit", cpu,
                                  started + max(0.0, limit), started)
        booking.thread_cpu0 = cpu0
        unit.booking = booking
        slept = self._monotonic() - started
        if limit <= 0:
            self._note_ran_out(unit, started)
            return 0.0
        return self._charge(unit, slept) if slept > 0 else 0.0

    # ── enrolment ─────────────────────────────────────────────────────────

    @contextlib.contextmanager
    def owner_unit(self, name: str = "unit"):
        """Enrol this thread for one unit of owner work. Yields a record
        whose ``paused`` field is the seconds this unit spent asleep."""
        record = _UnitRecord(name)
        record.started = self._monotonic()
        saved = getattr(self._tls, "unit", None)
        self._tls.unit = record
        try:
            yield record
        finally:
            self._tls.unit = saved
            self._close_owner_booking(record)
            if record.deadline is not None:
                with self._lock:
                    self.extensions.append({
                        "unit": record.name,
                        "grantedS": record.extension,
                        "usedS": round(max(
                            0.0, record.paused - self.unit_budget), 4),
                        "ranOut": record.ran_out})

    def extend(self, seconds: float, *, within: float) -> bool:
        """Let this thread's unit pause up to ``seconds`` beyond its budget,
        each extra wait ending by the unit's start plus ``within`` (and
        within ``MAX_PAUSE_PER_CALL_SECONDS``). Granted once per unit; a
        second call, or a thread with no unit, is refused (False). It is
        spent only where the base budget is: at a legal checkpoint, never
        in a ``held`` or ``bounded`` region."""
        unit = getattr(self._tls, "unit", None)
        if unit is None or unit.deadline is not None:
            return False
        unit.extension = max(0.0, float(seconds))
        unit.deadline = unit.started + max(0.0, float(within))
        with self._lock:
            self.extended_units += 1
        return True

    @contextlib.contextmanager
    def safe_region(self):
        """Declare that this thread holds no writer flock and no writer
        transaction across the automatic checkpoints in the region."""
        self._tls.safe = getattr(self._tls, "safe", 0) + 1
        try:
            yield
        finally:
            self._tls.safe -= 1

    @contextlib.contextmanager
    def held(self):
        """A writer region: no checkpoint paces inside it, explicit or
        automatic, whatever region encloses it."""
        self._tls.held = getattr(self._tls, "held", 0) + 1
        try:
            yield
        finally:
            self._tls.held -= 1

    @contextlib.contextmanager
    def bounded(self, seconds: float):
        """A region whose checkpoints may sleep at most ``seconds`` in all:
        a lock other processes wait on is held across it (a cache writer
        flock around a discovery), so the pacer may delay them only by that
        much. Nested bounds take the smaller remainder."""
        saved = getattr(self._tls, "cap", None)
        cap = [max(0.0, float(seconds))]
        if saved is not None:
            cap[0] = min(cap[0], saved[0])
        self._tls.cap = cap
        try:
            yield
        finally:
            self._tls.cap = saved
            if saved is not None:
                saved[0] = min(saved[0], cap[0])

    def in_bounded(self) -> bool:
        """Whether a ``bounded`` region is open on this thread."""
        return getattr(self._tls, "cap", None) is not None

    def _cap_left(self) -> "float | None":
        cap = getattr(self._tls, "cap", None)
        return None if cap is None else cap[0]

    def _spent(self, unit: "_UnitRecord") -> bool:
        """Whether the unit may pause no more: its budget is used and no
        extension is open (none granted, inside a bounded region, or it ran
        out)."""
        if unit.paused < self.unit_budget:
            return False
        return (unit.deadline is None or unit.ran_out is not None
                or getattr(self._tls, "cap", None) is not None)

    def _wait_limit(self, unit: "_UnitRecord", now: float,
                    longest: float) -> float:
        """The longest this wait may sleep: what is left of the base budget,
        plus, past it, the open extension (at most one call's maximum pause,
        ending by the extension's deadline), never more than ``longest`` or
        an enclosing bound. A bounded region is where a lock other
        processes wait on is held, so the extension never applies there."""
        base = max(0.0, self.unit_budget - unit.paused)
        cap = getattr(self._tls, "cap", None)
        extra = 0.0
        if unit.deadline is not None and unit.ran_out is None and cap is None:
            left = self.unit_budget + unit.extension - max(
                unit.paused, self.unit_budget)
            extra = max(0.0, min(left, self._max_pause,
                                 unit.deadline - (now + base)))
        limit = min(longest, base + extra)
        if cap is not None:
            limit = min(limit, cap[0])
        return limit

    def _note_ran_out(self, unit: "_UnitRecord", now: float) -> None:
        """Record, once, where an extended unit could pause no more: its
        extension used (``budget``) or its deadline passed (``deadline``),
        how far into the unit, and the open phase path when tracing."""
        if (unit.deadline is None or unit.ran_out is not None
                or unit.paused < self.unit_budget
                or getattr(self._tls, "cap", None) is not None):
            return
        used = unit.paused >= self.unit_budget + unit.extension - 1e-9
        unit.ran_out = {
            "reason": "budget" if used else "deadline",
            "atS": round(now - unit.started, 4),
            "phase": _open_phase_path()}

    def enrolled(self) -> bool:
        return getattr(self._tls, "unit", None) is not None

    # ── checkpoints ───────────────────────────────────────────────────────

    def pace(self) -> float:
        """An explicit checkpoint: the caller holds no write lock. Returns the
        seconds slept (0.0 on the fast path). It pauses while the estimate
        plus the credit other threads booked is above the target, and yields
        to a request waiting its turn (Codex Q2: grants alternate between
        owners and requests while both wait)."""
        unit = getattr(self._tls, "unit", None)
        if unit is None or not self.armed or getattr(self._tls, "held", 0):
            return 0.0
        # A checkpoint inside a bounded region (a writer flock held across
        # it) is inside the segment its booking covers: the booking stays.
        if not self.in_bounded():
            self._close_owner_booking(unit)
        if unit.paused >= self.unit_budget and self._spent(unit):
            return 0.0
        now = self._monotonic()
        if (unit.checked_at is not None
                and now - unit.checked_at < self._check_interval):
            return 0.0
        unit.checked_at = now
        if (self._owner_reading() <= self.target
                and not self._yields(unit)):
            return 0.0
        return self._pause(unit, now)

    def _yields(self, unit: "_UnitRecord") -> bool:
        """Whether an owner checkpoint yields to a waiting request: only
        when the owner holds no booking, since its own booking's credit is
        what keeps that request unfunded (I8y)."""
        return unit.booking is None and self.requests_waiting()

    def reserve(self, seconds: float) -> float:
        """An explicit checkpoint before a segment this thread cannot pace
        (one that holds a writer flock, or a single C call) expected to
        spend ``seconds`` of CPU. Waits, within the unit's budget and
        ``ADMISSION_DEADLINE_SECONDS``, until the estimate plus the credit
        other threads booked is low enough that one thread running the whole
        segment stays at or below the target:
        ``1 - (1 - u0) * exp(-s / tau) <= target``. A segment longer than
        ~0.13 s cannot meet that even from zero; it waits for the lowest
        level it can reach, which is still the smallest peak it can have.

        #862 Task B (Codex Q2): the reservation is an owner admission. It
        books the segment (reconciled at this thread's next checkpoint or
        the unit's end), so request admissions and the other owner see it.
        Outside a store scope it queues in the arbiter, FIFO among owners
        and alternating with waiting requests, and the wait is charged to
        the unit's budget. Inside one (the refresh tick holds ``sync_lock``)
        it is a consumption report (``_report``) and never waits: the unit
        queued before it took the lock (``admit_owner``, I8y)."""
        unit = getattr(self._tls, "unit", None)
        if (unit is None or not self.armed or getattr(self._tls, "held", 0)
                or seconds <= 0):
            return 0.0
        if self.in_store_scope():
            return self._report(unit, seconds)
        self._close_owner_booking(unit)
        started = self._monotonic()
        if unit.paused >= self.unit_budget and self._spent(unit):
            limit = 0.0
        else:
            limit = self._wait_limit(unit, started,
                                     ADMISSION_DEADLINE_SECONDS)
        # `_level` caps the exponent below exp's range (#862 I8i): a segment
        # of minutes (a full-size first sync) reserves for the floor level
        # instead of raising OverflowError before the segment runs.
        booking = self._queue_for(OWNER, unit.name, "reserve", seconds,
                                  started + max(0.0, limit), started)
        unit.booking = booking
        slept = self._monotonic() - started
        if limit <= 0:
            self._note_ran_out(unit, started)
            return 0.0
        return self._charge(unit, slept) if slept > 0 else 0.0

    def _report(self, unit: "_UnitRecord", seconds: float) -> float:
        """``reserve`` inside a store scope (I8y, Codex Q2): a consumption
        report against the unit's booking, never a wait. The booking made
        before the lock (``admit_owner``) is re-sized to cover the coming
        ``seconds`` from here, so requests see it; with none open, the
        segment is booked at once."""
        with self._arbiter:
            now = self._monotonic()
            booking = unit.booking
            if booking is not None and booking in self._bookings:
                self._rebase_locked(booking, seconds, now)
            else:
                level = self._level(seconds)
                unit.booking = self._book_locked(
                    OWNER, unit.name, "reserve", seconds, now,
                    self.estimate() + self._credit_locked(
                        now, threading.get_ident()) <= level)
                self._admission[OWNER]["inScope"] += 1
            self._admission[OWNER]["reported"] += 1
        return 0.0

    def auto_pace(self, safe=None) -> float:
        """An automatic checkpoint (phase entry, progress handler): paces
        only inside a declared safe region or when ``safe()`` says the
        thread is at query authority."""
        unit = getattr(self._tls, "unit", None)
        if unit is None:
            return 0.0
        if not getattr(self._tls, "safe", 0):
            if safe is None:
                return 0.0
            try:
                if not safe():
                    return 0.0
            except Exception:  # noqa: BLE001 — unknown means unsafe
                return 0.0
        return self.pace()

    def _pause(self, unit: "_UnitRecord", started: float) -> float:
        limit = self._wait_limit(unit, started, self._max_pause)
        if limit <= 0:
            self._note_ran_out(unit, started)
            return 0.0
        slept = 0.0
        while limit - slept > _MIN_SLEEP_SECONDS:
            self._sleep(min(self._quantum, limit - slept))
            slept = self._monotonic() - started
            if (self._owner_reading() <= self.resume
                    and not self._yields(unit)):
                break
        self._owner_granted()
        return self._charge(unit, slept)

    def _charge(self, unit: "_UnitRecord", slept: float) -> float:
        """Book one wait against the unit, its bound and the counters."""
        before = unit.paused
        unit.paused += slept
        unit.pauses += 1
        cap = getattr(self._tls, "cap", None)
        if cap is not None:
            cap[0] = max(0.0, cap[0] - slept)
        with self._lock:
            self.pauses += 1
            self.paused_seconds += slept
            if before < self.unit_budget <= unit.paused:
                self.exhausted_units += 1
        now = self._monotonic()
        unit.checked_at = now
        if (unit.deadline is not None
                and unit.paused >= self.unit_budget + unit.extension - 1e-9):
            self._note_ran_out(unit, now)
        return slept

    def stats(self) -> dict:
        # The counters are copied under `_lock`, which is released before the
        # admission figures are read under the arbiter (#862 F1): taking the
        # arbiter inside `_lock` deadlocked against a head waiter folding the
        # estimate under the arbiter.
        with self._lock:
            out = {"pauses": self.pauses,
                   "pausedSeconds": round(self.paused_seconds, 3),
                   "exhaustedUnits": self.exhausted_units,
                   "estimate": round(self._ewma, 4),
                   "extendedUnits": self.extended_units,
                   "extensions": list(self.extensions)}
        out["admission"] = self._admission_stats()
        return out

    def _admission_stats(self) -> dict:
        """Per class: admissions, those that waited and for how long, the
        unfunded ones (the deadline reached), the ones made inside a store
        scope and the nested ones; and what is booked or queued now."""
        with self._arbiter:
            out = {}
            for cls, counters in self._admission.items():
                out[cls] = {key: (round(value, 4) if isinstance(value, float)
                                  else dict(value) if isinstance(value, dict)
                                  else value)
                            for key, value in counters.items()}
                out[cls]["queued"] = len(self._queues[cls])
            out["booked"] = len(self._bookings)
            return out


class _UnitRecord:
    __slots__ = ("name", "paused", "pauses", "checked_at", "started",
                 "extension", "deadline", "ran_out", "booking",
                 "external_paused")

    def __init__(self, name: str) -> None:
        self.name = name
        self.paused = 0.0
        #: #1157 §3.4: seconds this unit waited on a bulk child's admission
        #: queue or the child's own pauses (`note_external_pause`); counted
        #: as paused by the duty floor, never by the pause budget.
        self.external_paused = 0.0
        self.pauses = 0
        self.checked_at = None
        self.started = 0.0
        #: A walk unit's extension (``extend``): seconds granted beyond the
        #: budget, the monotonic time every extra wait ends by, and where it
        #: ran out ({reason, atS, phase}) once it did.
        self.extension = 0.0
        self.deadline = None
        self.ran_out = None
        #: The segment the last ``reserve`` booked, until the next checkpoint.
        self.booking = None


class _Booking:
    """One granted burst: who booked it, for how much thread CPU, when, and
    whether its headroom was funded or the deadline admitted it. ``native``
    and ``cpu0`` are its thread's native id and that thread's CPU when the
    booking was made or last re-sized (``cpu0`` None: no per-thread meter,
    priced by wall time); ``admitted_at`` is the grant itself, and
    ``thread_cpu0`` the thread's ``thread_time`` at an owner admission."""

    __slots__ = ("cls", "op", "mode", "cpu", "granted_at", "thread",
                 "funded", "native", "cpu0", "admitted_at", "thread_cpu0")

    def __init__(self, cls, op, mode, cpu, granted_at, thread, funded, *,
                 native=None, cpu0=None):
        self.cls, self.op, self.mode = cls, op, mode
        self.cpu = max(0.0, float(cpu))
        self.granted_at = granted_at
        self.admitted_at = granted_at
        self.thread = thread
        self.funded = funded
        self.native = native
        self.cpu0 = cpu0
        self.thread_cpu0 = None


class _Waiter:
    __slots__ = ("cls", "level", "thread")

    def __init__(self, cls, level, thread):
        self.cls, self.level, self.thread = cls, level, thread


def _admission_counters() -> dict:
    """Per class. ``waitCause``: what first held each waiter back (the
    decayed reading above its level, the credit other bookings owe, or the
    other class's turn); ``reported``: consumption reports inside a scope;
    ``usedSeconds`` / ``heldSeconds``: the thread CPU and the wall time of
    the bookings released with a measurement (their ratio is how much of a
    booking's life its thread actually ran)."""
    return {"admitted": 0, "waited": 0, "waitedSeconds": 0.0,
            "maxWaitS": 0.0, "unfunded": 0, "inScope": 0, "nested": 0,
            "reported": 0, "usedSeconds": 0.0, "heldSeconds": 0.0,
            "waitCause": {"estimate": 0, "credit": 0, "turn": 0}}


def _open_phase_path() -> "str | None":
    """The phase path open on this thread when tracing is on (``_lib_perf``
    keeps no stack otherwise), for the extension's record."""
    perf = sys.modules.get("_lib_perf")
    stack = getattr(getattr(perf, "_tls", None), "stack", None)
    if not stack:
        return None
    try:
        return "/".join(str(frame.name) for frame in stack)
    except Exception:  # noqa: BLE001 — a diagnostic never fails a unit
        return None


# ── the process's pacer and its automatic hooks ────────────────────────────

PACER = CpuPacer(reading=_darwin_live_thread_rate(),
                 thread_cpu=_darwin_thread_cpu())

#: The predicate the automatic checkpoints consult outside a declared safe
#: region (installed by the owner process: "this thread is at query
#: authority", which can take no write). None: no automatic pacing.
_SAFE_PREDICATE = None


def install(safe_predicate, *, under_test: bool = False) -> bool:
    """Arm this process's pacer (the dashboard's owner threads) and its
    automatic checkpoints. Before this nothing paces. A process running under
    pytest (``PYTEST_CURRENT_TEST``, inherited by the dashboards a test
    spawns) stays unarmed unless ``under_test``: a test's own CPU would
    otherwise pace the owner threads whose timing it asserts. Returns
    whether the pacer is armed."""
    global _SAFE_PREDICATE
    if os.environ.get("PYTEST_CURRENT_TEST") and not under_test:
        return False
    _SAFE_PREDICATE = safe_predicate
    PACER.armed = True
    perf = sys.modules.get("_lib_perf")
    if perf is not None:
        perf.PACE_HOOK = auto_pace
    return True


def uninstall() -> None:
    """Disarm (tests)."""
    global _SAFE_PREDICATE
    _SAFE_PREDICATE = None
    PACER.armed = False
    perf = sys.modules.get("_lib_perf")
    if perf is not None:
        perf.PACE_HOOK = None


def outside_transaction(conn) -> bool:
    """True only when ``conn`` reports no open transaction. A connection that
    cannot say (a wrapper or a test double) counts as inside one, so a pacer
    checkpoint never sleeps where a writer lock might be held."""
    try:
        return getattr(conn, "in_transaction", True) is False
    except Exception:  # noqa: BLE001 — unknown is unsafe
        return False


def auto_pace() -> float:
    if _CANCEL_CHECK is not None and _may_pause_here():
        _cancel_point()
    if _SAFE_PREDICATE is None:
        return 0.0
    return PACER.auto_pace(_SAFE_PREDICATE)


def _may_pause_here() -> bool:
    """Whether an automatic checkpoint here is one that may pause: inside an
    owner unit, outside a writer region, and in a declared safe region or at
    query authority (``CpuPacer.auto_pace``'s own rule)."""
    tls = PACER._tls
    if getattr(tls, "unit", None) is None or getattr(tls, "held", 0):
        return False
    if getattr(tls, "safe", 0):
        return True
    try:
        return bool(_SAFE_PREDICATE is not None and _SAFE_PREDICATE())
    except Exception:  # noqa: BLE001 — unknown means unsafe
        return False


def _cancel_point() -> None:
    """#1157 §3.3: raise ``PaceCancelled`` when a bulk child's cancel flag is
    set. Called only where a checkpoint may pause (no writer region, no
    open transaction), so a cancelled pass never stops mid-transaction."""
    check = _CANCEL_CHECK
    if (check is not None and not getattr(PACER._tls, "held", 0)
            and check()):
        raise PaceCancelled("bulk pass cancelled")


def progress_handler() -> int:
    """SQLite progress handler for query-session connections: a checkpoint,
    never an abort (always returns 0)."""
    if _SAFE_PREDICATE is not None and PACER.enrolled():
        PACER.auto_pace(_SAFE_PREDICATE)
    return 0


def combined_progress_handler(stop):
    """One SQLite progress callback for a connection that must also stop
    a statement (#862 §1 Amendment F1, F1.2: a cut handle past its pin
    ceiling). SQLite has one progress-handler slot per connection and the
    pacer's checkpoint holds it, so the two share one callback: it returns
    1 (SQLite interrupts the statement) once ``stop()`` is true, and is
    otherwise exactly ``progress_handler``, the pacer checkpoint."""
    def handler() -> int:
        if stop():
            return 1
        return progress_handler()
    return handler


class PaceCancelled(BaseException):
    """#1157 §3.3: a bulk child's cancel flag was set; raised at an explicit
    checkpoint. A ``BaseException`` so no broad ``except Exception``
    swallows it."""


#: #1157 §3.3: a bulk child's cancellation predicate (None elsewhere).
_CANCEL_CHECK = None


def set_cancel_check(check) -> None:
    """Install (or, with None, remove) the cancellation predicate that the
    checkpoints which may pause consult: the explicit `pace`, a
    `locked_checkpoint` outside a transaction, and an automatic `auto_pace`
    where it may pause. The SQLite progress-handler path never consults it
    (a raise there would interrupt a statement)."""
    global _CANCEL_CHECK
    _CANCEL_CHECK = check


def cancelled() -> bool:
    """For work that ends by itself at the next place where it can go on."""
    check = _CANCEL_CHECK
    return check is not None and check()


def pace() -> float:
    if cancelled():
        raise PaceCancelled("bulk pass cancelled")
    return PACER.pace()


def arbiter_snapshot(pacer: "CpuPacer | None" = None, *,
                     exclude_thread: "int | None" = None) -> dict:
    return (pacer or PACER).arbiter_snapshot(exclude_thread=exclude_thread)


def apply_forwarded(state: "dict | None") -> None:
    PACER.apply_forwarded(state)


def reconcile_external_cpu(cpu_s: float, op: str = "bulk-pass") -> None:
    PACER.reconcile_external(cpu_s, op)


def note_external_pause(seconds: float) -> None:
    PACER.note_external_pause(seconds)


def reserve(seconds: float) -> float:
    return PACER.reserve(seconds)


def owner_unit(name: str = "unit"):
    return PACER.owner_unit(name)


def admit_owner(seconds: float, op: str = "owner") -> float:
    return PACER.admit_owner(seconds, op)


def owner_grant_funded() -> bool:
    """#862 §1 F3.10 (Q11): whether this thread's last owner admission
    (``admit_owner``) was funded, or False when its deadline admitted it
    unfunded. True when there was nothing to fund: unarmed, outside an
    owner unit, inside a held region, or no booking open (the admission
    was skipped). An accelerated catch-up step runs only on a funded
    grant; past the deadline it yields instead of running once.

    A module function over ``PACER``'s state, not a ``CpuPacer`` method:
    the class body is in the strict detector's dynamic-site closures
    (``tests/_detector_access_callgraph.py``), which this read does not
    belong to."""
    pacer = PACER
    unit = getattr(pacer._tls, "unit", None)
    if unit is None or not pacer.armed or getattr(pacer._tls, "held", 0):
        return True
    booking = unit.booking
    return True if booking is None else bool(booking.funded)


def extend_walk_unit() -> bool:
    """Grant this thread's unit the certificate walk's extension
    (``WALK_EXTENSION_SECONDS`` by ``WALK_EXTENSION_DEADLINE_SECONDS``)."""
    return PACER.extend(WALK_EXTENSION_SECONDS,
                        within=WALK_EXTENSION_DEADLINE_SECONDS)


def safe_region():
    return PACER.safe_region()


def admit(op: str, mode: str = "", *, cls: str = REQUEST):
    return PACER.admit(op, mode, cls=cls)


def store_scope():
    return PACER.store_scope()


def bounded(seconds: float):
    return PACER.bounded(seconds)


def held():
    return PACER.held()


def locked_checkpoint(conn) -> float:
    """#862 Task B: a checkpoint inside a walk that holds a writer flock (a
    provider's conversation sync), where the CPU segment after discovery ran
    unpaced (M7: 141-229 ms of CPU in the Codex full pass, the "conversation
    alone" peaks at 52-67 points). It pauses only inside a ``bounded`` region
    its owner opened around the whole locked sync (so every pause under the
    flock shares that region's allowance, discovery's included) and only
    with no transaction open on ``conn``; anywhere else it is a no-op."""
    if not PACER.in_bounded() or not outside_transaction(conn):
        return 0.0
    # #1157 §3.3: a bulk child's cancel flag stops the walk here, between
    # transactions, whether or not its pacer is armed.
    _cancel_point()
    return PACER.pace()
