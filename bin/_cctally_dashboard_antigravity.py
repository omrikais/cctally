"""The dashboard's Antigravity source (#1146 S3).

Design: ``docs/superpowers/specs/2026-12-29-1146-S3-antigravity-dashboard-source-design.md``.

``AntigravityIngestWorker`` (§6.2) is the one thread that reads Antigravity
data for a dashboard. It looks for changes from file metadata alone, keeps
one flag that says whether there is something to read, and runs
``sync_antigravity_cache`` when that flag, a grant, the duty floor and the
retry delay all allow it. A grant comes from each rebuild that ingested
Claude and Codex, after their operations, so the worker never runs more than
one sync per rebuild. It holds no dashboard lock and installs no frame: a
build reads the worker's record first and the store second. A ``--no-sync``
dashboard constructs none.

``build_antigravity_state`` (§6.4-§6.10) is what a build publishes. Its
accounting comes from one read of cache.db under the settled rule and is
reused, or held, as one ``AccountingGeneration``; quota, alerts, labels and
the budget's settings are read from stats.db every time. It computes no
figure of its own: every number is one of the CLI builders' values.
``antigravity_detail`` answers one row's detail under the same rule. Neither
writes anything, and neither puts a path, an account address or a store name
in what it returns.

This module never opens a producer's database. The snapshot child does.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import hashlib
import json
import os
import pathlib
import sqlite3
import sys
import threading
import time
from collections import deque
from typing import Callable, Mapping, Sequence

import _cctally_antigravity_ingest as ingest
import _cctally_core
import _lib_antigravity_snapshot as snap
from _lib_dashboard_sources import (
    CapabilityRecord,
    SourceDashboardState,
    SourceDashboardWarning,
    aggregate_range,
    alerted_at_order_key,
    alerted_at_order_key_sql,
    antigravity_stats_digest,
    build_aggregate_scope,
    canonical_alerted_at,
    dashboard_resource_key,
    exclude_unreadable,
    unreadable_alert_times,
)

#: The sweep's interval, stretched until its own CPU is at most this share
#: of one core (§4.2).
SWEEP_INTERVAL_S = 2.0
SWEEP_CPU_SHARE = 0.02
#: The endpoint recheck of an unresolved tail, and the retry of work that no
#: new evidence asked for again (§4.2, §6.2).
BACKOFF_S = (2.0, 4.0, 8.0, 16.0, 30.0)
#: A sync starts at least this long after the previous one started, and at
#: least this many times its elapsed time.
SYNC_SPACING_S = 2.0
SYNC_DUTY_FACTOR = 4.0
PRUNE_INTERVAL_S = 60.0
#: How long a sweep trusts the cache incarnation it read while ``cache.db``
#: is the same file. A build notices a change sooner (``note_unsettled``).
INCARNATION_TTL_S = 30.0
RECENT_SYNCS = 64
_LOGGED_ERRORS_MAX = 64

ATTEMPT_OK = "ok"
ATTEMPT_INCOMPLETE = "incomplete"
ATTEMPT_FAILED = "failed"
ATTEMPT_CONTENDED = "contended"

#: The warnings of a check whose attempt did not finish (§6.8).
_ATTEMPT_WARNINGS = {ATTEMPT_FAILED: ("source_ingest_failed",),
                     ATTEMPT_CONTENDED: ("source_ingest_contended",)}


def _eprint(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


@dataclasses.dataclass(frozen=True)
class Sweep:
    """One look at the producer's files: their fingerprint, the discovery it
    was taken over (the sync that follows uses the same one) and the CPU
    seconds it cost."""

    fingerprint: str
    discovery: "ingest.Discovery | None"
    cpu_s: float


@dataclasses.dataclass(frozen=True)
class WorkerOps:
    """What the worker does to the outside world. ``sync`` includes the
    walk's derived-history collection, so no separate operation collects."""

    sweep: "Callable[[], Sweep]"
    absent: "Callable[[Sweep], bool]"           # proven absence: no sync is needed
    probe: "Callable[[Sequence[str], Callable], Mapping[str, str]]"
    sync: "Callable[[Sweep, Callable[[], bool], Callable], ingest.AntigravitySyncResult]"
    prune: "Callable[[], str]"
    find_resets: "Callable[[], bool]"           # one stats ingest; whether it ran
    writes: "Callable[[], int]"                 # Antigravity lock sets taken so far


@dataclasses.dataclass(frozen=True)
class CheckOutcome:
    """The newest manual check that ended. ``walk_seq`` is ``None`` when no
    sync was needed, or when ``ended_ok`` is false and none got a number."""

    request_id: int
    walk_seq: "int | None"
    ended_ok: bool
    warnings: "tuple[str, ...]" = ()


@dataclasses.dataclass(frozen=True)
class WorkerView:
    """The worker's record, read before the store by every build."""

    enabled: bool
    pending: bool
    first_attempt_done: bool
    last_attempt: "str | None"      # ok | incomplete | failed | contended
    last_walk_seq: "int | None"
    check: "CheckOutcome | None"


#: What a process without a worker shows: nothing will ever be read, so
#: nothing is still to come.
DISABLED_VIEW = WorkerView(enabled=False, pending=False, first_attempt_done=True,
                           last_attempt=None, last_walk_seq=None, check=None)


# ── the production operations ─────────────────────────────────────────────

def _cache_session():
    """A read-only cache.db session that tells no owner about a store it
    cannot read: the worker asks again by itself."""
    import _cctally_store_access
    return _cctally_store_access._session("cache", notify=False)


#: What a session or an owner open raises for a store that is not readable
#: now.
_STORE_ERRORS = (_cctally_core.StoreUnavailable, sqlite3.Error, OSError)


class _StoreOps:
    """The operations over the real store, with the incarnation a sweep read
    last."""

    def __init__(self):
        self._incarnation = ""
        self._file = None
        self._read_at = None

    def ops(self) -> WorkerOps:
        return WorkerOps(sweep=self.sweep, absent=self.absent, probe=self.probe,
                         sync=self.sync, prune=self.prune,
                         find_resets=self.find_resets,
                         writes=ingest.lock_sets_taken)

    def _live_incarnation(self) -> str:
        """The cache incarnation, or the last one read while the store
        cannot be: a store that is busy for a moment is not a new one."""
        try:
            st = os.stat(_cctally_core.CACHE_DB_PATH)
        except OSError:
            return self._incarnation
        file, now = (st.st_dev, st.st_ino), time.monotonic()
        if (file != self._file or self._read_at is None
                or now - self._read_at >= INCARNATION_TTL_S):
            try:
                with _cache_session() as session:
                    self._incarnation = ingest._incarnation(session.conn)
            except _STORE_ERRORS:
                return self._incarnation
            self._file, self._read_at = file, now
        return self._incarnation

    def sweep(self) -> Sweep:
        started = time.thread_time()
        discovery = ingest.default_discovery()
        fingerprint = ingest.inventory_fingerprint(
            discovery, incarnation=self._live_incarnation())
        return Sweep(fingerprint, discovery, time.thread_time() - started)

    def absent(self, sweep: Sweep) -> bool:
        if not ingest.roots_absent_now(sweep.discovery):
            return False
        import _cctally_db
        try:
            with _cache_session() as session:
                conn = session.conn
                return (_cctally_db.accounting_admits_antigravity(conn)
                        and ingest.settled_read(
                            conn, ingest.resolve_selection(conn, sweep.discovery),
                            sweep.discovery).state == "absent")
        except _STORE_ERRORS:
            return False

    def probe(self, paths, on_start) -> "Mapping[str, str]":
        return snap.probe_endpoints(paths, on_start=on_start,
                                    argv=ingest._CHILD_ARGV_OVERRIDE)

    def sync(self, sweep: Sweep, should_stop, on_child):
        import _cctally_cache
        conn = _cctally_cache.open_cache_db()
        try:
            return ingest.sync_antigravity_cache(
                conn, discovery=sweep.discovery,
                lock_wait_s=ingest.READ_PATH_LOCK_WAIT_S,
                should_stop=should_stop, on_child=on_child)
        finally:
            conn.close()

    def prune(self) -> str:
        import _cctally_cache
        import _cctally_db
        import _cctally_read_model_owner as owner
        try:
            # Asked over a reader first: the owner open is far dearer.
            with _cache_session() as session:
                if not (_cctally_db.accounting_admits_antigravity(session.conn)
                        and owner._prune_due(session.conn, ingest.PROVIDER, time.time())):
                    return "not_due"
            conn = _cctally_cache.open_cache_db()
        except _STORE_ERRORS:
            return "busy"
        try:
            return ingest.prune_feed_if_due(conn)
        finally:
            conn.close()

    def find_resets(self) -> bool:
        import _cctally_journal as jr
        return jr.run_stats_ingest(mode="authoritative", timeout_s=2).ran


def _is_contention(exc: BaseException) -> bool:
    """Whether a sync did not run because another writer or a repair holds
    the store."""
    if isinstance(exc, ingest.AntigravityLockContended):
        return True
    if isinstance(exc, _cctally_core.StoreUnavailable):
        return exc.reason in ("maintenance", "contended")
    text = str(exc).lower()
    return isinstance(exc, sqlite3.DatabaseError) and (
        "locked" in text or "busy" in text or "maintenance is in progress" in text)


# ── the worker ────────────────────────────────────────────────────────────

class AntigravityIngestWorker:
    """One dashboard's Antigravity reader. ``step`` is the loop's body and
    runs on one thread; every other method may be called from any."""

    def __init__(self, *, notify: "Callable[[], None]",
                 clock: "Callable[[], float]" = time.monotonic,
                 ops: "WorkerOps | None" = None,
                 usable: "Callable[[], bool]" = lambda: True):
        self._notify = notify
        self._usable = usable       # whether the data folder is still ours
        self._clock = clock
        self._ops = ops or _StoreOps().ops()
        self._thread: "threading.Thread | None" = None
        self._wake = threading.Event()
        #: Guards everything below, and makes stop and the registration of a
        #: child exclude each other.
        self._lock = threading.Lock()
        self._stopping = False
        self._child = None
        # Pending work. Only an acknowledgement clears the flag.
        self._pending = True
        self._fingerprint: "str | None" = None      # the latest one seen
        self._latest: "Sweep | None" = None
        self._next_sweep: "float | None" = None     # due at once
        # Starting a sync.
        self._grant: "int | None" = None
        self._floor_at: "float | None" = None
        self._retry_at: "float | None" = None
        self._repeats = 0       # attempts since the last new evidence
        # Ambiguous tails: the endpoint the last walk read in each store.
        self._tails: "dict[str, str]" = {}
        self._probe_at = 0.0
        self._probes_unchanged = 0
        self._prune_at: "float | None" = None
        # Stored readings that nothing has looked through for resets (#1260).
        self._resets_pending = False
        self._resets_at: "float | None" = None
        self._resets_tries = 0
        # Manual checks.
        self._requested_id = 0
        self._check_id = 0
        self._check_open = False
        self._check_saw_mirror = False
        # The record.
        self._first_attempt_done = False
        self._last_attempt: "str | None" = None
        self._last_walk_seq: "int | None" = None
        self._check: "CheckOutcome | None" = None
        self._logged: "set[tuple[str, str]]" = set()
        # Diagnostics.
        self._writes_before = self._ops.writes()
        self._sweeps = 0
        self._sweep_cpu_s = 0.0
        self._sweep_interval_s = SWEEP_INTERVAL_S
        self._child_starts = {"probe": 0, "sync": 0}
        self._sync_starts = 0
        self._child_cpu_s = 0.0
        self._outcomes = dict.fromkeys(
            (ATTEMPT_OK, ATTEMPT_INCOMPLETE, ATTEMPT_FAILED, ATTEMPT_CONTENDED), 0)
        self._last_elapsed_s: "float | None" = None
        self._recent: "deque[dict]" = deque(maxlen=RECENT_SYNCS)

    # ── any thread ────────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the thread, or start it again after a `stop`."""
        with self._lock:
            self._stopping = False
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="dashboard-antigravity-ingest")
        self._thread.start()

    def stop(self, timeout_s: float = 2.0) -> None:
        """End the worker: kill its child, let its thread reap it, and wait
        for the thread at most ``timeout_s``. The child holds no lock."""
        with self._lock:
            self._stopping = True
            if self._child is not None:
                self._child.kill()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_s)

    def mint_grant(self, rebuild_id: int) -> None:
        """One rebuild has ingested Claude and Codex: allow one sync. A
        grant that is still held stays the one it is."""
        with self._lock:
            if self._grant is None:
                self._grant = int(rebuild_id)
            wanted = self._pending
        if wanted:
            self._wake.set()

    def request_check(self) -> int:
        """Ask for a check that starts after this call; its number."""
        with self._lock:
            self._requested_id += 1
            request_id, granted = self._requested_id, self._grant is not None
        self._wake.set()
        if not granted:
            self._notify()
        return request_id

    def note_unsettled(self) -> None:
        """A build found the store unsettled: something is left to read."""
        with self._lock:
            self._pending = True
        self._wake.set()

    def note_resets_pending(self) -> None:
        """A build withheld the quota because no stats ingest has looked for
        resets in the stored readings. Without this, a page with no other
        cctally process beside it would wait for one without end (#1260)."""
        with self._lock:
            self._resets_pending = True
        self._wake.set()

    def view(self) -> WorkerView:
        with self._lock:
            return WorkerView(
                enabled=True, pending=self._pending,
                first_attempt_done=self._first_attempt_done,
                last_attempt=self._last_attempt,
                last_walk_seq=self._last_walk_seq, check=self._check)

    def debug(self) -> dict:
        """The ``antigravity_ingest`` object of ``/api/debug/backend``: only
        counts, durations and closed outcome names."""
        writes = self._ops.writes() - self._writes_before
        with self._lock:
            return {
                "enabled": True,
                "pending": self._pending,
                "grantHeld": self._grant is not None,
                "firstAttemptDone": self._first_attempt_done,
                "sweeps": self._sweeps,
                "sweepCpuSeconds": round(self._sweep_cpu_s, 6),
                "sweepIntervalSeconds": round(self._sweep_interval_s, 3),
                "probeStarts": self._child_starts["probe"],
                "syncStarts": self._sync_starts,
                "syncChildStarts": self._child_starts["sync"],
                "childCpuSeconds": round(self._child_cpu_s, 6),
                "writeTransactions": writes,
                "outcomes": dict(self._outcomes),
                "lastOutcome": self._last_attempt,
                "lastElapsedSeconds": self._last_elapsed_s,
                "recentSyncs": [dict(row) for row in self._recent],
            }

    # ── the worker's thread ───────────────────────────────────────────────

    def _run(self) -> None:
        with _cctally_core.establish_authority("process"):
            while True:
                self._wake.clear()
                with self._lock:
                    if self._stopping:
                        return
                if not self._usable():
                    return      # the shutdown it reports ends the dashboard
                delay = self.step(self._clock())
                self._wake.wait(delay)

    def step(self, now: float) -> float:
        """Do what is due at ``now``; the seconds until something else is."""
        try:
            with _cctally_core.operation_boundary("antigravity-ingest"):
                self._advance(now)
        except (Exception, _cctally_core.QueryAuthorityViolation) as exc:  # noqa: BLE001
            self._crashed(exc)
        return self._delay(self._clock())

    def _is_stopping(self) -> bool:
        with self._lock:
            return self._stopping

    def _advance(self, now: float) -> None:
        if self._prune_at is None:
            self._prune_at = now + PRUNE_INTERVAL_S
        self._find_resets(now)
        with self._lock:
            check = self._requested_id > self._check_id
            if check:
                # It covers every request made so far, a waiting one too.
                self._check_id = self._requested_id
                self._check_open, self._check_saw_mirror = True, False
                self._new_evidence()
        swept = check or self._next_sweep is None or now >= self._next_sweep
        if swept:
            self._sweep(now)
        if self._latest is None:
            return              # no sweep has succeeded yet
        if self._pending and self._ops.absent(self._latest):
            self._settle_absence()
        self._probe(now, forced=check)
        if not self._pending:
            self._end_idle_check()
            if now >= self._prune_at:
                self._prune_at = now + PRUNE_INTERVAL_S
                self._ops.prune()
        elif self._may_start(now):
            if not swept:
                self._sweep(now)    # what this walk will vouch for
            self._sync(now)

    def _find_resets(self, now: float) -> None:
        """Run the ingest a build asked for. While the readings stay
        unchecked, each later build asks again, and the wait grows."""
        with self._lock:
            if not self._resets_pending or (
                    self._resets_at is not None and now < self._resets_at):
                return
            self._resets_pending = False
            self._resets_at = now + self._backoff(self._resets_tries)
            self._resets_tries += 1
        try:
            ran = self._ops.find_resets()
        except (Exception, _cctally_core.QueryAuthorityViolation) as exc:  # noqa: BLE001
            self._log_once(exc)
            return
        if ran:
            self._notify()

    def _new_evidence(self) -> None:
        self._repeats, self._retry_at = 0, None

    def _sweep(self, now: float) -> None:
        # Kept on a failure too: the next one waits its turn.
        self._next_sweep = now + SWEEP_INTERVAL_S
        sweep = self._ops.sweep()
        with self._lock:
            self._latest = sweep
            self._sweeps += 1
            self._sweep_cpu_s += sweep.cpu_s
            self._sweep_interval_s = max(SWEEP_INTERVAL_S, sweep.cpu_s / SWEEP_CPU_SHARE)
            self._next_sweep = now + self._sweep_interval_s
            if sweep.fingerprint != self._fingerprint:
                self._fingerprint = sweep.fingerprint
                self._pending = True
                self._new_evidence()

    def _settle_absence(self) -> None:
        """Nothing is there and nothing ever was: a finished result without
        a walk. An earlier failure no longer means unread changes."""
        with self._lock:
            self._pending = False
            self._tails = {}
            self._first_attempt_done = True
            recovered = self._last_attempt not in (None, ATTEMPT_OK)
            self._last_attempt = ATTEMPT_OK
        if recovered:
            self._notify()

    def _probe(self, now: float, *, forced: bool) -> None:
        """Recheck the published endpoint of each ambiguous tail. Pending
        work needs none: the sync reads the store."""
        if self._pending or not self._tails or not (forced or now >= self._probe_at):
            return
        try:
            found = self._ops.probe(sorted(self._tails), self._on_child("probe"))
        except Exception as exc:  # noqa: BLE001 — a failed probe is a reason to read
            self._log_once(exc)
            found = {}
        finally:
            self._child_ended()
        if self._is_stopping():
            return
        with self._lock:
            tokens = {path: found.get(path, snap.PROBE_UNREADABLE) for path in self._tails}
            failed = snap.PROBE_UNREADABLE in tokens.values()
            changed = any(token not in (self._tails[path], snap.PROBE_UNREADABLE)
                          for path, token in tokens.items())
            self._probes_unchanged += 1
            self._probe_at = now + self._backoff(self._probes_unchanged)
            if changed:
                self._new_evidence()
            if changed or failed:
                self._pending = True

    @staticmethod
    def _backoff(repeats: int) -> float:
        return BACKOFF_S[min(repeats, len(BACKOFF_S) - 1)]

    def _may_start(self, now: float) -> bool:
        with self._lock:
            return (self._grant is not None
                    and all(at is None or now >= at
                            for at in (self._floor_at, self._retry_at)))

    def _sync(self, now: float) -> None:
        with self._lock:
            grant, self._grant = self._grant, None
            self._sync_starts += 1
            sweep = self._latest
            cpu_before = self._child_cpu_s
        writes_before = self._ops.writes()
        result = None
        try:
            result = self._ops.sync(sweep, self._is_stopping, self._on_child("sync"))
            outcome = self._outcome_of(result)
        except (Exception, _cctally_core.QueryAuthorityViolation) as exc:  # noqa: BLE001
            outcome = ATTEMPT_CONTENDED if _is_contention(exc) else ATTEMPT_FAILED
            if outcome == ATTEMPT_FAILED and not self._is_stopping():
                self._log_once(exc)
        finally:
            self._child_ended()
        ended = self._clock()
        elapsed = max(0.0, ended - now)
        writes = self._ops.writes() - writes_before
        with self._lock:
            if self._stopping:
                return
            self._floor_at = now + max(SYNC_SPACING_S, SYNC_DUTY_FACTOR * elapsed)
            mirror = result is not None and result.mirror_pending
            if outcome == ATTEMPT_OK and not mirror:
                self._pending = False       # acknowledges ``sweep``
            if result is not None and not result.contended:
                self._watch_tails(result, ended)
            walk_seq = (result.walk_seq or None) if result is not None else None
            self._record_attempt(outcome, ended, walk_seq)
            if self._check_open:
                if outcome == ATTEMPT_OK and mirror and not self._check_saw_mirror:
                    self._check_saw_mirror = True   # the sync that follows ends it
                else:
                    self._end_check(outcome, walk_seq)
            self._last_elapsed_s = round(elapsed, 6)
            self._recent.append({
                "rebuildId": grant, "walkSeq": walk_seq, "outcome": outcome,
                "elapsedSeconds": self._last_elapsed_s,
                "childCpuSeconds": round(self._child_cpu_s - cpu_before, 6),
                "writeTransactions": writes})
        self._notify()

    @staticmethod
    def _outcome_of(result) -> str:
        # An abandoned walk met another process's rebuild or migration.
        if result.contended or "abandoned" in (result.incomplete_reason or "").split(","):
            return ATTEMPT_CONTENDED
        return ATTEMPT_OK if result.state == "complete" else ATTEMPT_INCOMPLETE

    def _watch_tails(self, result, ended: float) -> None:
        """Watch the tails this walk read. The same endpoints keep their
        backoff: other activity caused the walk."""
        tails = dict(result.tail_endpoints)
        if tails != self._tails:
            self._tails = tails
            self._probes_unchanged = 0
            self._probe_at = ended + self._backoff(0)

    def _record_attempt(self, outcome: str, ended: float,
                        walk_seq: "int | None") -> None:
        """An attempt ended. Whatever it left pending waits for the retry
        delay unless new evidence arrives; that holds after a success too,
        so a store no walk can settle is not read in a loop."""
        self._first_attempt_done = True
        self._last_attempt = outcome
        self._outcomes[outcome] += 1
        if walk_seq is not None:
            self._last_walk_seq = walk_seq
        self._retry_at = ended + self._backoff(self._repeats)
        self._repeats += 1

    def _end_check(self, outcome: str, walk_seq: "int | None") -> None:
        self._check_open = False
        self._check = CheckOutcome(
            self._check_id, walk_seq, outcome in (ATTEMPT_OK, ATTEMPT_INCOMPLETE),
            _ATTEMPT_WARNINGS.get(outcome, ()))

    def _end_idle_check(self) -> None:
        with self._lock:
            ended = self._check_open
            if ended:
                self._end_check(ATTEMPT_OK, None)
        if ended:
            self._notify()

    def _crashed(self, exc: BaseException) -> None:
        """A step raised outside a sync, so changes may exist that nothing
        noticed: the next sync's acknowledgement ends that."""
        if self._is_stopping():
            return
        self._log_once(exc)
        with self._lock:
            news = self._check_open or self._last_attempt != ATTEMPT_FAILED
            self._pending = True
            ended = self._clock()
            self._record_attempt(ATTEMPT_FAILED, ended, None)
            self._next_sweep = max(self._next_sweep or 0.0, self._retry_at)
            if self._check_open:
                self._end_check(ATTEMPT_FAILED, None)
        if news:
            self._notify()

    def _log_once(self, exc: BaseException) -> None:
        key = (type(exc).__name__, str(exc))
        if key in self._logged or len(self._logged) >= _LOGGED_ERRORS_MAX:
            return
        self._logged.add(key)
        _eprint(f"[antigravity] dashboard read failed ({key[0]}: {key[1]})")

    def _on_child(self, kind: str):
        def register(proc) -> None:
            with self._lock:
                self._child = proc
                self._child_starts[kind] += 1
                if self._stopping:
                    proc.kill()
        return register

    def _child_ended(self) -> None:
        """The operation returned, so its child is reaped."""
        with self._lock:
            child, self._child = self._child, None
            self._child_cpu_s += getattr(child, "cpu_s", None) or 0.0

    def _delay(self, now: float) -> float:
        with self._lock:
            if self._stopping or self._requested_id > self._check_id:
                return 0.0
            due = [now if self._next_sweep is None else self._next_sweep]
            if not self._pending:
                due.append(self._prune_at)
                if self._tails:
                    due.append(self._probe_at)
            elif self._grant is not None:
                due.append(max(self._floor_at or 0.0, self._retry_at or 0.0))
            # A step that was due has run, so the wait is never zero for long.
            return max(0.01, min(due) - now)


# ── this process's worker ─────────────────────────────────────────────────

_WORKER: "AntigravityIngestWorker | None" = None


def set_worker(worker: "AntigravityIngestWorker | None") -> None:
    """Name the worker the builds and routes of this process ask."""
    global _WORKER
    _WORKER = worker


def active_worker() -> "AntigravityIngestWorker | None":
    return _WORKER


def worker_view() -> WorkerView:
    """The worker's record, or ``DISABLED_VIEW`` in a process without one."""
    worker = _WORKER
    return DISABLED_VIEW if worker is None else worker.view()


# ══ the source state (§6.4-§6.10) ═════════════════════════════════════════

UTC = dt.timezone.utc
SOURCE = "antigravity"
#: The newest rows a list publishes; each list also states its true total.
HISTORY_LIMIT = 250
#: How often a latch append looks again after a newer budget event stopped it.
LATCH_RETRIES = 3
SYNC_COMMAND = "cctally cache-sync --source antigravity"

NEUTRAL, UNREAD, PARTICIPATING = "neutral", "unread", "participating"

#: Where the accounting a state shows came from. The first two have a
#: generation. ``pending`` is retained data that no finished read vouches
#: for, or a store that could not be read; ``not_read`` retains nothing.
CURRENT, HELD, PENDING, NOT_READ = "current", "held", "pending", "not_read"

_WARNINGS = {
    "antigravity_store_absent": ("No Antigravity data was found on this Mac.", "accounting"),
    "antigravity_not_read": (
        f"Antigravity data has not been read yet. Run `{SYNC_COMMAND}`.", "accounting"),
    "antigravity_unavailable": (
        "Antigravity accounting is not available in this cctally cache yet. "
        f"Run `{SYNC_COMMAND}`.", "accounting"),
    "antigravity_priced_subset": (
        "Some Antigravity calls have no price and are not in the cost.", "accounting"),
    "antigravity_cost_unavailable": (
        "No Antigravity call in this range could be priced.", "accounting"),
    "antigravity_verified_subset": (
        "Some Antigravity calls have unverified token counts and are not in the "
        "token total.", "accounting"),
    "antigravity_tokens_unavailable": (
        "No Antigravity call in this range has verified token counts.", "accounting"),
    "antigravity_coverage_incomplete": (
        "Some local Antigravity data could not be counted.", "accounting"),
    "antigravity_quota_unreadable": (
        "The recorded Antigravity quota could not be read.", "quota"),
    "source_ingest_failed": ("Source ingest failed.", "ingest"),
    "source_ingest_contended": ("Source ingest is in progress.", "ingest"),
}

#: Appendix copy of §6.6. A stale reading's age belongs to the client's
#: clock, so that state names only the instant (``last_reading_at``).
_INSTALLATION_MESSAGES = {
    "app_ide_only": ("Quota isn't recorded yet. The App and IDE need"
                     " `cctally setup --antigravity-hooks`."),
    "integration_not_installed": (
        "Quota isn't recorded yet. Run `cctally setup --antigravity` for the agy"
        " status line, or `cctally setup --antigravity-hooks` for the App and IDE."),
    "awaiting_first_reading": "Waiting for the first quota reading.",
}

#: The installation state while no stats ingest has looked for resets in the
#: stored readings yet (#1260): any percent shown now could still change.
RESETS_PENDING = "resets_pending"

_LANE_NAMES = ("input_tokens", "output_tokens", "cache_creation_tokens",
               "cache_read_tokens", "thinking_tokens", "visible_output_tokens")


#: ``clock_data`` key: when this state changes with no new data.
NEXT_DUE_KEY = "antigravity_next_due_at"


def _warning(code: str) -> SourceDashboardWarning:
    message, domain = _WARNINGS[code]
    return SourceDashboardWarning(code, message, domain)


@dataclasses.dataclass(frozen=True)
class AntigravityReadContext:
    """What one build or one request reads with. ``cache_conn`` may be
    ``None`` when cache.db cannot be opened. ``range_start`` is the shared
    range start the Claude and Codex panels use."""

    cache_conn: object
    stats_conn: object
    now_utc: dt.datetime
    range_start: dt.datetime
    display_tz_name: "str | None"
    week_start_idx: int
    raw_config: Mapping
    data_dir: pathlib.Path
    discovery: "ingest.Discovery"
    #: A shared Weekly report (#1267 D8): the start of a custom period, whose
    #: weeks are shown instead of the newest twelve, and the instant of the
    #: frame, when ``now_utc`` is the end of an earlier period.
    weeks_start: "dt.datetime | None" = None
    weeks_as_of: "dt.datetime | None" = None

    @property
    def tz(self):
        """The display zone; ``None`` is the host's own."""
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        if not self.display_tz_name:
            return None
        try:
            return ZoneInfo(self.display_tz_name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            return UTC

    def calendar_window(self, period: str) -> "tuple[dt.datetime, dt.datetime]":
        """The display-zone ``calendar-week`` or ``calendar-day`` that
        contains now."""
        import _cctally_forecast
        import _lib_budget
        tz = self.tz
        if period == "calendar-week":
            if tz is None:
                return _cctally_forecast._resolve_local_calendar_window(
                    period, self.now_utc, self.week_start_idx)
            return _lib_budget.calendar_week_window(
                self.now_utc, tz, self.week_start_idx)
        # A bare astimezone() takes each midnight's own host offset.
        local = self.now_utc.astimezone(tz)
        day = local.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=tz)
        return day.astimezone(UTC), (day + dt.timedelta(days=1)).astimezone(UTC)


@contextlib.contextmanager
def read_context(*, stats_conn, now_utc: dt.datetime, range_start: dt.datetime,
                 display_tz_name: "str | None", week_start_idx: int,
                 raw_config: Mapping, weeks_start: "dt.datetime | None" = None,
                 weeks_as_of: "dt.datetime | None" = None):
    """The context of one read, over a cache.db session of its own that ends
    with it. A cache that cannot be read leaves ``cache_conn`` unset: the
    recorded quota is still shown."""
    with contextlib.ExitStack() as stack:
        try:
            cache_conn = stack.enter_context(_cache_session()).conn
        except _STORE_ERRORS:
            cache_conn = None
        yield AntigravityReadContext(
            cache_conn=cache_conn, stats_conn=stats_conn, now_utc=now_utc,
            range_start=range_start, display_tz_name=display_tz_name,
            week_start_idx=week_start_idx, raw_config=raw_config,
            data_dir=pathlib.Path(_cctally_core.APP_DIR),
            discovery=ingest.default_discovery(), weeks_start=weeks_start,
            weeks_as_of=weeks_as_of)


@dataclasses.dataclass(frozen=True)
class AccountingGeneration:
    """One settled read's figures: what the next build reuses while
    ``base_key`` holds, and shows when it cannot read."""

    base_key: "str | None"          # None refuses reuse
    accounting_key: str
    as_of: dt.datetime
    settled: "ingest.SettledRead"
    next_eligible: "dt.datetime | None"     # when a future-dated call counts
    any_calls: bool
    active: bool                    # a call in the range or the current week
    issues: "tuple[str, ...]"       # §6.7 codes, in warning order
    data: Mapping[str, object]
    budget: object                  # AntigravityBudgetStatus | None
    range_start: dt.datetime
    content: str
    week_calls: object              # _cctally_antigravity_weeks.WeekCalls
    weeks_coverage: object          # CoverageResult of the Weekly view

    @property
    def absent(self) -> bool:
        return self.settled.state == "absent"


@dataclasses.dataclass(frozen=True)
class _Accounting:
    kind: str                       # current | held | pending | not_read
    generation: "AccountingGeneration | None" = None
    settled: "ingest.SettledRead | None" = None
    any_calls: bool = False
    unsettled: bool = False
    failed: bool = False
    unadmitted: bool = False


@dataclasses.dataclass(frozen=True)
class AntigravityBuild:
    """One state and what the next build needs. ``unsettled`` asks the
    caller to tell the worker that something is left to read."""

    state: SourceDashboardState
    held: "AccountingGeneration | None"
    accounting_key: str
    stats_digest: str
    next_due: "dt.datetime | None"
    has_data: bool
    read_failed: bool
    unsettled: bool
    accounting: "_Accounting" = dataclasses.field(
        default_factory=lambda: _Accounting(NOT_READ), repr=False)


def _iso_z(value: "dt.datetime | None") -> "str | None":
    import _cctally_antigravity_quota as quota
    return quota._iso(value)


def _digest(*parts) -> str:
    text = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@contextlib.contextmanager
def _snapshot(conn):
    """One read transaction, or the one the caller already holds."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN DEFERRED")
    try:
        yield
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")


# ── accounting ────────────────────────────────────────────────────────────

def _witness_identity(ctx: AntigravityReadContext) -> "tuple | None":
    """The witness log's file identity, or ``None`` when it cannot be told."""
    try:
        st = os.stat(ingest.witness_path(ctx.data_dir))
    except FileNotFoundError:
        return ("none",)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _budget_block(ctx: AntigravityReadContext):
    """``(block, invalid)`` of the configured Antigravity budget."""
    try:
        return _cctally_core._get_antigravity_budget_config(ctx.raw_config), False
    except _cctally_core._BudgetConfigError:
        return None, True


def _inputs_key(conn, ctx: AntigravityReadContext) -> "str | None":
    """Everything the accounting is made from (§6.4), without reading a
    call. ``None`` when a part cannot be read."""
    import _cctally_db
    import _lib_pricing
    import _lib_snapshot_cache
    witness = _witness_identity(ctx)
    if witness is None:
        return None
    block, invalid = _budget_block(ctx)
    day, _end = ctx.calendar_window("calendar-day")
    return _digest(
        ingest._incarnation(conn),
        [list(row) for row in conn.execute(
            "SELECT key, value FROM cache_meta WHERE key IN (?, ?) ORDER BY key",
            (ingest.META_WALK_SEQ, ingest.META_POPULATION_SEQ))],
        _cctally_db.accounting_admits_antigravity(conn),
        _cctally_db.accounting_provider_readiness(conn, ingest.PROVIDER),
        ctx.discovery.profile_paths,
        [(root.root_path, root.exists) for root in ctx.discovery.roots],
        witness, _lib_pricing.antigravity_accounting_identity(),
        block, invalid, _lib_snapshot_cache.current_generation(),
        ctx.display_tz_name, ctx.week_start_idx, day, ctx.range_start)


def antigravity_inputs_key(ctx: AntigravityReadContext) -> "str | None":
    """The accounting's inputs for an idle decision: equal to the key of the
    generation a build made exactly when a build would reuse it."""
    if ctx.cache_conn is None:
        return None
    try:
        with _snapshot(ctx.cache_conn):
            return _inputs_key(ctx.cache_conn, ctx)
    except _STORE_ERRORS:
        return None


def _any_calls(conn, selection) -> bool:
    return any(conn.execute(
        "SELECT 1 FROM antigravity_attempts WHERE lineage_root_key IN ("
        + ",".join("?" * len(chunk)) + ") LIMIT 1", chunk).fetchone()
        for chunk in ingest._chunks(list(selection.lineage_keys)))


def _next_eligible(conn, now_utc) -> "dt.datetime | None":
    row = conn.execute(
        "SELECT MIN(timestamp_utc) FROM antigravity_attempts WHERE timestamp_utc > ?",
        (ingest.format_bound(now_utc),)).fetchone()
    return (dt.datetime.fromisoformat(row[0].replace("Z", "+00:00"))
            if row and row[0] else None)


@dataclasses.dataclass(frozen=True)
class _Rows:
    """What one read of the store hands to the folds."""

    attempts: tuple
    project_rows: list
    week_coverage: object
    range_coverage: object
    weeks_coverage: object
    older: tuple = ()               # the Weekly view's calls before ``attempts``
    budget: object = None
    next_eligible: "dt.datetime | None" = None


def _absent_coverage():
    import _lib_antigravity_report as report
    return report.CoverageResult(
        state="absent", cost_complete=True, total_tokens_complete=True,
        coverage_complete=True, warnings=("antigravity_store_absent",),
        stores=report._empty_stores())


def _since(attempts, start: dt.datetime) -> list:
    lower = ingest.format_bound(start)
    return [row for row in attempts if row.timestamp_utc >= lower]


#: The Weekly view: the weeks that start in the last twelve. Its calls are
#: read from a week earlier, because a week that starts before the bound can
#: hold calls after it, and its whole week decides that they are not shown.
WEEKS_SHOWN = 12
WEEKS_SPAN = dt.timedelta(weeks=WEEKS_SHOWN)


def _weeks_since(ctx: AntigravityReadContext) -> "tuple[dt.datetime, dt.datetime]":
    """``(start of the Weekly view, start of the calls it needs)``."""
    if ctx.weeks_start is not None:
        return ctx.weeks_start, ctx.weeks_start - dt.timedelta(days=8)
    start = ctx.now_utc - WEEKS_SPAN
    return start, start - dt.timedelta(weeks=1)


def _read_rows(conn, ctx: AntigravityReadContext, selection, settled) -> _Rows:
    """Read the windows, their coverage and the budget's period in the
    caller's transaction."""
    import _cctally_milestones
    import _cctally_source_analytics as analytics
    import _lib_antigravity_report as report
    week_start, _week_end = ctx.calendar_window("calendar-week")
    shared = min(ctx.range_start, week_start)
    weeks_start, calls_start = _weeks_since(ctx)
    every = ingest.read_attempts(
        conn, selection, min(shared, calls_start), ctx.now_utc)
    attempts = tuple(_since(every, shared))

    def coverage(start):
        if settled.state == "absent":
            return _absent_coverage()
        return report.antigravity_coverage(
            conn, selection, (start, ctx.now_utc), attempts=_since(every, start),
            discovery=ctx.discovery, app_dir=ctx.data_dir)
    block, _invalid = _budget_block(ctx)
    return _Rows(
        attempts=attempts,
        project_rows=analytics.antigravity_project_rows(
            conn, {row.conversation_key for row in attempts}),
        week_coverage=coverage(week_start), range_coverage=coverage(ctx.range_start),
        weeks_coverage=coverage(weeks_start),
        older=tuple(row for row in every
                    if row.timestamp_utc < ingest.format_bound(shared)),
        budget=None if block is None else _cctally_milestones.antigravity_budget_status(
            None, conn, ctx.raw_config, now=ctx.now_utc, discovery=ctx.discovery, tz=ctx.tz),
        next_eligible=_next_eligible(conn, ctx.now_utc))


def _figures(agg) -> dict:
    """The figures every accounting row and total carries (§6.5): a value
    nothing reported is null, never zero."""
    return {
        "calls": agg.calls,
        **{name: agg.lane_value(index) for index, name in enumerate(_LANE_NAMES)},
        "total_tokens": (agg.total_tokens if agg.verified_calls or not agg.calls
                         else None),
        "cost_usd": agg.cost_usd,
        "priced_calls": agg.priced_calls,
        "unpriced_calls": agg.unpriced_calls,
        "unverified_calls": agg.unverified_calls,
    }


def _row(agg) -> dict:
    import _lib_antigravity_report as report
    return {**_figures(agg), "models": tuple(
        {"model": name, **_figures(child), "unpriced_reason": report._first_reason(child)}
        for name, child in sorted(agg.models.items()))}


def _snake_keys(value):
    """S1's camel-case object under this source's snake-case keys."""
    def snake(key: str) -> str:
        return "".join("_" + c.lower() if c.isupper() else c for c in key)
    if isinstance(value, dict):
        return {snake(str(key)): _snake_keys(item) for key, item in value.items()}
    return [_snake_keys(item) for item in value] if isinstance(value, (list, tuple)) else value


def _coverage_wire(coverage, totals, settled, tz) -> dict:
    """S1's coverage object for one window, with an unfinished folder
    outside the selection (§6.7), without its lineage identities."""
    import _lib_antigravity_report as report
    body = _snake_keys(coverage.as_json())
    body["lineage_warnings"] = [
        {"code": warning.get("code"), "lineages": len(warning.get("lineages") or ()),
         "calls": sum((warning.get("lineages") or {}).values())}
        for warning in coverage.lineage_warnings]
    reasons = [] if coverage.coverage_complete else list(coverage.warnings)
    # Every row carries its own unpriced and unverified counts and models, so
    # these name only what no row can: the calls that were not counted.
    stated = (report.LOWER_BOUND_LINE, report.unpriced_line(totals),
              report.unverified_line(totals))
    notes = [] if coverage.state == "absent" else [
        line for line in report.footer_lines(coverage, totals, tz=tz) if line not in stated]
    others = settled.unfinished_other_roots
    if others:
        reasons.append("other_root_unfinished")
        notes.append("An Antigravity folder outside the current selection was only partly"
                     f" read: {others} calls from it are counted. Run `{SYNC_COMMAND}` with"
                     " that folder in `ANTIGRAVITY_DATA_DIR`.")
    return {
        **body, "state": coverage.state, "complete": not reasons,
        "cost_complete": not reasons and not totals.unpriced_calls,
        "total_tokens_complete": not reasons and not totals.unverified_calls,
        "reasons": reasons, "notes": notes,
        "unresolved_calls": coverage.unresolved_calls, "unfinished_other_roots": others}


def _issues(*windows) -> "tuple[str, ...]":
    """The §6.7 rows the shown windows meet, each named once."""
    found = set()
    for totals, coverage in windows:
        if totals.calls and not totals.priced_calls:
            found.add("antigravity_cost_unavailable")
        elif totals.unpriced_calls:
            found.add("antigravity_priced_subset")
        if totals.calls and not totals.verified_calls:
            found.add("antigravity_tokens_unavailable")
        elif totals.unverified_calls:
            found.add("antigravity_verified_subset")
        if not coverage["complete"]:
            found.add("antigravity_coverage_incomplete")
    if "antigravity_priced_subset" in found:
        found.discard("antigravity_cost_unavailable")
    if "antigravity_verified_subset" in found:
        found.discard("antigravity_tokens_unavailable")
    return tuple(code for code in _WARNINGS if code in found)


def _session_key(conversation_key: str) -> str:
    return dashboard_resource_key("session", SOURCE, conversation_key)


def _minutes(agg) -> int:
    if not agg.first_utc or not agg.last_utc:
        return 0
    import _lib_antigravity_report as report
    return round((report._instant(agg.last_utc)
                  - report._instant(agg.first_utc)).total_seconds() / 60)


def _session_rows(aggregates, projects: Mapping) -> tuple:
    return tuple({
        "key": _session_key(agg.key), "source": SOURCE,
        "project_key": projects[agg.key][0], "project": projects[agg.key][1],
        "started_at": agg.first_utc, "last_activity": agg.last_utc,
        "duration_min": _minutes(agg), **_row(agg)} for agg in aggregates)


def _measured(population) -> list:
    return [(item.row, item.measures, item.price) for item in population]


def _labelled(population):
    """``(population, {conversation: (project key, label)})`` with labels
    safe over exactly this population, as the CLI assigns them."""
    import _lib_source_analytics as analytics
    population = analytics.assign_collision_safe_project_labels(population)
    return population, {
        item.conversation_key: (item.project_key, analytics.emitted_project_label(item))
        for item in population}


def _fold(ctx: AntigravityReadContext, rows: _Rows,
          settled) -> "tuple[dict, tuple, bool, object]":
    """``(data, issues, active, week calls)``: every accounting panel, from
    the CLI's own builders. The weeks wait for the quota (``_weekly``)."""
    import _cctally_antigravity_weeks as weeks
    import _cctally_source_analytics as source_analytics
    import _lib_antigravity_report as report
    import _lib_snapshot_cache
    import _lib_source_analytics as analytics
    tz = ctx.tz
    population = source_analytics.antigravity_population(
        None, rows.attempts, savings=True, project_rows=rows.project_rows,
        resolver_cache=_lib_snapshot_cache.observing_project_memo())
    lower = ingest.format_bound(ctx.range_start)
    ranged, projects = _labelled(
        [item for item in population if item.timestamp_utc >= lower])
    measured = _measured(ranged)
    week_start, week_end = ctx.calendar_window("calendar-week")
    week = report.Aggregate(key="week")
    lower = ingest.format_bound(week_start)
    for item in population:
        if item.timestamp_utc >= lower:
            week.add(item.row, item.measures, item.price)
    periods = {}
    for kind in ("daily", "weekly", "monthly"):
        buckets, totals = report.aggregate_buckets(measured, kind, tz, ctx.week_start_idx)
        periods[kind] = {"rows": tuple({"label": agg.key, **_row(agg)} for agg in buckets),
                         "totals": _row(totals)}
    sessions, totals = report.aggregate_sessions(measured)
    sessions.reverse()
    end = ctx.now_utc
    project = analytics.build_antigravity_project_result(
        ranged, rows.range_coverage, range_start=ctx.range_start, range_end=end).data
    cache = analytics.build_antigravity_cache_report_result(
        ranged, rows.range_coverage, range_start=ctx.range_start, range_end=end).data
    not_applicable = tuple(analytics.ANTIGRAVITY_CACHE_NOT_APPLICABLE)

    def measures(values) -> dict:
        return {key: value for key, value in _snake_keys(values).items()
                if key != "not_applicable"}
    week_coverage = _coverage_wire(rows.week_coverage, week, settled, tz)
    range_coverage = _coverage_wire(rows.range_coverage, totals, settled, tz)
    data = {
        "hero": {
            "period": {"kind": "calendar_week", "label": "Antigravity calendar week",
                       "start_at": _iso_z(week_start), "end_at": _iso_z(week_end)},
            **_row(week), "coverage": week_coverage},
        "periods": periods,
        "sessions": {"rows": _session_rows(sessions[:HISTORY_LIMIT], projects),
                     "total_sessions": len(sessions), "totals": _row(totals)},
        "projects": {
            "rows": tuple({
                "key": extra["projectKey"], "source": SOURCE, "label": label,
                "session_count": extra["sessionCount"], "first_seen": agg.first_utc,
                "last_seen": agg.last_utc, **_row(agg)}
                for label, agg, extra in project.rows),
            "totals": _row(totals)},
        "cache_report": {
            "rows": tuple({"date": label, **_figures(agg),
                           "measures": measures(extra["measures"])}
                          for label, agg, extra in cache.rows),
            "totals": {**_figures(totals), "measures": measures(
                analytics.antigravity_cache_measures(ranged))},
            "not_applicable": not_applicable},
        "coverage": range_coverage,
    }
    return (data, _issues((week, week_coverage), (totals, range_coverage)),
            bool(week.calls or totals.calls),
            weeks.WeekCalls([*report.measure_attempts(rows.older), *_measured(population)]))


def _generation(ctx, rows: _Rows, settled, *, base_key, any_calls) -> AccountingGeneration:
    data, issues, active, week_calls = _fold(ctx, rows, settled)
    content = _digest(data)
    return AccountingGeneration(
        base_key=base_key,
        accounting_key=_digest(base_key or content, rows.next_eligible)[:32],
        as_of=ctx.now_utc, settled=settled, next_eligible=rows.next_eligible,
        any_calls=any_calls, active=active, issues=issues, data=data,
        budget=rows.budget, range_start=ctx.range_start, content=content,
        week_calls=week_calls, weeks_coverage=rows.weeks_coverage)


def _read_accounting(ctx: AntigravityReadContext,
                     held: "AccountingGeneration | None") -> _Accounting:
    """The accounting this build shows (§6.4, §6.8), in one read
    transaction that ends before the folds."""
    import _cctally_db
    conn = ctx.cache_conn

    def without(kind, **fields) -> _Accounting:
        """No settled read: the held generation, when there is one."""
        if held is None:
            return _Accounting(kind, **fields)
        fields["any_calls"] = held.any_calls or fields.get("any_calls", False)
        return _Accounting(HELD, held, **fields)

    try:
        if conn is None:
            raise sqlite3.OperationalError("cache.db is not open")
        with _snapshot(conn):
            if not _cctally_db.accounting_admits_antigravity(conn):
                if not ingest.roots_absent_now(ctx.discovery):
                    return without(NOT_READ, unadmitted=True)
                # The tables that would hold a call do not exist yet, and
                # neither does anything to put in them.
                settled = ingest.SettledRead("absent", (), 0, True, None)
                rows = _Rows((), [], *[_absent_coverage()] * 3)
                base_key, any_calls = None, False
            else:
                selection = ingest.resolve_selection(conn, ctx.discovery)
                settled = ingest.settled_read(conn, selection, ctx.discovery)
                any_calls = _any_calls(conn, selection)
                if not settled.ok:
                    kind = (PENDING if any_calls or ingest._retains(conn, selection)
                            else NOT_READ)
                    return without(kind, settled=settled, any_calls=any_calls,
                                   unsettled=settled.state in ("unsettled", "never_read"))
                base_key = _inputs_key(conn, ctx)
                if (held is not None and base_key is not None
                        and held.base_key == base_key
                        and (held.next_eligible is None
                             or ctx.now_utc < held.next_eligible)):
                    return _Accounting(CURRENT, held, settled, any_calls)
                rows = _read_rows(conn, ctx, selection, settled)
    except _STORE_ERRORS:
        if held is None and _absent_or_unknown(ctx):
            return _Accounting(NOT_READ, failed=True)
        return without(PENDING, failed=True)
    generation = _generation(ctx, rows, settled, base_key=base_key, any_calls=any_calls)
    return _Accounting(
        CURRENT, generation, settled, any_calls,
        # Another configuration's run moved the population under a settled
        # store: only a walk makes the selection's receipt current again.
        unsettled="coverage_population_changed" in rows.range_coverage.warnings)


def _absent_or_unknown(ctx) -> bool:
    try:
        return ingest.roots_absent_now(ctx.discovery)
    except OSError:
        return False


# ── the live part ─────────────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class _Live:
    """What stats.db and the setup say now."""

    quota: Mapping[str, object]
    alerts: tuple
    recorded: bool                      # any quota frame, ever
    applies_5h: bool
    due: "tuple[dt.datetime, ...]"      # when something here changes by itself
    weekly: object                      # _cctally_antigravity_weeks.WeeklyLimits
    failed: bool = False


class _QuotaView:
    """The quota read of one instant, as S2's leaves derive it."""

    def __init__(self, stats_conn, now_utc: dt.datetime):
        import _cctally_antigravity_quota as quota
        self.quota, self.Q = quota, quota.Q
        self.conn, self.now = stats_conn, now_utc
        self.population = quota.quota_population(stats_conn, now_utc)
        self.render = quota._Render(
            self.population, quota._load_registry(stats_conn), None)

    def identity(self, ident) -> dict:
        wire = self.render.identity_wire(ident)
        body = {"profile_key": wire["profileKey"], "pool_id": wire["poolId"],
                "bucket_id": wire["bucketId"], "window_minutes": wire["windowMinutes"],
                "label": wire["label"]}
        if "accountKey" in wire:
            body.update(account_key=wire["accountKey"], account_label=wire["accountLabel"])
        return body

    def component_of(self, ident, reading):
        """The reset cycle a reading belongs to."""
        reset_ms = self.quota._floor_ms(reading.raw_reset)
        (found,) = [c for c in self.quota.antigravity_components(
            self.conn, ident.identity, self.now, lo_ms=reset_ms, hi_ms=reset_ms)
            if c.lo_ms <= reset_ms <= c.hi_ms]
        return found

    def segment(self, view, segment) -> dict:
        wire = self.quota.segment_wire(view, segment)
        return {"index": wire["index"], "count": wire["count"],
                "opened_by": wire["openedBy"], "start_at": wire["startAt"],
                "end_at": wire["endAt"], "peak_percent": wire["peakPercent"]}

    def window(self, ident) -> "tuple[dict, dict, dict | None, list, list]":
        """``(window, forecast, milestones, index, due)`` of one pool and
        window: ``milestones`` is its current part, ``index`` names every
        retained one (#1260). Both are for a week only."""
        quota, Q, now = self.quota, self.Q, self.now
        view = quota.identity_status(self.conn, ident, now)
        latest, freshness = view.latest, view.freshness
        state, reason = quota._state_wire(view)
        due: list = []
        component = current = None
        if latest is not None:
            component = self.component_of(ident, latest)
            current = now < latest.raw_reset
            if current:
                due.append(latest.raw_reset)
            if freshness.state == "fresh":
                due.append(latest.captured_at + dt.timedelta(
                    seconds=freshness.stale_after_seconds + 1))
            if not component.credible and state == Q.STATE_USABLE:
                state = component.reason or quota.RESET_AMBIGUOUS
        ambiguous = component is not None and not component.credible
        shown = dict(self.identity(ident), key=dashboard_resource_key(
            "quota", SOURCE, *ident.identity))
        # Which part of the window the figures count, when a reset does.
        shows_cycle = bool(current) and not ambiguous
        part = ({"segment": self.segment(view.window, view.window.segments[-1])}
                if view.window is not None and shows_cycle else {})
        window = {
            **shown, "state": state, "reason": reason,
            "freshness": {"state": freshness.state,
                          "captured_at": _iso_z(freshness.captured_at),
                          "stale_after_seconds": freshness.stale_after_seconds},
            "current": bool(current),
            "used_percent": latest.used_percent if current else None,
            "resets_at": (_iso_z(latest.raw_reset) if current and not ambiguous else None),
            "reading": None if latest is None else {
                "used_percent": latest.used_percent,
                "resets_at": None if ambiguous else _iso_z(latest.raw_reset),
                "captured_at": _iso_z(latest.captured_at)}, **part}
        forecast, why = quota.identity_forecast(self.conn, view, now)
        if forecast is not None and not current:
            forecast, why = None, "cycle_ended"
        forecast_row = {
            **shown, "status": "withheld" if forecast is None else forecast.status,
            "reason": why if forecast is None else reason,
            "current_percent": None, "rate_percent_per_hour": None,
            "projected_percent": None, "resets_at": None, "remaining_seconds": None,
            "sample_count": 0, "sample_span_seconds": 0, "confidence": None}
        if forecast is not None:
            forecast_row.update(
                {name: getattr(forecast, name) for name in (
                    "current_percent", "rate_percent_per_hour", "projected_percent",
                    "remaining_seconds", "sample_count", "sample_span_seconds",
                    "confidence")}, resets_at=_iso_z(forecast.resets_at), **part)
        milestones, index = None, []
        if ident.window_minutes == 10080:
            read = None
            if shows_cycle:
                read = view.window or quota.window_view(self.conn, component, now)
                milestones = self.cycle("milestones", ident, read, read.segments[-1])
            index = self.milestone_index(ident, read, milestones)
        return window, forecast_row, milestones, index, due

    def parts(self, ident, component, view=None) -> list:
        """``(key, wire)`` of every part of a weekly window, oldest first. A
        window without a reset is one part under the key it always had, and
        its readings are not read for it."""
        if not (component.resets or component.opened_by or component.ended_by):
            return [(self.cycle_key("milestones", ident, component), {
                "index": 0, "count": 1, "opened_by": None,
                "start_at": _iso_z(component.start), "end_at": _iso_z(component.end),
                "peak_percent": component.summary.max_percent})]
        view = view or self.quota.window_view(self.conn, component, self.now)
        return [(self.cycle_key("milestones", ident, component, one.key),
                 self.segment(view, one)) for one in view.segments]

    def milestone_index(self, ident, read, current) -> list:
        """Every retained part of the identity's weeks, oldest first. ``read``
        is the window that is already read, ``current`` the part shown."""
        rows = []
        for component in self.quota.antigravity_components(
                self.conn, ident.identity, self.now):
            if not component.credible:
                continue
            known = (read if read is not None
                     and read.component.lo_ms == component.lo_ms else None)
            for key, wire in self.parts(ident, component, known):
                rows.append({
                    **self.identity(ident), "key": key, "segment": wire,
                    # Two accounts share every identity field while neither
                    # is named, so the row says whose window it belongs to.
                    "window_key": dashboard_resource_key("quota", SOURCE, *ident.identity),
                    "start_at": wire["start_at"], "end_at": wire["end_at"],
                    "reset_at": _iso_z(component.anchor),
                    "current": current is not None and current["key"] == key})
        return rows

    def cycle_key(self, resource: str, ident, component, segment_key: str = "") -> str:
        return dashboard_resource_key(
            resource, SOURCE, *ident.identity, component.summary.anchor_ms,
            *((segment_key,) if segment_key else ()))

    def cycle(self, resource: str, ident, view, segment=None) -> dict:
        """The percent milestones of one part of a week, or with no
        ``segment`` those of a whole 5-hour window, with its credits when it
        has any (``quota breakdown``)."""
        component = view.component
        shown = {
            **self.identity(ident),
            "key": self.cycle_key(resource, ident, component,
                                  "" if segment is None else segment.key),
            "cycle": {"reset_at": _iso_z(component.anchor),
                      "nominal_start_at": _iso_z(component.start),
                      "ends_at": _iso_z(component.end)}}
        numbered = segment is None and bool(view.credits)
        shown["milestones"] = tuple(
            {"percent": crossing.percent,
             "captured_at": _iso_z(crossing.reading.captured_at),
             "used_percent": crossing.reading.used_percent,
             **({"segment": crossing.segment} if numbered else {})}
            for crossing in view.walk.crossings
            if segment is None or crossing.segment == segment.index)
        if segment is not None:
            return {**shown, "segment": self.segment(view, segment)} if view.has_reset else shown
        return {**shown, **self.marks(view, self.quota.crossed_seven_day_reset(
            self.conn, view, self.now))}

    @staticmethod
    def marks(view, crossed: bool) -> dict:
        """What a 5-hour window carries only when it applies: its credits,
        and that the pool's weekly quota started again during it."""
        credits = () if view is None else view.credits
        return {**({"credits": tuple(
            {"credited_at": _iso_z(credit.effective_at),
             "prior_percent": credit.prior_percent,
             "post_percent": credit.first_percent}
            for credit in credits)} if credits else {}),
            **({"crossed_seven_day_reset": True} if crossed else {})}

    def blocks(self) -> dict:
        """The 5-hour cycles, newest first, and those whose resets could not
        be told apart."""
        quota = self.quota
        rows, withheld = [], []
        for ident in quota.quota_identities(self.population):
            if ident.window_minutes != 300:
                continue
            credible, ambiguous = quota.identity_blocks(self.conn, ident.identity, self.now)
            for block in credible:
                rows.append((block.component.summary.anchor_ms, ident, block))
            for component in ambiguous:
                withheld.append({**self.identity(ident),
                                 "reset_at": _iso_z(component.anchor),
                                 "reason": component.reason})
        rows.sort(key=lambda row: row[0], reverse=True)
        withheld.sort(key=lambda item: item["reset_at"], reverse=True)
        return {
            "rows": tuple({
                **self.identity(ident), "key": self.cycle_key("block", ident, block.component),
                "source": SOURCE,
                "reset_at": quota._ms_wire(anchor_ms),
                "nominal_start_at": quota._ms_wire(anchor_ms - ident.window_minutes * 60_000),
                "ends_at": quota._ms_wire(block.component.summary.hi_ms),
                "first_observed_at": quota._wire_text(block.first_at),
                "last_observed_at": quota._wire_text(block.last_at),
                "first_percent": block.first_percent,
                "current_percent": block.current_percent,
                **self.marks(block.view, block.crossed_seven_day_reset)}
                for anchor_ms, ident, block in rows[:HISTORY_LIMIT]),
            "total": len(rows), "withheld": tuple(withheld[:HISTORY_LIMIT])}


_NO_QUOTA = {"installation_state": "unreadable", "message": None,
             "last_reading_at": None, "sets": (), "forecasts": (),
             "blocks": {"rows": (), "total": 0, "withheld": ()}, "milestones": (),
             "milestone_index": ()}


def _read_quota(ctx: AntigravityReadContext) -> "tuple[dict, bool, bool, list]":
    """``(quota, recorded, applies_5h, due)``."""
    view = _QuotaView(ctx.stats_conn, ctx.now_utc)
    quota, Q = view.quota, view.Q
    if quota.AR.resets_pending(ctx.stats_conn):
        return ({**_NO_QUOTA, "installation_state": RESETS_PENDING,
                 "message": quota.PENDING_LINE}, True, False, [])
    sets, forecasts, milestones, index, due, captured = [], [], [], [], [], []
    fresh = applies_5h = False
    for profile, account in view.population.pairs:
        windows = []
        for ident in quota.quota_identities(
                view.population, profile=profile, account=account):
            window, forecast, cycle, parts, changes = view.window(ident)
            windows.append(window)
            forecasts.append(forecast)
            index.extend(parts)
            due.extend(changes)
            if cycle is not None:
                milestones.append(cycle)
            fresh = fresh or window["freshness"]["state"] == "fresh"
            applies_5h = applies_5h or (
                ident.window_minutes == 300 and window["state"] != Q.NOT_APPLICABLE)
            if window["reading"] is not None:
                captured.append(window["reading"]["captured_at"])
        # The set is named by what tells it apart: its profile, its account.
        label = " · ".join(windows[0]["label"].split(" · ")[1:])
        sets.append({
            "key": dashboard_resource_key("quota_set", SOURCE, profile, account),
            "label": label or None,
            **{name: windows[0][name] for name in (
                "profile_key", "account_key", "account_label") if name in windows[0]},
            "windows": tuple(windows)})
    state = quota.installation_state(
        view.population, ctx.data_dir, fresh=fresh, discovery=ctx.discovery)
    return ({
        "installation_state": state, "message": _INSTALLATION_MESSAGES.get(state),
        "last_reading_at": max(captured, default=None),
        "sets": tuple(sets), "forecasts": tuple(forecasts), "blocks": view.blocks(),
        "milestones": tuple(milestones), "milestone_index": tuple(index)},
        bool(sets), applies_5h, due)


def antigravity_alert_rows(stats_conn, *, limit: int) -> "tuple[dict, ...]":
    """The newest delivered Antigravity alerts, budget and quota ones joined
    before the cut, so neither kind displaces a newer row of the other."""
    import _cctally_antigravity_quota as quota
    findings = unreadable_alert_times(stats_conn)
    rows = [*antigravity_budget_alert_rows(stats_conn, limit=limit, findings=findings),
            *antigravity_quota_alert_rows(
                stats_conn, limit=limit, findings=findings,
                accounts=quota._load_registry(stats_conn))]
    rows.sort(key=lambda row: (alerted_at_order_key(row["alerted_at"]), row["threshold"]),
              reverse=True)
    return tuple(rows[:limit])


def antigravity_quota_alert_rows(stats_conn, *, limit: int, findings=(),
                                 accounts) -> "tuple[dict, ...]":
    """The newest delivered quota alerts (#1260), one per account, pool,
    window, part of the window and threshold. ``accounts`` is the registry: a
    row names its account when more than one is recorded. A row states what it
    counted from when a reset opened its part."""
    import _cctally_antigravity_quota as quota
    names = ("source", "source_root_key", "account_key", "logical_limit_key",
             "observed_slot", "window_minutes", "resets_at_utc", "threshold",
             "segment_key", "severity", "qualifying_percent", "alerted_at")
    found = stats_conn.execute(
        f"SELECT {', '.join(names)} FROM quota_threshold_events"
        " WHERE source = 'antigravity' AND disposition = 'alerted'"
        f" AND orphaned_at IS NULL{exclude_unreadable(findings, 'quota_threshold_events')}"
        f" ORDER BY {alerted_at_order_key_sql()} DESC, threshold DESC LIMIT ?",
        (limit,)).fetchall()
    resets: dict = {}
    rows = []
    for values in found:
        row = dict(zip(names, values))
        ident = (row["source_root_key"], row["account_key"], row["observed_slot"])
        opened = None
        if row["segment_key"]:
            if ident not in resets:
                resets[ident] = {
                    one.id: one for one in quota.AR.load_resets(stats_conn, ident)}
            opened = resets[ident].get(row["segment_key"])
        identity = quota.terminal_event_id(row)
        alerted = canonical_alerted_at(row["alerted_at"])
        key = row["account_key"]
        rows.append({
            "id": identity, "key": dashboard_resource_key("alert", SOURCE, identity),
            "source": SOURCE, "axis": "quota", "pool_id": row["logical_limit_key"],
            "bucket_id": row["observed_slot"], "window_minutes": row["window_minutes"],
            "threshold": row["threshold"], "severity": row["severity"],
            "percent": row["qualifying_percent"],
            "resets_at": quota._wire_text(row["resets_at_utc"]),
            "alerted_at": alerted, "created_at": alerted,
            **({} if opened is None else {"segment": {
                "opened_by": opened.kind, "start_at": _iso_z(opened.effective_at)}}),
            # The internal and the public names, as a Codex row has them.
            **({"account_key": key, "accountKey": key,
                "accountLabel": accounts.label(key)} if accounts.decorated else {})})
    return tuple(rows)


def antigravity_budget_alert_rows(stats_conn, *, limit: int,
                                  findings=()) -> "tuple[dict, ...]":
    """The newest delivered Antigravity budget alerts (§6.9): filtered
    before the limit, so no other vendor's row displaces one, and without a
    threshold that S2 latched as suppressed or a time that cannot be read
    (#575)."""
    import _lib_journal
    order = alerted_at_order_key_sql()
    readable = exclude_unreadable(findings, "budget_milestones")
    rows = []
    for start, period, threshold, budget, spent, percent, alerted in stats_conn.execute(
            "SELECT period_start_at, period, threshold, budget_usd, spent_usd,"
            " consumption_pct, alerted_at FROM budget_milestones"
            f" WHERE vendor = 'antigravity' AND alerted_at IS NOT NULL{readable}"
            f" ORDER BY {order} DESC, threshold DESC LIMIT ?", (limit,)):
        identity = _lib_journal.evt_id("bm", "*", SOURCE, start, period, threshold)
        alerted = canonical_alerted_at(alerted)
        rows.append({
            "id": identity, "key": dashboard_resource_key("alert", SOURCE, identity),
            "source": SOURCE, "axis": "antigravity_budget", "period": period,
            "period_start_at": start, "threshold": threshold, "value": percent,
            "budget_usd": budget, "spent_usd": spent,
            "alerted_at": alerted, "created_at": alerted})
    return tuple(rows)


def _read_live(ctx: AntigravityReadContext) -> _Live:
    """Read stats.db. A refusal of the whole build (``StatsReadInterrupted``)
    passes through; an index without these tables has recorded nothing."""
    import _cctally_antigravity_weeks as weeks
    quota: dict = dict(_NO_QUOTA)
    span = {"cut": ctx.now_utc, "as_of": max(ctx.weeks_as_of or ctx.now_utc, ctx.now_utc)}
    weekly = None
    failed = False
    recorded = applies_5h = False
    due: list = []
    alerts: tuple = ()
    try:
        quota, recorded, applies_5h, due = _read_quota(ctx)
        weekly = weeks.read_weekly_limits(ctx.stats_conn, **span)
        alerts = antigravity_alert_rows(ctx.stats_conn, limit=HISTORY_LIMIT)
    except sqlite3.Error as exc:
        failed = "no such table" not in str(exc)
        if not failed:
            quota["installation_state"] = "integration_not_installed"
            quota["message"] = _INSTALLATION_MESSAGES["integration_not_installed"]
    if weekly is None:
        weekly = (weeks.unreadable_limits if failed else weeks.unrecorded_limits)(**span)
    return _Live(quota, alerts, recorded, applies_5h, tuple(due), weekly, failed)


# ── the Weekly view (#1267) ───────────────────────────────────────────────

def _amounts(agg) -> "dict | None":
    if agg is None:
        return None
    figures = _figures(agg)
    return {name: figures[name] for name in ("cost_usd", "total_tokens", "calls")}


def _weekly(ctx: AntigravityReadContext, generation: "AccountingGeneration | None",
            live: _Live) -> "tuple[dict | None, list]":
    """``(weekly, due)``: the quota weeks of both limits over the calls at
    hand, by the command's own adapter, and when the clock alone changes them
    (D2 to D7). ``None`` while no finished read vouches for the calls."""
    import _cctally_antigravity_weeks as weeks
    import _lib_antigravity_report as report
    if generation is None:
        return None, []
    since, _calls = _weeks_since(ctx)
    bounds = {} if ctx.weeks_start is not None else {"since": since, "newest": WEEKS_SHOWN}
    built = weeks.build_antigravity_weeks(
        live.weekly, generation.week_calls, range_start=since, tz=ctx.tz,
        week_start_idx=ctx.week_start_idx, **bounds)
    unknown = dict.fromkeys(_row(report.Aggregate(key="")))
    rows, limits = [], []
    passing = []                # what leaves the view when its start passes it
    due = []
    for limit in built.limits:
        for week in reversed(limit.weeks):
            due += (week.start, week.end)
            passing.append(week.start)
            rows.append({
                "key": week.key, "limit_key": limit.key,
                # internal fallback: host-local intentional (tz is None)
                "label": week.start.astimezone(ctx.tz).date().isoformat(),
                "start_at": _iso_z(week.start), "end_at": _iso_z(week.end),
                "resets_at": _iso_z(week.resets_at), "week_source": week.source,
                "used_percent": week.used_percent, "dollars_per_percent": week.rate,
                "dollars_per_percent_withheld_reason": week.rate_withheld,
                "figures_withheld_reason": week.figures_withheld,
                "is_current": week.is_current,
                **(unknown if week.figures is None else _row(week.figures))})
        if limit.outside_from is not None and not limit.weeks:
            passing.append(limit.outside_from)
        limits.append({
            "key": limit.key, "label": limit.label, "pool_id": limit.bucket_id,
            "profile_label": limit.profile_label, "account_label": limit.account_label,
            "state": limit.state, "message": limit.message,
            "withheld": tuple({"resets_at": _iso_z(resets_at), "reason": reason}
                              for _start, resets_at, reason, _percent in limit.withheld),
            "outside": _amounts(limit.outside),
            "population_start_at": _iso_z(limit.counted_from)})
    for pool, _reason, _agg in built.unassigned:
        passing.append(next(at for at in generation.week_calls.instants(pool)
                            if at >= since))
    if bounds:
        due += (at + WEEKS_SPAN + dt.timedelta(microseconds=1) for at in passing)
    return {
        "rows": tuple(rows), "limits": tuple(limits),
        "unassigned": tuple({"pool_id": pool, "reason": reason, **_amounts(agg)}
                            for pool, reason, agg in built.unassigned),
        "totals": _amounts(built.totals),
        "coverage": _coverage_wire(generation.weeks_coverage, built.totals,
                                   generation.settled, ctx.tz)}, due


# ── the state ─────────────────────────────────────────────────────────────

def _budget_now(held, block: Mapping, raw_config: Mapping, *, now_utc: dt.datetime, tz):
    """``(status, covered)``: the budget as configured now, with the spend
    ``held`` (the status of an earlier read, or None) measured over the same
    period; ``covered`` is false when it measured none of it."""
    import _cctally_milestones as milestones
    if (held is not None and held.period_start <= now_utc < held.period_end
            and held.fingerprint == milestones.antigravity_budget_fingerprint(block)):
        return held, True
    fresh = milestones.antigravity_budget_status(
        None, None, raw_config, now=now_utc, tz=tz)
    if held is None or (fresh.period, fresh.period_start) != (
            held.period, held.period_start):
        return fresh, False
    # An edited budget over the same period: the held spend counts.
    return dataclasses.replace(
        fresh, priced_lower_bound=held.priced_lower_bound, coverage=held.coverage,
        coverage_reason=held.coverage_reason, verdict=milestones._antigravity_verdict(
            fresh.amount, held.priced_lower_bound, held.coverage,
            fresh.alert_thresholds)), True


def _spend_known_now(raw_config: Mapping, now_utc: dt.datetime):
    """The configured budget's status from finished reads alone: the store
    when it is settled, else the generation the dashboard still shows; None
    when neither covers the period. Never starts a read of Antigravity's
    files. The period is the alert worker's own, in the configured zone."""
    import _cctally_db
    import _cctally_milestones as milestones
    discovery = ingest.default_discovery()
    try:
        with _cache_session() as session, _snapshot(session.conn):
            conn = session.conn
            if _cctally_db.accounting_admits_antigravity(conn):
                selection = ingest.resolve_selection(conn, discovery)
                if ingest.settled_read(conn, selection, discovery).ok:
                    return milestones.antigravity_budget_status(
                        None, conn, raw_config, now=now_utc, discovery=discovery)
    except _STORE_ERRORS:
        pass
    last = _PUBLISHED
    if last is not None and last.data_dir == str(_cctally_core.APP_DIR) \
            and last.build.held is not None:
        status, covered = _budget_now(
            last.build.held.budget, _cctally_core._get_antigravity_budget_config(raw_config),
            raw_config, now_utc=now_utc, tz=milestones.CONFIGURED_TZ)
        if covered:
            return status
    if ingest.roots_absent_now(discovery):
        return milestones.antigravity_budget_status(None, None, raw_config, now=now_utc)
    return None


def latch_before_arming(raw_config: Mapping, *, now_utc: dt.datetime) -> bool:
    """Before the alert switch turns on (§6.10): record as suppressed every
    threshold the known spend has already crossed, so none is announced as
    new. Called under the ``config_writer_lock`` hold that then saves
    ``raw_config``. False when that spend is unknown, or its record could not
    be written: the switch must then stay off."""
    import _cctally_journal as jr
    import _cctally_milestones as milestones
    status = _spend_known_now(raw_config, now_utc)
    if status is None:
        return False
    try:
        for attempt in range(1 + LATCH_RETRIES):
            if attempt:
                # An event the index has not folded: fold it, then look again.
                jr.run_stats_ingest(mode="authoritative", timeout_s=2)
            with contextlib.closing(_cctally_core.open_db()) as stats:
                appended = milestones.append_antigravity_latches(
                    status, milestones.antigravity_latched_thresholds(
                        stats, status.period_start, status.period),
                    frontier=jr._read_cursor(stats), now=now_utc)
            if appended is not None:
                return True
    except Exception as exc:  # noqa: BLE001 — unrecorded is "stay off"
        _eprint(f"[antigravity-budget] arming refused: {exc}")
    return False


def _budget_wire(ctx: AntigravityReadContext,
                 generation: "AccountingGeneration | None") -> "tuple[dict, bool]":
    """``(domain, configured)``. The settings and latches are always the
    current ones; the spend is the generation's, with its own instant."""
    import _cctally_milestones as milestones
    block, invalid = _budget_block(ctx)
    if block is None:
        return {"status": None, "not_configured": not invalid,
                "status_unavailable": invalid}, invalid
    status, covered = _budget_now(
        generation.budget if generation is not None else None, block, ctx.raw_config,
        now_utc=ctx.now_utc, tz=ctx.tz)
    as_of = generation.as_of if covered else None
    reason = status.coverage_reason
    return {"status": {
        "amount_usd": status.amount, "period": status.period,
        "period_start_at": _iso_z(status.period_start),
        "period_end_at": _iso_z(status.period_end),
        "priced_lower_bound_usd": status.priced_lower_bound,
        "consumption_pct": status.consumption_pct,
        # An error's own text can name a file.
        "coverage": {"state": status.coverage,
                     "reason": "unavailable" if reason and os.sep in reason else reason},
        "verdict": status.verdict, "alerts_enabled": status.alerts_enabled,
        "alert_thresholds": status.alert_thresholds,
        "alerts_latched": milestones.antigravity_latched_thresholds(
            ctx.stats_conn, status.period_start, status.period),
        "as_of": _iso_z(as_of),
        "not_applicable": ("trailing_24h", "pace", "projection")},
        "not_configured": False, "status_unavailable": False}, True


def _capabilities(live: _Live) -> dict:
    record = CapabilityRecord
    quota_state = str(live.quota["installation_state"])

    def quota(applies: bool, semantics: str) -> CapabilityRecord:
        if not live.recorded or quota_state == RESETS_PENDING:
            return record("unavailable", quota_state)
        return (record("derived", semantics) if applies
                else record("not_applicable", "plan-has-no-window"))
    return {
        "hero": record("supported", "calendar-week"),
        "daily": record("supported", "calendar-day"),
        "weekly": record("supported", "quota-week"),
        "monthly": record("supported", "calendar-month"),
        "sessions": record("supported", "conversations"),
        "projects": record("supported", "git-root"),
        "forensics": record("supported", "cache-read-share"),
        "quota": quota(True, "quota-pools"),
        "blocks": quota(live.applies_5h, "quota-pool-cycles"),
        "forecast": quota(True, "quota-pool-windows"),
        "trend": record("unavailable", "spend-not-attributed-to-quota"),
        "budget": record("supported", "calendar-period"),
        "alerts": record("supported", "budget-and-quota"),
        "diagnosis": record("supported", "calendar-week"),
        "conversations": record("deferred", "not-supported-yet"),
    }


def _sync_result(worker: WorkerView, accounting: _Accounting,
                 prior: "Mapping[str, object] | None") -> dict:
    """The newest manual check this build's own read confirms (§6.10)."""
    result = dict(prior or {"finished_id": 0, "status": None, "warnings": ()})
    check = worker.check
    if check is None or check.request_id <= int(result["finished_id"]):
        return result
    settled = accounting.settled
    if (check.ended_ok and settled is not None and not accounting.failed
            and settled.at_or_after(check.walk_seq)):
        return {"finished_id": check.request_id,
                "status": "ok" if settled.complete else "incomplete", "warnings": ()}
    warnings = tuple(check.warnings) or _ATTEMPT_WARNINGS.get(worker.last_attempt, ())
    if check.ended_ok and worker.last_attempt not in _ATTEMPT_WARNINGS:
        return result           # another walk is installing: it will settle
    return {"finished_id": check.request_id, "status": "failed", "warnings": warnings}


#: Live values the clock moves by itself. They stay out of the version, as
#: Codex's do: an unchanged store keeps one version.
_CLOCK_FIELDS = frozenset(("rate_percent_per_hour", "projected_percent",
                           "remaining_seconds", "confidence"))
#: The start of a limit's population without a week moves with every build.
#: What it leaves out is seen in the amounts.
_WEEKS_CLOCK_FIELDS = frozenset(("population_start_at",))


def _without_clock(value, fields=_CLOCK_FIELDS):
    if isinstance(value, Mapping):
        return {key: _without_clock(item, fields) for key, item in value.items()
                if key not in fields}
    return ([_without_clock(item, fields) for item in value]
            if isinstance(value, (tuple, list)) else value)


def _same_state(one: SourceDashboardState, other: SourceDashboardState) -> bool:
    """Whether ``one`` would show nothing that ``other`` does not."""
    return one == other or (
        all(getattr(one, field.name) == getattr(other, field.name)
            for field in dataclasses.fields(one) if field.name != "data")
        and _without_clock(one.data, _WEEKS_CLOCK_FIELDS)
        == _without_clock(other.data, _WEEKS_CLOCK_FIELDS))


def _publish(ctx: AntigravityReadContext, accounting: _Accounting, live: _Live, *,
             worker: WorkerView, sync: Mapping, stats_digest: str) -> AntigravityBuild:
    """Decide availability, freshness, warnings and participation (§6.5,
    §6.7-§6.9) and wrap them in the published state."""
    generation = accounting.generation
    absent = generation is not None and generation.absent
    failure = None if absent else next(
        iter(_ATTEMPT_WARNINGS.get(worker.last_attempt, ())), None)
    budget, configured = _budget_wire(ctx, generation)
    evidence = live.recorded or configured or bool(live.alerts)
    codes: "list[str]" = [failure] if failure else []
    if live.failed:
        codes.append("antigravity_quota_unreadable")
    data = None
    weeks_due: list = []
    version = ""
    freshness = "stale"
    waiting = worker.enabled and not worker.first_attempt_done and not accounting.unadmitted
    if generation is not None:
        stale = bool(failure) or (accounting.failed and not absent)
        freshness = "stale" if stale else "fresh"
        quiet = not generation.active and not generation.issues
        participation = (NEUTRAL if quiet and not evidence and not stale
                         else PARTICIPATING)
        codes.extend(generation.issues)
        if absent:
            codes.append("antigravity_store_absent")
        availability = ("empty" if participation == NEUTRAL
                        else "partial" if stale or generation.issues or live.failed
                        else "ok")
    else:
        participation = (UNREAD if accounting.kind == NOT_READ and not evidence
                         else PARTICIPATING)
        if not waiting:
            codes.append("antigravity_unavailable" if accounting.unadmitted
                         else "antigravity_not_read")
        availability = "partial" if evidence or waiting else "unavailable"
        if waiting and not evidence:
            version = f"hydrating:{SOURCE}"
    if generation is not None or evidence:
        accounted = generation.data if generation is not None else dict.fromkeys(
            ("hero", "periods", "sessions", "projects", "cache_report", "coverage"))
        status = budget["status"]
        weekly, weeks_due = _weekly(ctx, generation, live)
        data = {**accounted, "weekly": weekly, "quota": live.quota, "budget": budget, "alerts": {
            "rows": live.alerts, "projected_thresholds": (),
            "actual_thresholds": status["alert_thresholds"] if status else ()}}
        version = SOURCE + ":" + _digest(
            generation.content if generation is not None else accounting.kind,
            _without_clock(weekly, _WEEKS_CLOCK_FIELDS),
            _without_clock(live.quota), live.alerts, budget, availability, freshness,
            codes)[:32]
    quota_state = live.quota["installation_state"]
    finished = generation.settled.finished_utc if generation is not None else None
    due = [*live.due, *weeks_due, ctx.calendar_window("calendar-day")[1]]
    if generation is not None and generation.next_eligible is not None:
        due.append(generation.next_eligible)
    next_due = min(at for at in due if at > ctx.now_utc)
    state = SourceDashboardState(
        source=SOURCE, availability=availability, freshness=freshness,
        warnings=tuple(_warning(code) for code in codes), data_version=version,
        # Absence is proven by the read itself, not by a walk.
        last_success_at=(generation.as_of if absent else None if finished is None
                         else dt.datetime.fromisoformat(finished.replace("Z", "+00:00"))),
        capabilities=_capabilities(live) if data is not None else {}, data=data,
        domain_freshness={
            "hero": freshness, "sessions": freshness,
            "quota": "stale" if quota_state in ("stale", "unreadable") else "fresh"},
        combined_accounting={"accounting": accounting.kind},
        aggregate_scope=None if generation is None else build_aggregate_scope(
            aggregate_range(generation.range_start.isoformat(),
                            generation.as_of.isoformat())),
        # Antigravity publishes no metadata health: that is Codex's.
        metadata_health=None,
        clock_data={NEXT_DUE_KEY: next_due},
        participation=participation, sync=sync)
    return AntigravityBuild(
        state=state, held=generation,
        accounting_key=(generation.accounting_key if generation is not None
                        else accounting.kind),
        stats_digest=stats_digest,
        next_due=next_due,
        has_data=accounting.any_calls or live.recorded,
        read_failed=accounting.failed or live.failed, unsettled=accounting.unsettled,
        accounting=accounting)


def _read_stats(ctx: AntigravityReadContext) -> "tuple[str, _Live]":
    """``(digest, live)``. A commit between the relations is read once more;
    the digest is always the older read's, so a further one is seen by the
    next build."""
    digest = antigravity_stats_digest(ctx.stats_conn)
    live = _read_live(ctx)
    after = antigravity_stats_digest(ctx.stats_conn)
    return (digest, live) if after == digest else (after, _read_live(ctx))


def build_antigravity_state(
    ctx: AntigravityReadContext, *, worker: WorkerView,
    held: "AccountingGeneration | None" = None,
    prior_sync: "Mapping[str, object] | None" = None,
) -> AntigravityBuild:
    """Build the Antigravity source at ``ctx.now_utc``. The caller takes
    ``worker`` before it opens ``ctx.cache_conn``, and passes back the last
    build's ``held`` and ``state.sync``. Reads only."""
    accounting = _read_accounting(ctx, held)
    stats_digest, live = _read_stats(ctx)
    return _publish(ctx, accounting, live, worker=worker,
                    sync=_sync_result(worker, accounting, prior_sync),
                    stats_digest=stats_digest)


def refresh_antigravity_live(ctx: AntigravityReadContext, prior: AntigravityBuild, *,
                             worker: WorkerView) -> AntigravityBuild:
    """``prior`` with everything but its accounting read again: what a clock
    alone can change."""
    stats_digest, live = _read_stats(ctx)
    return _publish(ctx, prior.accounting, live, worker=worker,
                    sync=prior.state.sync, stats_digest=stats_digest)


# ── build to build ────────────────────────────────────────────────────────

#: How often an otherwise unchanged state is read again for the clock alone.
LIVE_REFRESH = dt.timedelta(minutes=1)


def _without_accounting(warning: "SourceDashboardWarning | None", *, participation: str,
                        version: str = "") -> SourceDashboardState:
    """A state from which nothing was read."""
    return SourceDashboardState(
        source=SOURCE, availability="unavailable" if warning else "partial",
        freshness="stale", warnings=(warning,) if warning else (),
        data_version=version, last_success_at=None, capabilities={}, data=None,
        domain_freshness=dict.fromkeys(("hero", "quota", "sessions"), "stale"),
        combined_accounting={"accounting": PENDING}, metadata_health=None,
        participation=participation)


def hydrating_state() -> SourceDashboardState:
    """The state of a frame that has read no store yet."""
    return _without_accounting(None, participation=UNREAD,
                               version=f"hydrating:{SOURCE}")


_BUILD_FAILED = SourceDashboardWarning(
    "source_build_failed", "Source data could not be built.", "read_model")


def failed_state(*, participation: str = PARTICIPATING) -> SourceDashboardState:
    """The state of a source that could not be built and has nothing older
    to show."""
    return _without_accounting(_BUILD_FAILED, participation=participation)


@dataclasses.dataclass(frozen=True)
class _Published:
    """The last build of this process and what it was made from."""

    data_dir: str
    build: AntigravityBuild
    inputs: "str | None"
    outcome: tuple
    read_at: dt.datetime


_PUBLISHED: "_Published | None" = None
#: The failure last logged: one that lasts is written once, not every tick.
_LOGGED_FAILURE: "str | None" = None


def _outcome(worker: WorkerView) -> tuple:
    """What a worker's record decides in a state."""
    return (worker.first_attempt_done, worker.last_attempt, worker.last_walk_seq,
            worker.check)


def next_antigravity_build(open_context: "Callable[[], contextlib.AbstractContextManager]",
                           ) -> AntigravityBuild:
    """The Antigravity state of this rebuild (§6.4 *Idle ticks*).

    Returns the last build itself while nothing it was made from changed: the
    accounting's inputs, the stats digest and the worker's outcome. The clock
    alone reads the live part again, at each due instant and once a minute.
    A build whose read failed or was unsettled is always made again.
    ``open_context`` yields the read context; it is entered after the
    worker's record was taken. An unexpected failure leaves the last figures,
    marked stale, or none: it never reaches Claude or Codex."""
    global _PUBLISHED, _LOGGED_FAILURE
    worker = worker_view()
    outcome = _outcome(worker)
    last = None
    ctx = None
    try:
        with open_context() as ctx:
            data_dir = os.fspath(ctx.data_dir)
            if _PUBLISHED is not None and _PUBLISHED.data_dir == data_dir:
                last = _PUBLISHED
            inputs = antigravity_inputs_key(ctx)
            build = None if last is None else _unchanged(ctx, last, inputs, outcome, worker)
            if build is not None and build is last.build:
                return _tell_worker(build)
            if build is None:
                build = build_antigravity_state(
                    ctx, worker=worker, held=last.build.held if last else None,
                    prior_sync=last.build.state.sync if last else None)
            if last is not None and _same_state(build.state, last.build.state):
                # Nothing to publish: keep the object the clients have.
                build = dataclasses.replace(build, state=last.build.state)
            _PUBLISHED = _Published(data_dir, build, inputs, outcome, ctx.now_utc)
            _LOGGED_FAILURE = None
    except Exception as exc:  # noqa: BLE001 — this source's own failure
        build = _failed_build(ctx, last, exc)
    return _tell_worker(build)


def _tell_worker(build: AntigravityBuild) -> AntigravityBuild:
    """``build`` itself, after the worker heard what it still lacks: also
    when nothing changed, because the last attempt may have met a lock."""
    active, data = active_worker(), build.state.data
    if active is not None and build.unsettled:
        active.note_unsettled()
    if (active is not None and isinstance(data, Mapping)
            and data["quota"]["installation_state"] == RESETS_PENDING):
        active.note_resets_pending()
    return build


def _unchanged(ctx, last: _Published, inputs, outcome,
               worker) -> "AntigravityBuild | None":
    """The last build itself or with its live part read again, or ``None``
    when it must be built."""
    prior = last.build
    generation = prior.held
    if (prior.read_failed or prior.unsettled or generation is None
            or prior.accounting.kind != CURRENT or outcome != last.outcome
            or inputs is None or inputs != generation.base_key
            or not last.read_at <= ctx.now_utc
            or (generation.next_eligible is not None
                and ctx.now_utc >= generation.next_eligible)):
        return None
    if (ctx.now_utc - last.read_at < LIVE_REFRESH and ctx.now_utc < prior.next_due
            and antigravity_stats_digest(ctx.stats_conn) == prior.stats_digest):
        return prior
    return refresh_antigravity_live(ctx, prior, worker=worker)


def _failed_build(ctx, last: "_Published | None", exc: Exception) -> AntigravityBuild:
    global _LOGGED_FAILURE
    if _LOGGED_FAILURE != repr(exc):
        import _lib_log
        _LOGGED_FAILURE = repr(exc)
        _lib_log.get_logger("dashboard").error(
            "antigravity source build failed: %s", type(exc).__name__, exc_info=True)
    absent = ctx is not None and _absent_or_unknown(ctx)
    if last is not None and last.build.state.data is not None:
        state = last.build.state
        if not absent or state.participation != NEUTRAL:
            state = dataclasses.replace(
                state, availability="partial", freshness="stale",
                participation=PARTICIPATING,
                warnings=(_BUILD_FAILED, *state.warnings))
        return dataclasses.replace(last.build, state=state, read_failed=True)
    return AntigravityBuild(
        state=failed_state(participation=NEUTRAL if absent else PARTICIPATING),
        held=None, accounting_key="failed", stats_digest="", next_due=None,
        has_data=False, read_failed=True, unsettled=False)


def publication_suffix(build: AntigravityBuild) -> str:
    """What the snapshot's change signal gains while Antigravity takes part
    in All: an open detail is read again when it moves."""
    if build.state.participation != PARTICIPATING:
        return ""
    return ".g" + _digest(build.accounting_key, build.stats_digest)[:16]


# ── details ───────────────────────────────────────────────────────────────

def not_read_refusal():
    """What a request raises while no finished read vouches for the store."""
    import _cctally_read_model_serving as serving
    return serving.SourceRebuilding((SOURCE,), _warning("antigravity_not_read"))


def resets_pending_refusal():
    """What a request for quota raises while the stored readings were not
    looked through for resets yet: a request never does that work itself."""
    import _cctally_antigravity_quota as quota
    import _cctally_read_model_serving as serving
    return serving.SourceRebuilding((SOURCE,), SourceDashboardWarning(
        "antigravity_resets_pending", quota.PENDING_LINE, "quota"))


def antigravity_detail(ctx: AntigravityReadContext, resource: str, key: str) -> dict:
    """One row's detail: a ``session``, ``project``, ``block`` or
    ``milestones`` key this source published. Raises ``SourceRebuilding``
    when no finished read vouches for the store, or its resets were not
    looked for yet, and ``KeyError`` for a key it does not know."""
    if resource in ("block", "milestones"):
        view = _QuotaView(ctx.stats_conn, ctx.now_utc)
        if view.quota.AR.resets_pending(ctx.stats_conn):
            raise resets_pending_refusal()
        return {"source": SOURCE, **_quota_detail(view, resource, key)}
    if resource not in ("session", "project"):
        raise KeyError(resource)
    return _accounting_detail(ctx, resource, key)


def _quota_detail(view: _QuotaView, resource: str, key: str) -> dict:
    quota = view.quota
    weekly = resource == "milestones"
    for ident in quota.quota_identities(view.population):
        if (ident.window_minutes == 10080) != weekly:
            continue
        for component in quota.antigravity_components(view.conn, ident.identity, view.now):
            if not component.credible:
                continue
            names = ([name for name, _wire in view.parts(ident, component)]
                     if weekly else [view.cycle_key(resource, ident, component)])
            if key in names:
                read = quota.window_view(view.conn, component, view.now)
                return view.cycle(resource, ident, read,
                                  read.segments[names.index(key)] if weekly else None)
    raise KeyError(key)


def _accounting_detail(ctx: AntigravityReadContext, resource: str, key: str) -> dict:
    import _cctally_db
    import _cctally_read_model_serving as serving
    import _cctally_source_analytics as source_analytics
    import _lib_antigravity_report as report
    conn = ctx.cache_conn
    if conn is None:
        raise not_read_refusal()
    with _snapshot(conn):
        settled = None
        if _cctally_db.accounting_admits_antigravity(conn):
            selection = ingest.resolve_selection(conn, ctx.discovery)
            settled = ingest.settled_read(conn, selection, ctx.discovery)
        if settled is None or not settled.ok:
            raise not_read_refusal()
        attempts = ingest.read_attempts(conn, selection, ctx.range_start, ctx.now_utc)
        known = {row.conversation_key for row in attempts}
        project_rows = source_analytics.antigravity_project_rows(conn, known)
        family = (_family(conn, [k for k in known if _session_key(k) == key], known)
                  if resource == "session" else {})
    population, projects = _labelled(source_analytics.antigravity_population(
        None, attempts, project_rows=project_rows))
    chosen = [item for item in population if key == (
        _session_key(item.conversation_key) if resource == "session" else item.project_key)]
    if not chosen:
        raise KeyError(key)
    measured = _measured(chosen)
    sessions, totals = report.aggregate_sessions(measured)
    rows = _session_rows(reversed(sessions), projects)
    if resource == "session":
        return {**rows[0], **family}
    daily, _totals = report.aggregate_buckets(measured, "daily", ctx.tz)
    return {
        "key": key, "source": SOURCE, "label": rows[0]["project"],
        "session_count": len(rows), "first_seen": totals.first_utc,
        "last_seen": totals.last_utc, **_row(totals),
        "sessions": rows[:HISTORY_LIMIT],
        "daily": tuple({"label": agg.key, **_row(agg)} for agg in daily)}


def _family(conn, conversation_keys, known) -> dict:
    """The parent and children of one conversation, as this source's own
    keys and only for sessions the range shows."""
    for key in conversation_keys:
        row = conn.execute(
            "SELECT lineage_root_key, native_conversation_id, parent_native_id"
            " FROM antigravity_conversations WHERE conversation_key = ?", (key,)).fetchone()
        if row is None:
            continue
        lineage, native, parent = row

        def related(column, value) -> list:
            return [] if not value else sorted(
                _session_key(found) for (found,) in conn.execute(
                    "SELECT conversation_key FROM antigravity_conversations"
                    " WHERE lineage_root_key = ? AND " + column + " = ?", (lineage, value))
                if found in known)
        return {"parent_key": next(iter(related("native_conversation_id", parent)), None),
                "child_keys": related("parent_native_id", native)}
    return {"parent_key": None, "child_keys": []}
