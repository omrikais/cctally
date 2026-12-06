"""One FIFO admission point for the dashboard's high-memory children (#1157 §3.5).

The dashboard's whole process tree stays under its limit only if at most one
high-memory child is live at a time: a ``_bulk-pass``, the Codex replay
drain, prune drain (with its ``execv`` into the quota verify) and inventory
bootstrap, a standalone quota verify, the quota-index rebuild, the stats
epoch rebuild and corruption heal, artifact retention, and the reclaim
planner an in-process retention visit starts. Every launcher of such a child
in the dashboard takes a reservation here first.

* **A reservation is held from before the spawn until the reap.** The
  launcher binds it (`Reservation.bound`) around its spawn; the detached-spawn
  helpers and `run_child` hand their child to the bound reservation
  (`attach_current`), and a watcher waits for that child, so the slot is freed
  only when the process the launcher started (including a drain that execs
  into its verify, which keeps its pid) has exited and been reaped. A spawn
  that never happened frees the slot when the launcher releases.
* **FIFO, with two kinds of request.** A blocking request (an owner thread
  waiting for its bulk pass) waits in line. A maintenance request
  (``blocking=False`` with a ``coalesce_key``) never waits: when it cannot be
  admitted now it keeps one coalesced place in line and returns ``None``, and
  the launcher reports ``deferred`` without stamping anything; its durable
  debt asks again at the next tick (#862 F2.4(d)). When a release brings such
  an entry to the head, the slot is kept for it for ``claim_s`` so its
  re-derived request takes its turn ahead of later bulk work; an entry nobody
  re-asks for loses its place after that, so a waiting owner is never blocked
  behind it. An entry not re-requested within ``ticket_ttl_s`` is dropped.
* **A try** (``blocking=False`` with no key: an in-process retention visit)
  is admitted only when the slot is free and nobody waits; otherwise it is
  refused and leaves nothing behind.
* **Queue waits hold nothing.** The caller takes this reservation before its
  provider flocks and transactions; no waiting thread holds a lock.

Only a dashboard admits (`enable`). Hook and CLI processes are not dashboard
descendants: there `reserve` returns an inert reservation at once, so their
launches behave exactly as before.

The launch-and-reap ledger (`ledger`) keeps ``{role, pid, start, exit,
status, ru_maxrss}`` (epoch seconds; ``ru_maxrss`` in bytes) for every
high-memory child, detached workers included, in a ring of at least 64
entries; ``/api/debug/backend`` serves it (§5).
"""
from __future__ import annotations

import collections
import contextlib
import os
import sys
import threading
import time
from typing import Iterable

#: The roles of the high-memory children (spec §3.5).
ROLES = frozenset({
    "bulk-pass", "replay-drain", "prune-drain", "inventory-bootstrap",
    "quota-verify", "quota-index-rebuild", "stats-epoch-rebuild",
    "stats-corruption-heal", "artifact-retention", "reclaim-planner",
})
#: How long a maintenance entry that reached the head keeps the slot for its
#: re-derived request before a waiting owner may take it.
MAINTENANCE_CLAIM_S = 15.0
#: A queued maintenance entry not re-requested within this is dropped.
MAINTENANCE_TICKET_TTL_S = 120.0
#: The launch-and-reap ledger's capacity (spec §5: at least 64).
LEDGER_CAPACITY = 128
_MAXRSS_UNIT = 1 if sys.platform == "darwin" else 1024
#: Roles whose children their own runner enters in the lifecycle log
#: (`run_child`, the bulk coordinator).
_SELF_RECORDED_ROLES = frozenset({"reclaim-planner", "bulk-pass"})
#: How often a watcher polls a handle that cannot block (a test double).
_POLL_S = 0.1


class AdmissionClosed(Exception):
    """The admission point is shut down: no new child is admitted."""


class _Ticket:
    __slots__ = ("role", "key", "blocking", "requested_at", "head_at",
                 "state")

    def __init__(self, role, key, blocking, now):
        self.role = role
        self.key = key
        self.blocking = blocking
        self.requested_at = now
        self.head_at = None
        self.state = "queued"


class Reservation:
    """One admitted high-memory child slot."""

    def __init__(self, admission: "ChildAdmission | None", role: str,
                 ticket: "_Ticket | None") -> None:
        self._admission = admission
        self.role = role
        self._ticket = ticket
        self._lock = threading.Lock()
        self._release_requested = False
        self._attached = None
        self._attached_pid = None
        self._start = None
        self._reaped = False
        self._freed = ticket is None

    # ── the child ──────────────────────────────────────────────────────

    def attach(self, popen_or_pid, *, watch: bool = True) -> None:
        """Hold the slot until ``popen_or_pid`` is reaped. With ``watch`` a
        watcher thread waits for it (a ``Popen``: its own ``wait``, so the
        owner keeps the exit status; a bare pid: polled, ``uncertain`` until
        it is gone); without, the caller reports the reap (`note_reaped`)."""
        pid = getattr(popen_or_pid, "pid", popen_or_pid)
        with self._lock:
            self._attached = popen_or_pid
            self._attached_pid = int(pid)
            self._start = time.time()
            if self._ticket is not None:
                self._ticket.state = ("live" if hasattr(popen_or_pid, "pid")
                                      else "uncertain")
        if self._admission is None or not watch:
            return
        thread = threading.Thread(target=self._watch, args=(popen_or_pid,),
                                  daemon=True,
                                  name=f"child-admission-{self.role}")
        thread.start()

    def _watch(self, handle) -> None:
        status = None
        maxrss = None
        try:
            if hasattr(handle, "pid"):
                if not _is_double(handle):
                    status, maxrss = _reap_popen(handle)
                else:
                    while not self._admission.closed:
                        status = handle.poll()
                        if status is not None:
                            break
                        time.sleep(_POLL_S)
                usage = getattr(handle, "reaped_rusage", None)
                if maxrss is None and usage is not None:
                    maxrss = int(usage.ru_maxrss) * _MAXRSS_UNIT
            else:
                pid = int(handle)
                while _pid_present(pid) and not self._admission.closed:
                    time.sleep(_POLL_S)
        except Exception:  # noqa: BLE001 — a lost child frees its slot
            status = None
        self.note_reaped(status, maxrss)

    def note_reaped(self, status, maxrss_bytes) -> None:
        """The attached child was reaped: record it and free the slot."""
        with self._lock:
            if self._reaped:
                return
            self._reaped = True
            pid, start = self._attached_pid, self._start
        if self._admission is not None and pid is not None:
            self._admission._record(self.role, pid, start, time.time(),
                                    status, maxrss_bytes)
        self._free()

    def note_descendant(self, role: str, pid: int, start: float, exit_at: float,
                        status, maxrss_bytes) -> None:
        """A child this reservation's holder ran and reaped itself (the
        reclaim planner `run_child` waits for): on the ledger, slot kept."""
        if self._admission is not None:
            self._admission._record(role, pid, start, exit_at, status,
                                    maxrss_bytes)

    # ── release ────────────────────────────────────────────────────────

    def release(self) -> None:
        """The launcher is done. Frees the slot now when no child was
        attached (a spawn that never happened, or in-process work); an
        attached child keeps it until its reap."""
        with self._lock:
            self._release_requested = True
            attached = self._attached is not None and not self._reaped
        if not attached:
            self._free()

    def _free(self) -> None:
        with self._lock:
            if self._freed:
                return
            if self._attached is not None and not self._reaped:
                return
            self._freed = True
        if self._admission is not None:
            self._admission._free(self._ticket)

    @property
    def freed(self) -> bool:
        return self._freed

    # ── binding for the spawn helpers ──────────────────────────────────

    @contextlib.contextmanager
    def bound(self):
        """Make this the reservation the spawn helpers on this thread hand
        their child to (`attach_current`)."""
        saved = getattr(_TLS, "current", None)
        _TLS.current = self
        try:
            yield self
        finally:
            _TLS.current = saved

    def __enter__(self) -> "Reservation":
        return self

    def __exit__(self, *_exc) -> bool:
        self.release()
        return False


def _reap_popen(handle) -> "tuple[object, int | None]":
    """Wait for a ``subprocess.Popen`` through ``wait4``, keeping its peak
    RSS, and leave the exit status on the handle for its owner. The handle's
    own reap lock is held across the wait, so the owner's ``poll`` (the
    dashboard's per-iteration reap of detached children) answers ``None``
    meanwhile and its ``wait`` returns the status this sets; a child some
    other waiter already reaped answers with what that waiter recorded."""
    lock = getattr(handle, "_waitpid_lock", None)
    settle = getattr(handle, "_handle_exitstatus", None)
    if lock is None or settle is None:
        return handle.wait(), None
    with lock:
        if handle.returncode is not None:
            return handle.returncode, None
        try:
            pid, status, usage = os.wait4(handle.pid, 0)
        except ChildProcessError:
            handle.returncode = 0 if handle.returncode is None else (
                handle.returncode)
            return handle.returncode, None
        if pid == handle.pid:
            settle(status)
            handle.reaped_rusage = usage
            return handle.returncode, int(usage.ru_maxrss) * _MAXRSS_UNIT
    return handle.returncode, None


def _is_double(handle) -> bool:
    """A handle without ``subprocess.Popen``'s reap machinery (a test double
    that only answers ``poll``). Duck-typed: a test may have replaced the
    ``subprocess.Popen`` name itself."""
    return not (hasattr(handle, "_waitpid_lock")
                and callable(getattr(handle, "_handle_exitstatus", None)))


def _pid_present(pid: int) -> bool:
    try:
        reaped, _status = os.waitpid(pid, os.WNOHANG)
        if reaped == pid:
            return False
    except ChildProcessError:
        pass
    except OSError:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


_TLS = threading.local()


class ChildAdmission:
    def __init__(self, *, enabled: bool = False, clock=time.monotonic,
                 claim_s: float = MAINTENANCE_CLAIM_S,
                 ticket_ttl_s: float = MAINTENANCE_TICKET_TTL_S,
                 ledger_capacity: int = LEDGER_CAPACITY) -> None:
        self._enabled = bool(enabled)
        self._clock = clock
        self._claim_s = float(claim_s)
        self._ttl_s = float(ticket_ttl_s)
        self._cond = threading.Condition(threading.Lock())
        self._queue: "list[_Ticket]" = []
        self._active: "_Ticket | None" = None
        self._released_at = None
        self._closed = False
        self._ledger = collections.deque(maxlen=max(64, int(ledger_capacity)))

    # ── switches ────────────────────────────────────────────────────────

    def enable(self) -> None:
        with self._cond:
            self._enabled = True
            self._closed = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Admit nothing more and wake every waiter (shutdown)."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    # ── the queue ───────────────────────────────────────────────────────

    def _prune_locked(self, now: float) -> None:
        kept = []
        for ticket in self._queue:
            if (not ticket.blocking
                    and now - ticket.requested_at > self._ttl_s):
                continue
            kept.append(ticket)
        self._queue = kept

    def _head_locked(self, now: float) -> "_Ticket | None":
        """The entry the slot goes to next, dropping a maintenance entry
        whose claim window passed while a blocking waiter stands behind it."""
        while self._queue:
            head = self._queue[0]
            if head.head_at is None:
                head.head_at = now
            if (not head.blocking and self._active is None
                    and any(t.blocking for t in self._queue[1:])):
                since = max(head.head_at, self._released_at or head.head_at)
                if now - since >= self._claim_s:
                    self._queue.pop(0)
                    continue
            return head
        return None

    def _admit_locked(self, ticket: _Ticket) -> Reservation:
        self._queue.remove(ticket)
        ticket.state = "starting"
        self._active = ticket
        return Reservation(self, ticket.role, ticket)

    def reserve(self, role: str, *, blocking: bool = True,
                coalesce_key: "str | None" = None,
                cancel: "threading.Event | None" = None
                ) -> "Reservation | None":
        """A reservation for one ``role`` child (see the module docstring for
        the three kinds of request). ``cancel`` aborts a blocking wait
        (`AdmissionClosed`)."""
        if role not in ROLES:
            raise ValueError(f"unknown high-memory child role {role!r}")
        if not self._enabled:
            return Reservation(None, role, None)
        with self._cond:
            if self._closed:
                if blocking:
                    raise AdmissionClosed(role)
                return None
            now = self._clock()
            self._prune_locked(now)
            if not blocking and coalesce_key is None:
                if self._active is None and not self._queue:
                    ticket = _Ticket(role, None, False, now)
                    self._queue.append(ticket)
                    return self._admit_locked(ticket)
                return None
            ticket = None
            if coalesce_key is not None:
                for queued in self._queue:
                    if queued.key == coalesce_key and not queued.blocking:
                        ticket = queued
                        ticket.requested_at = now
                        break
            if ticket is None:
                ticket = _Ticket(role, coalesce_key, blocking, now)
                self._queue.append(ticket)
            while True:
                head = self._head_locked(self._clock())
                if ticket not in self._queue:
                    # A maintenance entry that lost its turn: queue it again
                    # at the back (only reachable for a non-blocking ticket).
                    if not blocking:
                        return None
                    self._queue.append(ticket)
                    continue
                if self._active is None and head is ticket:
                    reservation = self._admit_locked(ticket)
                    self._cond.notify_all()
                    return reservation
                if not blocking:
                    return None
                if self._closed or (cancel is not None and cancel.is_set()):
                    self._queue.remove(ticket)
                    self._cond.notify_all()
                    raise AdmissionClosed(role)
                self._cond.wait(min(0.25, max(0.01, self._claim_s / 4)))

    def _free(self, ticket: "_Ticket | None") -> None:
        with self._cond:
            if ticket is not None and self._active is ticket:
                ticket.state = "released"
                self._active = None
                self._released_at = self._clock()
                if self._queue:
                    self._queue[0].head_at = None
            self._cond.notify_all()

    def _record(self, role, pid, start, exit_at, status, maxrss) -> None:
        with self._cond:
            self._ledger.append({
                "role": str(role), "pid": int(pid),
                "start": None if start is None else float(start),
                "exit": float(exit_at),
                "status": status,
                "ru_maxrss": None if maxrss is None else int(maxrss),
            })
        if role in _SELF_RECORDED_ROLES:
            return
        # A detached worker reaches the process's child-lifecycle log only
        # here (§5: the analyzer finds every child of the tree there).
        try:
            import _lib_process_memory
            offset = time.monotonic_ns() - time.time_ns()
            _lib_process_memory.record_child(
                f"detached:{role}", pid,
                spawned_mono_ns=(0 if start is None
                                 else int(start * 1e9) + offset),
                exited_mono_ns=int(exit_at * 1e9) + offset,
                return_code=status, peak_rss_bytes=maxrss)
        except Exception:  # noqa: BLE001 — diagnostics never fail a reap
            pass

    # ── observation ─────────────────────────────────────────────────────

    def held(self, roles: Iterable[str]) -> bool:
        """Whether any of ``roles`` is queued, starting, live or uncertain."""
        wanted = frozenset(roles)
        with self._cond:
            if not self._enabled:
                return False
            self._prune_locked(self._clock())
            if self._active is not None and self._active.role in wanted:
                return True
            return any(t.role in wanted for t in self._queue)

    def ledger(self) -> "list[dict]":
        with self._cond:
            return [dict(row) for row in self._ledger]

    def snapshot(self) -> dict:
        with self._cond:
            self._prune_locked(self._clock())
            return {
                "enabled": self._enabled,
                "active": (None if self._active is None else {
                    "role": self._active.role,
                    "state": self._active.state}),
                "queued": len(self._queue),
                "queue": [{"role": t.role, "blocking": t.blocking}
                          for t in self._queue],
            }


#: The process-wide admission point; only the dashboard enables it.
_ADMISSION = ChildAdmission(enabled=False)


def admission() -> ChildAdmission:
    return _ADMISSION


def current() -> "Reservation | None":
    """The reservation bound on this thread, if any."""
    return getattr(_TLS, "current", None)


def attach_current(popen, *, admission: "ChildAdmission | None" = None
                   ) -> bool:
    """Hand a just-launched child to the reservation bound on this thread
    (the detached-spawn helpers call this). ``True`` when one took it."""
    res = current()
    if res is None:
        return False
    if admission is not None and res._admission is not admission:
        return False
    if res._admission is None:
        return False
    res.attach(popen)
    return True


@contextlib.contextmanager
def launch_slot(role: str, *, coalesce_key: "str | None" = None):
    """A maintenance launcher's slot: yields a bound reservation, or ``None``
    when the child cannot be admitted now (the launcher then reports its
    request deferred, stamping nothing). Released on exit; a child the
    spawn attached keeps it until its reap."""
    res = admission().reserve(role, blocking=False,
                              coalesce_key=coalesce_key or role)
    if res is None:
        yield None
        return
    try:
        with res.bound():
            yield res
    finally:
        res.release()
