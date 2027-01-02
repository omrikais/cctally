"""#787 / #861 store authority services (spec 5.1, 5.4–5.8, 5.10, 5.13).

Thin typed services over the existing openers and mutation functions:

- `QueryService`: query sessions over ``mode=ro`` connections, governed by a
  composed authorizer, one snapshot transaction and a frozen identity vector.
- `WriterService.request_writer`: schema-current-only connections for the
  restricted request entry points (spec 5.9).
- `StartupService.ensure`: the existing full opener at the caller's authority.

No authority state lives here: it lives in `_cctally_core`, which
`tests/conftest.py` never reloads, so reloading this module mid-scope keeps
the caller's authority.

A query never creates, migrates, recovers, launches or ingests (spec 5.4):

- maintenance lock files are opened ``O_RDONLY`` and never created; a missing
  lock means ``absent``;
- no ``mkdir``, ``chmod``, marker, log, launch record or config write;
- cache.db / conversations.db may gain ``-shm`` and a 0-byte zero-frame
  ``-wal``; stats.db gains no sidecar at all (a WAL-mode header, any WAL/SHM,
  a ``-journal`` or a recovery artifact refuses the stats session);
- the data directory must be 0700 and owned by the user, else
  ``unavailable``.
"""
from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import errno
import fcntl
import hashlib
import importlib
import math
import os
import pathlib
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import weakref
from typing import Any, Callable, Mapping

import _cctally_core
import _lib_cpu_pacer

#: The stores of the transcript index (#945): one index of each provider,
#: whose file is whatever generation serves now, and the kept copies.
_TRANSCRIPT_STORES = ("transcripts-claude", "transcripts-codex",
                      "transcripts-kept")
_STORES = ("stats", "cache") + _TRANSCRIPT_STORES
_ATTACH_ALIAS = {"cache": "cache_db"}
_POLICIES = ("interactive", "command", "diagnostic")
#: The temp store every query connection selects (MEMORY: a query writes no
#: temporary file). A module constant, like `_cctally_store.WRITER_TEMP_STORE`,
#: so the #902 plan guard can judge the same statements under a FILE control.
QUERY_TEMP_STORE = "MEMORY"
_POLL_S = 0.02
_INTERACTIVE_ATTEMPTS = 3
_INTERACTIVE_BUSY_CAP_S = 0.25
#: Reasons a diagnostic session admits read-only, handing the readiness to its
#: caller (spec 5.12 "Schema admission (frozen)").
_DIAGNOSTIC_ADMITTED = frozenset({
    "schema_behind", "schema_ahead", "recovery_pending",
})
#: The schema-mismatch readiness reasons a query caller may tolerate for one
#: plain SELECT of tables whose shape it checks itself (`tolerate`): a reader
#: base ran through a raw ``mode=ro`` open whatever the schema (R8).
SCHEMA_MISMATCH_REASONS = frozenset({
    "schema_behind", "schema_ahead",
})
#: PRAGMAs that change persistent state when given a value (spec 5.2). Their
#: read forms (``PRAGMA user_version``) stay allowed: the snapshot protocol
#: reads them.
_DENIED_PRAGMA_SETTERS = frozenset({
    "journal_mode", "user_version", "auto_vacuum", "application_id",
    "page_size", "schema_version", "locking_mode",
})
#: PRAGMAs that act whenever they run.
_DENIED_PRAGMA_ACTIONS = frozenset({
    "wal_checkpoint", "incremental_vacuum", "optimize",
})
_WRITE_ACTIONS = frozenset({
    sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_INDEX,
    sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_INDEX,
    sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW,
    sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_CREATE_VTABLE,
    sqlite3.SQLITE_DROP_VTABLE,
})
#: Statements the authorizer never sees (SQLite reports no action for plain
#: VACUUM or REINDEX); ``mode=ro`` refuses their main-file effect, and the
#: connection refuses them outright so a TEMP-only form is not run either.
_REFUSED_LEADING_KEYWORDS = ("VACUUM", "REINDEX")

#: The read forms of the PRAGMAs readers query (#1216 §5.6: the one shared
#: read classification). An argument-free PRAGMA reads only without an
#: argument, which would set it; a table-valued PRAGMA's argument names a
#: table, so it reads with any argument.
_READ_PRAGMAS = frozenset({
    "database_list", "journal_mode", "user_version", "schema_version",
    "page_count", "page_size", "freelist_count", "data_version",
    "application_id", "encoding", "compile_options", "temp_store"})
_READ_TABLE_PRAGMAS = frozenset({
    "table_info", "table_xinfo", "index_list", "index_info",
    "index_xinfo", "foreign_key_list", "table_list"})


def pragma_reads_only(name, argument) -> bool:
    """Whether ``PRAGMA name`` with ``argument`` (``None``: no argument) only
    reads: `StatementReader`'s reuse rule and the query authorizer's taint
    rule, by PRAGMA name and argument (#1216 §5.6, review R5)."""
    name = str(name or "").lower().rsplit(".", 1)[-1]
    if name in _READ_TABLE_PRAGMAS:
        return True
    return name in _READ_PRAGMAS and argument is None


#: One kept doctor connection per gather (#1216 §5.6): published by
#: `_cctally_doctor._doctor_gather_state_admitted` for its own diagnostic
#: sessions only. The cache keep exists only while the gather holds the
#: shared cache maintenance lock, and both are closed before it releases it.
DIAGNOSTIC_CACHE_KEEP: "contextvars.ContextVar[_KeptConnection | None]" = (
    contextvars.ContextVar("cctally_diagnostic_cache_keep", default=None))
DIAGNOSTIC_STATS_KEEP: "contextvars.ContextVar[_KeptConnection | None]" = (
    contextvars.ContextVar("cctally_diagnostic_stats_keep", default=None))

_CURSOR_EXECUTE = sqlite3.Cursor.execute
_CURSOR_EXECUTEMANY = sqlite3.Cursor.executemany
_CURSOR_FETCHONE = sqlite3.Cursor.fetchone
_CURSOR_FETCHMANY = sqlite3.Cursor.fetchmany
_CURSOR_FETCHALL = sqlite3.Cursor.fetchall
_CURSOR_NEXT = sqlite3.Cursor.__next__


class _QueryCursor(sqlite3.Cursor):
    """Every cursor of a query connection (#1216 §5.6, review N3).

    A statement that raises marks the read unit that created the cursor
    failed, so its connection is never kept for another unit, even when the
    borrower caught the error. The C fetch methods do not call ``__next__``,
    so each is overridden on its own. Normal exhaustion (``StopIteration``)
    is a clean end, never a failure."""

    #: The `_AuthorizerState` of the unit that created this cursor.
    _unit = None

    def _mark_failed(self) -> None:
        unit = self._unit
        if unit is not None:
            unit.failed = True

    def execute(self, sql, *args, **kwargs):
        try:
            return _CURSOR_EXECUTE(self, sql, *args, **kwargs)
        except sqlite3.Error:
            self._mark_failed()
            raise

    def executemany(self, sql, *args, **kwargs):
        try:
            return _CURSOR_EXECUTEMANY(self, sql, *args, **kwargs)
        except sqlite3.Error:
            self._mark_failed()
            raise

    def fetchone(self):
        try:
            return _CURSOR_FETCHONE(self)
        except sqlite3.Error:
            self._mark_failed()
            raise

    def fetchmany(self, *args, **kwargs):
        try:
            return _CURSOR_FETCHMANY(self, *args, **kwargs)
        except sqlite3.Error:
            self._mark_failed()
            raise

    def fetchall(self):
        try:
            return _CURSOR_FETCHALL(self)
        except sqlite3.Error:
            self._mark_failed()
            raise

    def __next__(self):
        try:
            return _CURSOR_NEXT(self)
        except sqlite3.Error:
            self._mark_failed()
            raise


#: A cursor factory that is not a `_QueryCursor` -> its composition over
#: `_QueryCursor` (the factory's overrides first, the tracking beneath).
_COMPOSED_CURSORS: "dict[type, type]" = {}


def _query_cursor_class(factory) -> "type | None":
    """The cursor class `_QueryConnection.cursor` creates for ``factory``;
    None for a factory that is not a cursor class (it is used as given)."""
    if factory is None or factory is sqlite3.Cursor:
        return _QueryCursor
    if not (isinstance(factory, type) and issubclass(factory, sqlite3.Cursor)):
        return None
    if issubclass(factory, _QueryCursor):
        return factory
    composed = _COMPOSED_CURSORS.get(factory)
    if composed is None:
        composed = type(f"_Query{factory.__name__}", (factory, _QueryCursor),
                        {})
        _COMPOSED_CURSORS[factory] = composed
    return composed


class _QueryConnection(sqlite3.Connection):
    """Every connection a query session creates (plan D2).

    The Task C recorder checks ``isinstance(conn, _QueryConnection)``; the
    ``session_tag`` names the session in latch records.

    #1216 §5.6: the connection knows its current read unit
    (``_unit_state``). Its cursors are `_QueryCursor`s recorded in that
    unit, so every unit exit closes them and a statement that raised marks
    the unit failed. A call that changes the connection itself during the
    unit's body (a function, aggregate, window function or collation
    registration, an authorizer, a progress handler, extension loading, a
    limit or a configuration flag) taints the unit, so its connection is
    never kept for another unit."""

    session_tag: str = ""
    #: The session's transaction is its read snapshot (5.13 step 5): the
    #: connection is ``mode=ro`` under a permanent authorizer, so it can never
    #: hold a write. A kernel that refuses a foreign transaction (it cannot
    #: tell a read snapshot from a write) may borrow this one, and must leave
    #: its end to the session.
    query_session_snapshot: bool = True
    _unit_state: "_AuthorizerState | None" = None

    def _refuse_if_maintenance(self, sql) -> None:
        head = str(sql).lstrip().upper()
        for keyword in _REFUSED_LEADING_KEYWORDS:
            if head.startswith(keyword):
                _cctally_core.record_authorizer_denial(self.session_tag,
                                                       keyword)
                raise sqlite3.DatabaseError(
                    f"not authorized: {keyword} in a query session")

    def cursor(self, factory=None):
        cls = _query_cursor_class(factory)
        if cls is None:
            # #1216 review finding 5: a factory that is not a cursor class
            # makes a cursor this unit cannot track (a statement error it
            # raises never marks the unit failed), so its connection is
            # never kept for another unit.
            self._taint_unit()
        cur = super().cursor(cls if cls is not None else factory)
        unit = self._unit_state
        if unit is not None:
            if isinstance(cur, _QueryCursor):
                cur._unit = unit
            unit.cursors.add(cur)
        return cur

    # `sqlite3.Connection.execute` creates its cursor in C, past a Python
    # `cursor` override (review N3): the shortcuts run on `self.cursor()`,
    # through `_QueryCursor`'s own method, so a composed cursor factory's
    # recorder sees a shortcut's statement once, from the connection's side
    # (review R1).
    def execute(self, sql, *args, **kwargs):
        self._refuse_if_maintenance(sql)
        return _QueryCursor.execute(self.cursor(), sql, *args, **kwargs)

    def executemany(self, sql, *args, **kwargs):
        self._refuse_if_maintenance(sql)
        return _QueryCursor.executemany(self.cursor(), sql, *args, **kwargs)

    def _taint_unit(self) -> None:
        unit = self._unit_state
        if unit is not None and unit.body:
            unit.tainted = True

    def create_function(self, *args, **kwargs):
        self._taint_unit()
        return super().create_function(*args, **kwargs)

    def create_aggregate(self, *args, **kwargs):
        self._taint_unit()
        return super().create_aggregate(*args, **kwargs)

    def create_window_function(self, *args, **kwargs):
        self._taint_unit()
        return super().create_window_function(*args, **kwargs)

    def create_collation(self, *args, **kwargs):
        self._taint_unit()
        return super().create_collation(*args, **kwargs)

    def set_authorizer(self, *args, **kwargs):
        self._taint_unit()
        return super().set_authorizer(*args, **kwargs)

    def set_progress_handler(self, *args, **kwargs):
        self._taint_unit()
        return super().set_progress_handler(*args, **kwargs)

    def enable_load_extension(self, *args, **kwargs):
        self._taint_unit()
        return super().enable_load_extension(*args, **kwargs)

    def load_extension(self, *args, **kwargs):
        self._taint_unit()
        return super().load_extension(*args, **kwargs)

    def setlimit(self, *args, **kwargs):
        self._taint_unit()
        return super().setlimit(*args, **kwargs)

    def setconfig(self, *args, **kwargs):
        self._taint_unit()
        return super().setconfig(*args, **kwargs)

    def executescript(self, sql_script):
        # `executescript` COMMITs first, which would end the session's one
        # snapshot transaction (spec 5.13 step 8).
        _cctally_core.record_authorizer_denial(self.session_tag,
                                               "executescript")
        raise sqlite3.DatabaseError(
            "not authorized: executescript in a query session")


# ── identity (spec 5.13) ─────────────────────────────────────────────────

#: The fields compared per store. A field a store does not carry (stats has
#: no incarnation) is not compared; a compared field that is None makes two
#: identities unequal, so a missing leg disables reuse instead of matching.
_COMPARED_FIELDS = {
    "stats": ("file", "user_version", "protocol", "content_revision"),
    "cache": ("file", "user_version", "incarnation", "migration_state"),
    **dict.fromkeys(_TRANSCRIPT_STORES,
                    ("file", "user_version", "incarnation")),
}


@dataclasses.dataclass(frozen=True)
class StoreIdentity:
    file: "tuple[int, int] | None"
    user_version: "int | None"
    incarnation: "str | None"
    protocol: "str | None"
    content_revision: "tuple[str, str] | None"
    migration_state: "str | None"
    store: str = "unknown"

    def matches(self, other: "StoreIdentity") -> bool:
        if not isinstance(other, StoreIdentity) or self.store != other.store:
            return False
        fields = _COMPARED_FIELDS.get(self.store, ())
        if not fields:
            return False
        for name in fields:
            a, b = getattr(self, name), getattr(other, name)
            if a is None or b is None or a != b:
                return False
        return True


@dataclasses.dataclass(frozen=True, eq=False)
class SessionIdentity:
    """role -> StoreIdentity. Equal only when every role matches and no
    compared field is None (spec 5.13 "Missing state")."""

    stores: Mapping[str, StoreIdentity]

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SessionIdentity):
            return NotImplemented
        if set(self.stores) != set(other.stores) or not self.stores:
            return False
        return all(self.stores[r].matches(other.stores[r])
                   for r in self.stores)

    def __hash__(self) -> int:
        return hash(tuple(sorted(self.stores)))


# ── store descriptions ───────────────────────────────────────────────────


def _store_db_path(store: str) -> pathlib.Path:
    """The store's file. Which index serves can change with the maintenance
    lock free, so a caller that opens the file asks once, under its hold."""
    if store in _TRANSCRIPT_STORES:
        return _transcript_place(store)[0]
    return pathlib.Path({
        "stats": _cctally_core.DB_PATH,
        "cache": _cctally_core.CACHE_DB_PATH,
    }[store])


def _transcript_place(store: str):
    """``(path, IndexRef or None)`` of a transcript store, or its refusal."""
    if store == "transcripts-kept":
        import _lib_transcript_kept
        return _lib_transcript_kept.kept_path(), None
    import _lib_transcript_store as transcripts
    try:
        ref = transcripts.serving_index(store.removeprefix("transcripts-"))
    except transcripts.TranscriptStoreState as exc:
        raise _transcript_refusal(store, exc) from exc
    if ref is None:
        raise _unavailable(store, "absent", f"there is no {store} index yet")
    return ref.path, ref


def _transcript_refusal(store: str, exc):
    """The refusal for a `TranscriptStoreState`."""
    return _unavailable(store, {"absent": "absent", "busy": "busy"}.get(
        exc.state, "unavailable"), exc.detail)


def _store_lock_path(store: str) -> pathlib.Path:
    if store in _TRANSCRIPT_STORES:
        return pathlib.Path(_cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH)
    return pathlib.Path({
        "stats": _cctally_core.STATS_LOCK_MAINTENANCE_PATH,
        "cache": _cctally_core.CACHE_LOCK_MAINTENANCE_PATH,
    }[store])


#: The stores a session can narrow to one account.
_ACCOUNT_SCOPED = ("transcripts-claude", "transcripts-codex")


def _db():
    return importlib.import_module("_cctally_db")


def _store_mod():
    return importlib.import_module("_cctally_store")


def _cache_mod():
    return importlib.import_module("_cctally_cache")


def _unavailable(store: str, reason: str, message: str = "", *,
                 family: "str | None" = None, sqlite_text: bool = False):
    """The typed refusal for `store`. A conversations session (``family``)
    raises through the `ConversationReaderUnavailable` family so its existing
    handlers see it, with ``store="cache"`` for an attached-cache state.

    The message is the internal detail. It is marked ``query_refusal`` so a
    human-readable surface renders it through
    `_cctally_core.store_refusal_text` (Q-W1); ``sqlite_text`` marks a
    message that is SQLite's own text, which keeps rendering as is."""
    text = message or f"{store}.db is not readable ({reason})"
    if (family or store) in _TRANSCRIPT_STORES:
        cache = _cache_mod()
        cls = {
            "maintenance": cache.MaintenanceInProgress,
            "schema_behind": cache.SchemaBehind,
            "schema_ahead": cache.SchemaAhead,
        }.get(reason, cache.ConversationReaderUnavailable)
        exc = cls(text, store=store, reason=reason)
    else:
        exc = _cctally_core.StoreUnavailable(text, store=store, reason=reason)
    exc.query_refusal = True
    exc.sqlite_text = sqlite_text
    return exc


def _private_data_dir_ok() -> bool:
    """The 5.4 prerequisite: a reader-created 0644 sidecar is acceptable only
    inside a data directory an owner established as private: 0700 and
    user-owned, or, where the filesystem did not take the mode, matching the
    owner's access record (AD20, `_cctally_core.data_dir_access_ok`)."""
    return _cctally_core.data_dir_access_ok()


# ── admission (spec 5.3) ─────────────────────────────────────────────────


class _Admission:
    """One store's shared maintenance hold on an ``O_RDONLY`` descriptor."""

    def __init__(self, store: str, fd: int):
        self.store = store
        self.fd = fd

    def release(self) -> None:
        if self.fd is None:
            return
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.fd = None


def _admit(store: str, policy: str) -> _Admission:
    """Take `store`'s maintenance lock SHARED, non-blocking, within the
    running admission's effective deadline (5.3, AD29: the read unit's
    remaining admission budget or a tighter caller deadline, fixed at the
    admission's entry). Its time is debited once, by the enclosing
    `admission_scope`, never here. Never creates the lock file."""
    lock_path = _store_lock_path(store)
    try:
        fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        raise _unavailable(store, "absent",
                           f"{store}.db maintenance lock is absent")
    except OSError as exc:
        raise _unavailable(store, "unavailable",
                           f"{store}.db maintenance lock unreadable ({exc})")
    try:
        regular = stat.S_ISREG(os.fstat(fd).st_mode)
    except OSError:
        regular = False
    if not regular:
        # No owner can take a lock that is not a regular file (they open it
        # for append), so a shared hold on it excludes nothing.
        os.close(fd)
        raise _unavailable(store, "unavailable",
                           f"{store}.db maintenance lock is not a regular file")
    started = time.monotonic()
    attempts = 0
    admitted = False
    contended = False
    try:
        while True:
            attempts += 1
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                admitted = True
                return _Admission(store, fd)
            except BlockingIOError:
                # Contention: retried within the deadline, as
                # `admission_flock` retries it.
                contended = True
            except InterruptedError:
                # A signal: retried the same way, but it proves no holder.
                pass
            except OSError as exc:
                # Any other OS error on the lock (EIO, ENOLCK, ...) is no
                # contention: the typed refusal, so every surface renders
                # the existing sentence (Q-W1) instead of a raw OSError.
                raise _unavailable(
                    store, "unavailable",
                    f"{store}.db maintenance lock could not be acquired "
                    f"({exc})") from exc
            remaining = _cctally_core.remaining_deadline()
            if policy == "interactive" and attempts >= _INTERACTIVE_ATTEMPTS:
                break
            if remaining is None or remaining <= 0:
                break
            time.sleep(min(_POLL_S, remaining))
        refusal = _unavailable(store, "maintenance",
                               f"{store}.db maintenance is in progress")
        if store == "stats" and contended:
            # #1053 §6.1: at least one attempt met a holder, so the lock is
            # the evidence Doctor reports; a signal-only expiry names none.
            refusal.maintenance_source = "lock"
            refusal.maintenance_identity = None
        raise refusal
    finally:
        if not admitted:
            try:
                os.close(fd)
            except OSError:
                pass
        if policy == "diagnostic":
            allowance = _cctally_core._STATS_DIAGNOSTIC_WAIT_ALLOWANCE.get()
            if allowance is not None:
                allowance.remaining_s = max(
                    0.0, allowance.remaining_s - (time.monotonic() - started))


# ── stats header (5.6, R10) ──────────────────────────────────────────────

_HEADER_CACHE: "dict[tuple, str | None]" = {}
#: AD30 (revision 29): the cached verdicts this process probed itself, by
#: stat identity, so a one-shot diagnosis worker returns them with its
#: result and its parent adds them to its own cache. A verdict seeded from a
#: handoff is never listed here. Bounded and cleared with the cache.
_HEADER_PROBED: "dict[tuple, str]" = {}
_HEADER_CACHE_LOCK = threading.Lock()
_HEADER_CACHE_MAX = 64
_HEADER_PROBE_TIMEOUT_S = 2.0
_USR_BIN_HEAD = "/usr/bin/head"


def _header_probe_script(length: int) -> str:
    """The interpreter fallback's program (AD19), reading exactly LENGTH
    bytes (#1100: 20 for the WAL-header check, 64 for the user-version
    fallback)."""
    return ("import sys;sys.stdout.buffer.write("
            f"open(sys.argv[1],'rb').read({int(length)}))")


#: The interpreter fallback's 20-byte program (AD19).
_HEADER_PROBE_SCRIPT = _header_probe_script(20)
#: The probe's program choice, decided once per process (AD19): True for
#: /usr/bin/head, False for the interpreter fallback, None until decided.
_HEAD_ARGV0: "bool | None" = None


def _usr_bin_head_usable() -> bool:
    """Whether /usr/bin/head is an executable regular file (AD19)."""
    try:
        st = os.stat(_USR_BIN_HEAD)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and os.access(_USR_BIN_HEAD, os.X_OK)


def _header_probe_argv(path, length: int = 20) -> "list[str]":
    """Exactly one of the two AD19 argv shapes, reading LENGTH bytes; PATH is
    never consulted."""
    global _HEAD_ARGV0
    if _HEAD_ARGV0 is None:
        _HEAD_ARGV0 = bool(_usr_bin_head_usable())
    if _HEAD_ARGV0:
        return [_USR_BIN_HEAD, "-c", str(int(length)), str(path)]
    return [sys.executable, "-I", "-S", "-B", "-c",
            _header_probe_script(length), str(path)]


#: AD19 (spec revision 13): the cleanup reserve inside the probe's deadline.
_HEADER_PROBE_CLEANUP_RESERVE_S = 0.05

#: AD19 (revision 14): admission overruns recorded for the session being
#: built. A list while `_session` or the metadata reader admits, else None;
#: copied onto the session (or the refusal) as ``admission_overruns``.
_ADMISSION_OVERRUNS: "contextvars.ContextVar[list | None]" = (
    contextvars.ContextVar("cctally_admission_overruns", default=None))
#: #862 §1 F2.3 (FIX12): a held snapshot's pin clock while its session is
#: built: ``[clock, pinned_at]``, ``pinned_at`` set from ``clock()`` just
#: before the session's first read after ``BEGIN`` (the read that pins the
#: WAL snapshot), else None.
_PIN_STAMP: "contextvars.ContextVar[list | None]" = (
    contextvars.ContextVar("cctally_pin_stamp", default=None))


def _record_admission_overrun(what: str, seconds: float) -> None:
    """Record that `what` held the shared admission `seconds` past its
    deadline. The header probe bounds the waits it requests, each computed
    from its one deadline, but not process creation, a timed wait's wake-up
    or a killed child's exit, which a loaded machine can push past that
    deadline; so any probe exit past it is recorded here, once (AD19 as
    amended by #1130)."""
    sink = _ADMISSION_OVERRUNS.get()
    if sink is not None:
        sink.append((what, seconds))


def _header_probe_deadline() -> float:
    """One absolute deadline for the whole probe (AD19, revision 13):
    ``min(now + 2.0 s, the running admission's effective deadline)`` (5.3,
    AD29), computed before launch and carried through launch, communication
    and cleanup. The admission's deadline is taken as the absolute value
    itself, never rebuilt as ``now`` plus a remainder read later: that
    charged any pause between the two clock reads twice (#1111)."""
    deadline = time.monotonic() + _HEADER_PROBE_TIMEOUT_S
    admission = _cctally_core.admission_deadline()
    if admission is not None:
        deadline = min(deadline, admission)
    return deadline


def _reap_header_probe(proc, deadline: float) -> None:
    """Kill `proc` and wait for it within the actual remaining deadline, never
    a fresh allowance. The probe never returns with a live child (AD19,
    revision 14): a child that survives SIGKILL past the deadline is waited
    for until it exits, still under the caller's shared admission. The wait
    it requests is bounded; the killed child's exit and the wait's wake-up
    are not, so this may return past the deadline. It records nothing: the
    caller's exit accounting records any late exit once (#1130)."""
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        proc.wait()
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass


def _run_header_probe(path, length: int = 20) -> "bytes | None":
    """The first LENGTH header bytes from the AD19 child, or None (fail
    closed).

    The probe bounds what it requests: the communication allowance and the
    post-kill wait are both computed from its one deadline. It does not
    bound process creation, a timed wait's wake-up or a killed child's
    exit, which a loaded machine can push past that deadline. So after the
    refusal check every exit (a value, None, a spawn error or a raised
    exception) reads the clock once, after every wait and the stdout close,
    and records an exit past the deadline as an admission overrun, once
    (AD19 as amended by #1130). A refusal spawns nothing and records
    nothing."""
    deadline = _header_probe_deadline()
    reserve = _HEADER_PROBE_CLEANUP_RESERVE_S
    if deadline - time.monotonic() < reserve:
        return None                 # refuse without spawning
    try:
        # The 20-byte call keeps its one-argument shape (#1100): only the
        # user-version fallback passes a length.
        argv = (_header_probe_argv(path) if length == 20
                else _header_probe_argv(path, length))
        try:
            proc = subprocess.Popen(
                argv, shell=False, env={},
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, close_fds=True)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        try:
            # Recomputed after launch, so process creation is charged.
            out, _err = proc.communicate(
                timeout=max(0.0, deadline - reserve - time.monotonic()))
        except subprocess.TimeoutExpired:
            _reap_header_probe(proc, deadline)
            return None
        except BaseException:
            _reap_header_probe(proc, deadline)
            raise
        if proc.returncode != 0:
            return None
        return out or b""
    finally:
        # The exit read: the call's last, after every wait and the close.
        ended = time.monotonic()
        if ended > deadline:
            _record_admission_overrun("stats_header_probe",
                                      ended - deadline)


#: The verdicts `_stats_header_kind` caches (None is never cached).
_HEADER_VERDICTS = frozenset({"wal", "rollback", "invalid"})


def _header_stat_key(st) -> tuple:
    """The stat identity the AD19 cache is keyed on."""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def header_verdict_handoff(paths) -> "tuple[tuple[tuple, str], ...]":
    """This process's cached AD19 verdicts for PATHS, for a one-shot worker
    to seed its own cache from (AD30): one ``(stat identity, verdict)``
    entry per path whose CURRENT stat identity has a cached verdict. It
    never probes, so a path without a verdict is simply absent."""
    entries = []
    for raw in paths:
        try:
            st = os.stat(raw)
        except OSError:
            continue
        key = _header_stat_key(st)
        with _HEADER_CACHE_LOCK:
            verdict = _HEADER_CACHE.get(key)
        if verdict in _HEADER_VERDICTS:
            entries.append((key, verdict))
    return tuple(entries)


def probed_header_verdicts() -> "tuple[tuple[tuple, str], ...]":
    """The ``(stat identity, verdict)`` entries this process learned (AD30):
    the ones it probed itself (revision 29) and, revision 31 (R30-3), the
    ones it adopted from a worker or forked provider it started, each under
    its original key. A one-shot worker returns them with its result so its
    parent adopts them (`seed_header_verdicts`), and a verdict crosses any
    number of hops: a later request then reuses a probe any earlier
    descendant paid for. Never an entry a parent handed this process."""
    with _HEADER_CACHE_LOCK:
        return tuple(_HEADER_PROBED.items())


def seed_header_verdicts(entries, *, learned: bool = False) -> None:
    """Seed this process's AD19 cache from a parent's handoff, before its
    first read, or adopt the verdicts a descendant returned (AD30; LEARNED,
    revision 31: they are then also this process's to return). Each entry
    stays keyed by the stat identity it was probed for, so a store whose
    identity moved since misses and re-probes exactly as an empty cache
    would, and a verdict never serves another identity. A malformed entry
    is ignored."""
    for entry in entries or ():
        try:
            key, verdict = entry
        except (TypeError, ValueError):
            continue
        if (verdict not in _HEADER_VERDICTS or not isinstance(key, tuple)
                or len(key) != 5
                or not all(type(part) is int for part in key)):
            continue
        with _HEADER_CACHE_LOCK:
            if len(_HEADER_CACHE) >= _HEADER_CACHE_MAX:
                _HEADER_CACHE.clear()
            _HEADER_CACHE[key] = verdict
            if learned:
                if len(_HEADER_PROBED) >= _HEADER_CACHE_MAX:
                    _HEADER_PROBED.clear()
                _HEADER_PROBED[key] = verdict


def _classify_header_bytes(out: bytes) -> str:
    """The verdict for at least the first 20 header bytes of a non-empty
    file: ``"wal"``, ``"rollback"`` or ``"invalid"`` (not an SQLite
    header). The one classification both `_stats_header_kind` modes use."""
    if len(out) < 20 or out[:16] != b"SQLite format 3\x00":
        return "invalid"
    return "wal" if (out[18] == 2 or out[19] == 2) else "rollback"


def _header_verdict(st, out: bytes) -> "str | None":
    """The verdict for the probe output OUT of a file whose pre-probe stat
    is ST, or None for a short read (fail closed)."""
    if not st.st_size:
        return "rollback"
    if len(out) < min(20, st.st_size):
        return None                 # short read: fail closed
    return _classify_header_bytes(out)


def _remember_header_verdict(key: tuple, result: str) -> None:
    with _HEADER_CACHE_LOCK:
        if len(_HEADER_CACHE) >= _HEADER_CACHE_MAX:
            _HEADER_CACHE.clear()
        if len(_HEADER_PROBED) >= _HEADER_CACHE_MAX:
            _HEADER_PROBED.clear()
        _HEADER_CACHE[key] = result
        _HEADER_PROBED[key] = result


def _stats_header_kind(path: pathlib.Path, *,
                       fresh: bool = False) -> "str | None":
    """Whether stats.db's main header declares WAL, read WITHOUT a descriptor
    in this process (spec 5.6, AD19).

    Closing any descriptor on a file releases every POSIX lock this process
    holds on it, which would drop another connection's SQLite lock; and no
    SQLite open mode reports the header's version bytes without materializing
    sidecars (``immutable=1`` reports ``delete``; ``nolock=1`` closes its
    descriptor immediately). So a short read-only child (``/usr/bin/head``,
    or the interpreter fallback when that is not an executable regular file)
    reads the 20 header bytes with no shell, an empty environment, DEVNULL
    stdin/stderr and ``close_fds``, under one absolute deadline (see
    `_run_header_probe`); the result is cached per (dev, ino, size,
    mtime_ns, ctime_ns). Returns ``"wal"``, ``"rollback"`` (an empty file
    included), ``"invalid"`` (not an SQLite header) or None when it cannot be
    read (a spawn error, a timeout, a non-zero exit or short output: fail
    closed as ``unavailable``).

    FRESH (#1100, the maintenance callers' legacy-WAL check) skips the cache
    lookup, because a same-size change within timestamp granularity can keep
    a stat key and a stale verdict would weaken that detection. It stats the
    path again after the child and returns None, caching and recording
    nothing, when the identity moved: that capture certifies nothing. A
    verdict it does accept is cached as an ordinary probe's."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = _header_stat_key(st)
    if not fresh:
        with _HEADER_CACHE_LOCK:
            if key in _HEADER_CACHE:
                return _HEADER_CACHE[key]
    out = _run_header_probe(path)
    if out is None:
        return None
    if fresh:
        try:
            after = os.stat(path)
        except OSError:
            return None
        if _header_stat_key(after) != key:
            return None             # the capture straddled a change
    result = _header_verdict(st, out)
    if result is None:
        return None
    _remember_header_verdict(key, result)
    return result


# ── stats.db beside a live writer (#1199) ────────────────────────────────

#: How long one snapshot build may wait, in all, for ordinary stats.db
#: writers. A build reads stats.db many times, so beside a writer that keeps
#: taking its exclusive lock the short waits add up: up to 3.1 s was measured
#: beside one that held it 0.3 s of every 0.5 s.
STATS_BUILD_ALLOWANCE_S = 5.0


class _BesideWriter:
    """One `stats_beside_writer` scope. ``allowance_s`` is None for a
    dashboard request, else what a build may still wait: only contended
    attempts, their retry sleeps and slow admissions are charged to it, and
    nothing replenishes it. It belongs to the thread and process that opened
    it, like `AdmissionBudget`."""

    __slots__ = ("allowance_s", "_attempt_started", "_owner", "_pid")

    def __init__(self, allowance_s: "float | None"):
        self.allowance_s = allowance_s
        self._attempt_started: "float | None" = None
        self._owner = threading.current_thread()
        self._pid = os.getpid()

    def owned(self) -> bool:
        return (self._pid == os.getpid()
                and self._owner is threading.current_thread())

    @property
    def attempting(self) -> bool:
        return self._attempt_started is not None

    def wait_left_s(self) -> float:
        """What the build may still wait for a writer: the rest of its
        allowance, the running attempt included, and never past a tighter
        limit of its caller or of the cut it holds."""
        left = self.allowance_s
        if self._attempt_started is not None:
            left -= time.monotonic() - self._attempt_started
        return max(0.0, min(left, _tighter_limit_s()))

    @contextlib.contextmanager
    def attempt(self, policy: str):
        """One admission of a build, on its own budget and outside any
        enclosing read unit's (a stats read inside the held cache cut would
        otherwise draw on what the cut's admission left); a caller deadline
        still clips it. Its time is charged when it ended in contention or
        was slow."""
        active = _cctally_core._ADMISSION_ACTIVE.set(None)
        budget = _cctally_core._ADMISSION_BUDGET.set(None)
        self._attempt_started = started = time.monotonic()
        contended = False
        try:
            with _cctally_core.operation_budget(policy):
                yield
        except _cctally_core.StoreUnavailable as exc:
            contended = _writer_contention(exc)
            raise
        finally:
            self._attempt_started = None
            elapsed = time.monotonic() - started
            if contended or elapsed > _POLL_S:
                self.allowance_s -= elapsed
            _cctally_core._reset_scope_var(_cctally_core._ADMISSION_BUDGET,
                                           budget)
            _cctally_core._reset_scope_var(_cctally_core._ADMISSION_ACTIVE,
                                           active)

    def pause(self, seconds: float) -> None:
        """A retry sleep, charged. No stats.db lock is held here."""
        started = time.monotonic()
        time.sleep(seconds)
        self.allowance_s -= time.monotonic() - started


_BESIDE_WRITER: "contextvars.ContextVar[_BesideWriter | None]" = (
    contextvars.ContextVar("cctally_stats_beside_writer", default=None))


def _beside_writer() -> "_BesideWriter | None":
    """This thread's open scope; one a copied context carried from another
    thread, or a fork from its parent, counts as none."""
    scope = _BESIDE_WRITER.get()
    return scope if scope is not None and scope.owned() else None


def _tighter_limit_s() -> float:
    """Seconds to the earlier of the caller's absolute deadline and the pin
    ceiling of the cut handle the current build holds; ``inf`` without
    either."""
    limits = [_cctally_core._STORE_DEADLINE.get()]
    query = sys.modules.get("_cctally_read_model_query")
    handle = query.build_handle() if query is not None else None
    if handle is not None:
        limits.append(handle.deadline)
    limits = [limit for limit in limits if limit is not None]
    return min(limits) - time.monotonic() if limits else math.inf


def _writer_contention(exc: "_cctally_core.StoreUnavailable") -> bool:
    """Whether a stats.db refusal is another connection's lock: SQLite's own
    busy, or a hot journal, which a committing writer can show for an
    instant. A file replaced during the open is `busy` too, but no writer
    to wait for."""
    return exc.rollback_required or (
        exc.reason == "busy" and getattr(exc, "sqlite_text", False))


def _ends_the_build(exc: "_cctally_core.StoreUnavailable") -> bool:
    """Whether a refusal raises `StatsReadInterrupted` in a build. The
    reasons an owner resolves (5.11) and corruption keep their typed
    refusal, as does an attached cache.db's."""
    return exc.store == "stats" and (
        exc.reason in ("busy", "maintenance") or exc.rollback_required
        or getattr(exc, "header_unread", False))


@contextlib.contextmanager
def stats_beside_writer(allowance_s: "float | None" = None):
    """Let SQLite's own locks decide whether an ``interactive`` stats.db read
    may proceed beside a writer's `-journal` (#1199).

    stats.db is `journal_mode=DELETE`, so a journal exists for a writer's
    whole transaction although a reader is excluded only while it commits.
    Outside a scope, and for the other policies, a journal that outlives
    `_stats_journal_cleared` still refuses the read.

    With ``allowance_s`` (a snapshot build) a contended read is retried until
    that many seconds of waiting are spent over the whole scope, and one
    still refused then raises `_cctally_core.StatsReadInterrupted`. Without
    (a dashboard request) it is retried once inside the read unit's own
    budget and keeps its typed refusal. A scope opened inside another of the
    same thread is that one, so an allowance is opened once."""
    outer = _beside_writer()
    if outer is not None:
        yield outer
        return
    scope = _BesideWriter(None if allowance_s is None else float(allowance_s))
    token = _BESIDE_WRITER.set(scope)
    try:
        yield scope
    finally:
        _cctally_core._reset_scope_var(_BESIDE_WRITER, token)


# ── pre-connect checks per store ─────────────────────────────────────────


def _file_identity(path) -> "tuple[int, int] | None":
    import _lib_snapshot_cache
    return _lib_snapshot_cache.codex_cache_file_identity(path)


#: The stats `-journal` refusal: the precheck's, and AD23's for a journal
#: that turned hot after it (the same reason and message).
_STATS_JOURNAL_REFUSAL = "stats.db has a -journal side file"
#: SQLite's extended code for a read-only handle that found a hot journal it
#: may not roll back (Python 3.11+ exposes it; the value is SQLite's).
_SQLITE_READONLY_ROLLBACK = getattr(sqlite3, "SQLITE_READONLY_ROLLBACK", 776)


def _hot_journal_refusal(primary: str, exc: sqlite3.DatabaseError) -> bool:
    """AD23: whether `exc` is the ``mode=ro`` stats connection meeting a
    `-journal` that turned hot after the precheck. A read-only handle never
    rolls it back; SQLite reports it as a read-only rollback error."""
    if primary != "stats":
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code == _SQLITE_READONLY_ROLLBACK
    return ("readonly database" in str(exc).lower()
            and pathlib.Path(f"{_store_db_path('stats')}-journal").exists())


def _stats_journal_cleared(path: pathlib.Path, policy: str) -> bool:
    """Whether stats.db has no `-journal`, waiting within the operation
    deadline (bounded like the admission wait) for one to clear.

    stats.db is `journal_mode=DELETE`, so every writer transaction holds a
    `-journal` until it commits: a journal seen here is usually a live
    writer's, gone within milliseconds. Only one that outlives the wait is
    refused (5.4). A journal that appears after this check is the writer's
    concern and SQLite's: the `mode=ro` connection waits on its lock, and
    a hot one left by a crash is never rolled back by a read-only handle.
    Inside `stats_beside_writer` an ``interactive`` read leaves all of it to
    SQLite and does not wait here (#1199)."""
    if policy == "interactive" and _beside_writer() is not None:
        return True
    journal = pathlib.Path(f"{path}-journal")
    started = time.monotonic()
    attempts = 0
    try:
        while True:
            attempts += 1
            if not journal.exists():
                return True
            remaining = _cctally_core.remaining_deadline()
            if policy == "interactive" and attempts >= _INTERACTIVE_ATTEMPTS:
                return False
            if remaining is None or remaining <= 0:
                return False
            time.sleep(min(_POLL_S, remaining))
    finally:
        if policy == "diagnostic":
            allowance = _cctally_core._STATS_DIAGNOSTIC_WAIT_ALLOWANCE.get()
            if allowance is not None:
                allowance.remaining_s = max(
                    0.0, allowance.remaining_s - (time.monotonic() - started))


def _cache_repair_owner_alive(db, marker: pathlib.Path) -> bool:
    """R32-1: whether ``marker``'s owner record decodes and names a running
    PID (``os.kill(pid, 0)``). It never reads the owner's process-start
    identity: on macOS that read spawns ``ps``, and a query scope creates no
    process (5.12). A reused PID therefore reads as live here; only the
    owner open, with the full identity and lease check, recovers a marker."""
    owner, _record = db._read_repair_owner_record(marker)
    if owner is None:
        return False
    return db._pid_is_alive(int(owner["pid"]))


def _evidence_identity(path: pathlib.Path) -> "tuple[int, int, int] | None":
    """``(st_dev, st_ino, st_mtime_ns)`` of ``path`` by ``lstat``, or None
    when it cannot be read (#1053 §6.1). No process is spawned."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns)


def _precheck(store: str, policy: str,
              path: "pathlib.Path | None" = None) -> "str | None":
    """Facts checked under the shared hold BEFORE any connection exists.

    Raises the refusal; returns a readiness reason a diagnostic session admits
    (``recovery_pending`` for stats rebuild artifacts), else None."""
    path = path or _store_db_path(store)
    if store in _TRANSCRIPT_STORES:
        if not path.is_file():
            raise _unavailable(store, "absent", f"{path.name} is missing")
        return None
    db = _db()
    marker = (_store_mod()._stats_repair_marker(path) if store == "stats"
              else db._repair_marker_path(path))
    pending = db._quarantine_pending_path(path)
    marker_present = marker.exists()
    if marker_present or pending.exists():
        # A destructive recovery that claimed its marker must see no new
        # connection, read-only or not (spec 5.12, N2). A query reports the
        # cache's pending recovery as recovery_pending (5.5) and every
        # diagnostic session as maintenance.
        if store == "cache" and policy != "diagnostic":
            if marker.exists() and _cache_repair_owner_alive(db, marker):
                # R32-1: a live owner's repair is maintenance, as today's
                # owner open reported it, so the facades keep their
                # direct-JSONL fallback.
                raise _unavailable(store, "maintenance",
                                   "cache.db maintenance is in progress")
            raise _unavailable(store, "recovery_pending",
                               "cache.db recovery is pending")
        refusal = _unavailable(store, "maintenance",
                               f"{store}.db maintenance is in progress")
        if store == "stats":
            # #1053 §6.1: which artifact refused, and its identity at this
            # moment, so Doctor can tell a running repair or a pending
            # recovery from stranded or replaced evidence. A marker
            # outranks a pending record; its identity is the owner-record
            # file's in either #1020 form, never a directory's own mtime.
            if marker_present:
                refusal.maintenance_source = "repair_marker"
                evidence = db._owner_record_file(marker)
            else:
                refusal.maintenance_source = "pending_quarantine"
                evidence = pending
            refusal.maintenance_identity = _evidence_identity(evidence)
        raise refusal
    if not path.is_file():
        raise _unavailable(store, "absent", f"{store}.db is not present")
    if store != "stats":
        return None
    for suffix in ("-wal", "-shm"):
        if pathlib.Path(f"{path}{suffix}").exists():
            raise _unavailable(store, "unavailable",
                               f"stats.db has a {suffix} side file")
    if not _stats_journal_cleared(path, policy):
        raise _unavailable(store, "unavailable", _STATS_JOURNAL_REFUSAL)
    st = _store_mod()
    artifacts = (st._stats_rebuild_artifact_bases(path)
                 or st._stats_publication_marker(path).exists())
    kind = _stats_header_kind(path)
    if kind == "invalid":
        # SQLite's own text: what today's open reported for this file, so
        # Doctor and `db status` print no new sentence (spec section 12).
        raise _unavailable(store, "corrupt", "file is not a database",
                           sqlite_text=True)
    if kind is None:
        # The probe could not read the header (a spawn error, a timeout
        # under load, a non-zero exit, short output): fail closed, without
        # claiming a header it never read (AD19).
        refusal = _unavailable(store, "unavailable",
                               "stats.db could not be read")
        refusal.header_unread = True
        raise refusal
    if kind != "rollback":
        raise _unavailable(store, "unavailable",
                           "stats.db header is not a rollback-journal index")
    if artifacts:
        if policy != "diagnostic":
            raise _unavailable(store, "recovery_pending",
                               "stats.db recovery is pending")
        return "recovery_pending"
    return None


# ── the composed query authorizer (spec 5.2) ─────────────────────────────


class _AuthorizerState:
    """One read unit of a query connection: its authorizer's state and, for
    a kept connection, what decides whether it may be kept (#1216 §5.6).

    ``body`` is set once the session's own setup (connect, readiness,
    ``BEGIN``) is done and cleared when the unit ends; only the body
    ``taint``s. ``failed`` is set by any statement of the unit that raised.
    ``cursors`` are the unit's cursors, closed at every exit."""

    def __init__(self, tag: str):
        self.tag = tag
        self.attach_allowed: "set[str]" = set()
        self.attaching = False
        self.teardown = False
        self.body = False
        self.tainted = False
        self.failed = False
        self.cursors: "weakref.WeakSet" = weakref.WeakSet()


def _close_unit_cursors(state: "_AuthorizerState | None") -> None:
    """Close every cursor ``state``'s unit created, before its rollback or
    close: a cursor a caller or a traceback still holds then keeps neither a
    read snapshot into the next unit nor the handle past ``close()``
    (``sqlite3_close_v2`` defers the release while a statement is live)."""
    if state is None:
        return
    for cur in list(state.cursors):
        try:
            cur.close()
        except (sqlite3.Error, ReferenceError):
            pass
    state.cursors.clear()


def _discard_unit(conn) -> None:
    """Mark ``conn``'s current read unit as never to be kept (a borrower that
    ends it without an outcome, `_DiagnosticStatsConnection.close`)."""
    unit = getattr(conn, "_unit_state", None)
    if unit is not None:
        unit.tainted = True


def _make_authorizer(state: _AuthorizerState) -> Callable[..., int]:
    deny = sqlite3.SQLITE_DENY
    ok = sqlite3.SQLITE_OK

    def _denied(what: str) -> int:
        _cctally_core.record_authorizer_denial(state.tag, what)
        return deny

    def authorizer(action, arg1, arg2, dbname, _source):
        if action in _WRITE_ACTIONS:
            if dbname in (None, "temp"):
                # #1216 §5.6: an allowed TEMP write in the unit's body
                # leaves an object the next unit must not see.
                if state.body:
                    state.tainted = True
                return ok
            return _denied(f"write {arg1} in {dbname}")
        if action == sqlite3.SQLITE_PRAGMA:
            name = str(arg1 or "").lower()
            if name in _DENIED_PRAGMA_ACTIONS:
                return _denied(f"PRAGMA {name}")
            if name in _DENIED_PRAGMA_SETTERS and arg2 is not None:
                return _denied(f"PRAGMA {name}={arg2}")
            # #1216 §5.6 (review N4, R5): a PRAGMA the shared read
            # classification does not admit may change the connection.
            if state.body and not pragma_reads_only(name, arg2):
                state.tainted = True
            return ok
        if action == sqlite3.SQLITE_ATTACH:
            if state.attaching and str(arg1) in state.attach_allowed:
                return ok
            return _denied(f"ATTACH {arg1}")
        if action == sqlite3.SQLITE_DETACH:
            if state.teardown:
                return ok
            return _denied(f"DETACH {arg1}")
        if action == sqlite3.SQLITE_ANALYZE:
            return _denied("ANALYZE")
        return ok

    return authorizer


# ── readiness reads (inside the snapshot) ────────────────────────────────


def _migration_state(conn, schema: str) -> "str | None":
    try:
        applied = sorted((str(n), str(t)) for n, t in conn.execute(
            f"SELECT name, applied_at_utc FROM {schema}.schema_migrations"))
        try:
            skipped = sorted(str(r[0]) for r in conn.execute(
                f"SELECT name FROM {schema}.schema_migrations_skipped"))
        except sqlite3.OperationalError:
            skipped = []
    except sqlite3.Error:
        return None
    payload = repr((applied, skipped)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _applied_names(conn, schema: str) -> "set[str] | None":
    try:
        return {str(r[0]) for r in conn.execute(
            f"SELECT name FROM {schema}.schema_migrations")}
    except sqlite3.Error:
        return None


def _migration_error_pending(conn, schema: str, registry, label: str) -> bool:
    """Read-only twin of `_reconcile_durable_applied_migration_errors`: a
    durable sentinel entry names a migration this store already applied."""
    log = pathlib.Path(_cctally_core.MIGRATION_ERROR_LOG_PATH)
    try:
        if not log.exists():
            return False
        content = log.read_text()
    except OSError:
        return False
    applied = _applied_names(conn, schema) or set()
    firsts = [b.splitlines()[0] for b in content.split("\n\n")
              if b.strip() and b.splitlines()]
    for migration in registry:
        if migration.name not in applied:
            continue
        tag = f" {label}:{migration.name}"
        if any(line.endswith(tag) for line in firsts):
            return True
    return False


def _cache_meta_value(conn, schema: str, key: str) -> "str | None":
    try:
        row = conn.execute(
            f"SELECT value FROM {schema}.cache_meta WHERE key=?", (key,)
        ).fetchone()
    except sqlite3.Error:
        return None
    return None if row is None or not row[0] else str(row[0])


def _codex_maintenance_debt(conn, schema: str) -> bool:
    cache = _cache_mod()
    for key in (cache.CODEX_FINALIZATION_DEBT_KEY,
                cache.CODEX_REPLAY_FROM_ZERO_KEY):
        try:
            if conn.execute(
                    f"SELECT 1 FROM {schema}.cache_meta WHERE key=?",
                    (key,)).fetchone():
                return True
        except sqlite3.Error:
            return False
    try:
        if conn.execute(
                f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' "
                "AND name='codex_prune_debt'").fetchone():
            return conn.execute(
                f"SELECT 1 FROM {schema}.codex_prune_debt LIMIT 1"
            ).fetchone() is not None
    except sqlite3.Error:
        return False
    return False


def _read_store(conn, store: str, schema: str, *, attached: "set[str]"):
    """(Readiness, StoreIdentity-without-file) for `store` at `schema`,
    read inside the session transaction. Effect-free."""
    db = _db()
    obligations: "set[str]" = set()
    reason: "str | None" = None
    version = int(conn.execute(f"PRAGMA {schema}.user_version").fetchone()[0])
    incarnation = protocol = content_revision = migration_state = None
    if store == "stats":
        epoch = int(_cctally_core.STATS_INDEX_EPOCH)
        legacy = int(_cctally_core.LEGACY_STATS_HEAD)
        if version <= legacy:
            obligations.add("legacy_migration_pending")
        elif version < epoch:
            reason = "schema_behind"
        elif version > epoch:
            reason = "schema_ahead"
        else:
            import _lib_account_protocol
            import _lib_stats_content_revision as rev
            try:
                _store_mod().validate_stats_identity(
                    conn, expected_epoch=epoch,
                    expected_protocol=_lib_account_protocol.PROTOCOL_GENERATION)
                protocol = _lib_account_protocol.PROTOCOL_GENERATION
            except _store_mod().StatsIndexNotCurrent:
                protocol = None
            try:
                current = rev.read_claude_content_revision(conn)
            except rev.StatsContentRevisionUnreadable:
                # Malformed keeps its existing semantics (5.5 "Readiness
                # inside the snapshot"): the owner opener reads such a store
                # and never repairs it, and each reader of the identity gets
                # the unreadable error and treats the revision as untrusted
                # (#1050). No reusable revision, and no obligation, since no
                # owner open drains it.
                current = None
            if current is None:
                pass
            elif current.state != rev.STATE_CURRENT or current.token is None:
                obligations.add("content_revision_missing")
            else:
                content_revision = (current.state, current.token)
            if quota_projection_incomplete(conn):
                obligations.add("quota_projection_incomplete")
            if _migration_error_pending(conn, schema, db._STATS_MIGRATIONS,
                                        "stats.db"):
                obligations.add("migration_error_sentinel")
    elif store == "cache":
        head = len(db._CACHE_MIGRATIONS)
        if version < head:
            reason = "schema_behind"
        elif version > head:
            reason = "schema_ahead"
        elif conn.execute(
                f"SELECT 1 FROM {schema}.sqlite_master "
                "WHERE name='conversation_messages'").fetchone() is None:
            reason = "schema_behind"
        elif db.migration_fence_present(conn, schema):
            reason = "recovery_pending"
        else:
            if _migration_error_pending(conn, schema, db._CACHE_MIGRATIONS,
                                        "cache.db"):
                obligations.add("migration_error_sentinel")
            if _codex_maintenance_debt(conn, schema):
                obligations.add("codex_maintenance_debt")
        incarnation = _cache_meta_value(conn, schema, "cache_incarnation_id")
        migration_state = _migration_state(conn, schema)
    elif store in _TRANSCRIPT_STORES:
        import _lib_transcript_store as transcripts
        head = (len(db._TRANSCRIPTS_KEPT_MIGRATIONS)
                if store == "transcripts-kept" else transcripts.INDEX_EPOCH)
        if version != head:
            reason = "schema_behind" if version < head else "schema_ahead"
        elif store != "transcripts-kept":
            incarnation = str(transcripts.get_meta(conn, "created_at_utc"))
    readiness = _cctally_core.Readiness(
        store=store, readable=reason is None, reason=reason,
        obligations=frozenset(obligations) if reason is None else frozenset())
    identity = StoreIdentity(
        file=None, user_version=version, incarnation=incarnation,
        protocol=protocol, content_revision=content_revision,
        migration_state=migration_state, store=store)
    return readiness, identity


def quota_projection_incomplete(conn) -> bool:
    import _cctally_journal
    return _cctally_journal.quota_projection_incomplete_flag(conn)


# ── the session ──────────────────────────────────────────────────────────


class QuerySession:
    """One snapshot over a primary store and its read-only attachments."""

    # Only held_dashboard_cache can admit a deferred 050 and certify its rows.
    cache_upgrade: tuple[int, int] | None = None

    def __init__(self, conn, identity, readiness, scope, roles):
        self.conn = conn
        self.identity = identity
        self.readiness = readiness
        self.scope = scope
        self._roles = roles
        #: AD19: ``(what, seconds)`` for each hold of the shared admission
        #: past its deadline while this session was admitted.
        self.admission_overruns: "tuple[tuple[str, float], ...]" = ()

    def capture(self, fn: "Callable[[sqlite3.Connection], Any]"):
        """Run ``fn(conn)`` inside the session transaction (spec 5.13)."""
        return fn(self.conn)


_SESSION_SEQ = [0]
_SESSION_SEQ_LOCK = threading.Lock()


def _next_tag(primary: str) -> str:
    with _SESSION_SEQ_LOCK:
        _SESSION_SEQ[0] += 1
        return f"query-session:{primary}:{_SESSION_SEQ[0]}"


def _ro_uri(path: pathlib.Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def _busy_timeout_seconds(policy: str) -> float:
    """5.3 / AD29 (R26-2): min(policy cap, max(0, effective admission
    deadline - now)), from the deadline the running admission fixed at its
    entry, never from the read unit's not-yet-debited budget."""
    remaining = _cctally_core.remaining_deadline()
    if remaining is None:
        remaining = _cctally_core._QUERY_ADMISSION_BUDGET_S[policy]
    busy = (min(_INTERACTIVE_BUSY_CAP_S, remaining)
            if policy == "interactive" else remaining)
    scope = _beside_writer()
    if scope is not None and scope.attempting:
        busy = min(busy, scope.wait_left_s())   # #1199: the build's allowance
    return max(0.0, busy)


def _connect_ro(store: str, path: pathlib.Path, policy: str, tag: str, *,
                uncached: bool = False):
    # The busy timeout is `_busy_timeout_seconds`, fixed per admission.
    # UNCACHED: no statement cache for any store (the AD31 held-session
    # reader), as stats always has (#778).
    kwargs: "dict[str, Any]" = {
        "uri": True, "timeout": _busy_timeout_seconds(policy),
        "factory": _QueryConnection, "isolation_level": None,
        "check_same_thread": True,
    }
    if store == "stats" or uncached:
        kwargs["cached_statements"] = 0      # #778
    conn = sqlite3.connect(_ro_uri(path), **kwargs)
    conn.session_tag = tag
    # #862 Task B: a long reader statement is a CPU-pacer checkpoint. The
    # connection is mode=ro under the query authorizer and holds no write;
    # the handler pauses only an enrolled dashboard owner thread at `query`
    # authority (the build's query phase). Only in a process that armed the
    # pacer (the dashboard): a CLI or test connection keeps SQLite's single
    # progress-handler slot free and pays nothing.
    progress = (None, 0)
    if getattr(_lib_cpu_pacer.PACER, "armed", False):
        progress = (_lib_cpu_pacer.progress_handler,
                    _lib_cpu_pacer.PROGRESS_HANDLER_STEPS)
        conn.set_progress_handler(*progress)
    trace = getattr(_store_mod(), "_TRACE_HOOK", None)
    if trace is not None:
        conn.set_trace_callback(trace)
    # #1216 §5.6: what the opener set, which a kept connection restores for
    # each borrower (`_restore_opener_state`).
    conn._opener_state = _OpenerState(
        row_factory=conn.row_factory, text_factory=conn.text_factory,
        isolation_level=conn.isolation_level,
        autocommit=getattr(conn, "autocommit", _NO_ATTRIBUTE),
        trace=trace, progress=progress)
    return conn


_NO_ATTRIBUTE = object()


@dataclasses.dataclass(frozen=True)
class _OpenerState:
    """A query connection's settings as `_connect_ro` left them: its
    factories, its transaction control (``autocommit`` where the runtime has
    it), and the trace callback and pacer progress handler it installed."""

    row_factory: Any
    text_factory: Any
    isolation_level: "str | None"
    autocommit: Any
    trace: Any
    progress: "tuple[Any, int]"


def _restore_opener_state(conn) -> None:
    """Put a kept connection back as its opener left it (#1216 §5.6, review
    F5, N4), so no borrower's factories, transaction control, trace or
    progress handler reach the next. Called between units, outside any
    transaction (setting the transaction control inside one would end it),
    through the base methods, so the restoration never taints a unit."""
    saved = getattr(conn, "_opener_state", None)
    if saved is None:
        return
    if conn.row_factory is not saved.row_factory:
        conn.row_factory = saved.row_factory
    if conn.text_factory is not saved.text_factory:
        conn.text_factory = saved.text_factory
    if conn.isolation_level != saved.isolation_level:
        conn.isolation_level = saved.isolation_level
    if (saved.autocommit is not _NO_ATTRIBUTE
            and conn.autocommit != saved.autocommit):
        conn.autocommit = saved.autocommit
    sqlite3.Connection.set_trace_callback(conn, saved.trace)
    sqlite3.Connection.set_progress_handler(conn, *saved.progress)


def _rw_uri(path: pathlib.Path) -> str:
    """``mode=rw``: a request writer opens an existing store and never
    creates one (a path that vanished after the precheck is refused)."""
    return f"{path.resolve().as_uri()}?mode=rw"


def _connect_writer(store: str, policy: str):
    """The request writer's one connection (spec 5.9, #862 Task B): the owner
    writers' plain connection and settings (synchronous, WAL size cap,
    in-memory statement journals; never a journal-mode or schema PRAGMA),
    which first carries its own admission. Until the admission hands it to
    the entry (`_admit_request_writer`) it has the query busy timeout, fixed
    from the running admission's deadline as a query connection's is, and
    the test trace hook."""
    conn = sqlite3.connect(_rw_uri(_store_db_path(store)), uri=True,
                           timeout=_INTERACTIVE_BUSY_CAP_S)
    try:
        _store_mod().apply_connection_policy(conn, store)
        conn.execute(
            f"PRAGMA busy_timeout={int(_busy_timeout_seconds(policy) * 1000)}")
        trace = getattr(_store_mod(), "_TRACE_HOOK", None)
        if trace is not None:
            conn.set_trace_callback(trace)
    except BaseException:
        conn.close()
        raise
    return conn


class _KeptConnection:
    """A stats.db query connection one `StatementReader` keeps between its
    read units (#862 Task B: each unit opened a fresh connection and so
    re-parsed the whole stats schema, about 0.12 s of CPU per full-size
    publication).

    Only what a fresh connection would also be is kept. Between units the
    connection has no transaction, so on the rollback-journal stats.db it
    holds no lock (a writer commits at once), and nothing of the unit
    survives: a unit that ran anything but a plain read (``taint``) is closed
    instead of kept, so no TEMP object or connection setting crosses units.
    Every unit is admitted, prechecked and bound exactly as a fresh one
    (5.13 steps 1, 2 and 7); the kept connection is handed out only while
    the path still names the file it was bound to (``claim``), so a replaced
    stats.db is opened anew, and any refusal closes it, so a refused reader
    holds no handle on the family. It belongs to the thread that kept it (a
    query connection is ``check_same_thread``).

    #1216 §5.6 adds a doctor gather's cache.db and stats.db keeps
    (`DIAGNOSTIC_CACHE_KEEP`, `DIAGNOSTIC_STATS_KEEP`), lent to several
    borrowers in turn. Nothing one unit leaves crosses to the next: a unit
    whose body tainted the connection (`_AuthorizerState.tainted`: a TEMP
    write, a PRAGMA off the read classification, a connection-level
    registration or handler) or ran a statement that raised
    (`_AuthorizerState.failed`) is torn down; every exit closes the unit's
    cursors; and `claim` and `park` restore the opener's settings
    (`_restore_opener_state`), so one borrower's factories and trace never
    reach another."""

    def __init__(self):
        self.conn = None
        self.file = None
        self.busy_ms = None
        self.thread = None

    def claim(self, observed):
        """The kept connection for a unit whose pre-open observation of the
        file is ``observed``, or None (a stale one is closed)."""
        conn, self.conn = self.conn, None
        if conn is None:
            return None
        if self.thread != threading.get_ident():
            self.conn = conn        # only its own thread may use or close it
            return None
        if self.file == observed:
            try:
                _restore_opener_state(conn)
            except Exception:
                self._close(conn)
                return None
            return conn
        self._close(conn)
        return None

    def park(self, conn, state, file) -> bool:
        """Keep ``conn`` after its unit; False when the caller must tear it
        down instead."""
        state.body = False
        if (state.tainted or state.failed or file is None
                or self.conn is not None
                or (self.thread is not None
                    and self.thread != threading.get_ident())):
            return False
        try:
            _close_unit_cursors(state)
            # The unit is over: a statement the next claim runs before its
            # own unit is installed (its busy timeout) belongs to no unit
            # (#1216 review finding 3).
            conn._unit_state = None
            conn.rollback()
            import _lib_codex_metadata
            _lib_codex_metadata.invalidate_codex_threads_table_resolution(conn)
            if conn.in_transaction:
                return False
            _restore_opener_state(conn)
            # Restoring the transaction control can begin a transaction
            # (``autocommit`` False); a kept connection never holds one
            # (#1216 review finding 6).
            if conn.in_transaction:
                return False
        except Exception:
            return False
        state.teardown = True
        self.conn, self.file = conn, file
        self.thread = threading.get_ident()
        return True

    def _close(self, conn) -> None:
        if self.thread != threading.get_ident():
            return      # another thread's connection: its owner closes it
        try:
            conn.close()
        except sqlite3.Error:
            pass

    def close(self) -> None:
        conn, self.conn = self.conn, None
        if conn is not None:
            self._close(conn)


def _build_session(primary: str, attach: "tuple[str, ...]", account,
                   policy: str, keep: "_KeptConnection | None" = None, *,
                   writer: bool = False):
    """Steps 1-8 of the 5.13 snapshot protocol. Returns
    (conn, identity, readiness, auth_state, admissions). ``keep`` (a
    stats.db session with no attachment) lends a connection kept from the
    reader's previous unit in place of step 3's connect. ``writer`` (the
    request writer, spec 5.9) connects the owner writers' ``mode=rw``
    connection instead (`_connect_writer`) and attaches read-write; every
    other step, the query authorizer included, is the same."""
    if not _private_data_dir_ok():
        raise _unavailable(primary, "unavailable",
                           "the cctally data directory is not private")
    roles = [("primary", primary)] + [
        (_ATTACH_ALIAS[a], a) for a in attach]
    admissions: "list[_Admission]" = []
    conn = None
    # The store whose file the running step reads (#1199): a lock on an
    # attached cache.db is not contention on a stats.db primary.
    reading = primary
    try:
        # 1. Admit each store in the established order (conversations, then
        # cache; spec 5.8): each holds its shared maintenance lock through the
        # checks and the connect/attach, released before reads.
        diag_reasons: "dict[str, str]" = {}
        paths: "dict[str, pathlib.Path]" = {}
        index = None
        for _role, store in roles:
            admissions.append(_admit(store, policy))
            if store in _TRANSCRIPT_STORES:
                paths[store], index = _transcript_place(store)
            else:
                paths[store] = _store_db_path(store)
            r = _precheck(store, policy, paths[store])
            if r is not None:
                diag_reasons[store] = r
        tag = _next_tag(primary)
        # 2. Pre-open observation of every file.
        observed = {}
        for role, store in roles:
            ident = _file_identity(paths[store])
            if ident is None:
                raise _unavailable(store, "absent",
                                   f"{store}.db is not present")
            observed[role] = ident
        # 3. Connect mode=ro, then the authorizer and connection-local policy.
        # A kept connection (#862 Task B) is still bound to the file just
        # observed; it gets this unit's busy timeout and its own authorizer
        # state, and keeps the policy it was opened with.
        if keep is not None and len(roles) == 1:
            conn = keep.claim(observed["primary"])
        if writer:
            conn = _connect_writer(primary, policy)
            fresh = False
        elif conn is None:
            conn = _connect_ro(primary, paths[primary], policy, tag)
            conn.transcript_index = index
            if keep is not None:
                keep.busy_ms = None
            fresh = True
        else:
            conn.session_tag = tag
            fresh = False
        if keep is not None and len(roles) == 1:
            busy_ms = int(_busy_timeout_seconds(policy) * 1000)
            if not fresh and keep.busy_ms != busy_ms:
                conn.execute(f"PRAGMA busy_timeout={busy_ms}")
            keep.busy_ms = busy_ms
        state = _AuthorizerState(tag)
        conn.set_authorizer(_make_authorizer(state))
        if not writer:
            # #1216 §5.6: this unit owns the connection's cursors and taint.
            conn._unit_state = state
        if fresh:
            conn.execute(f"PRAGMA temp_store={QUERY_TEMP_STORE}")
        if primary == "stats" and len(roles) > 1:
            # ATTACH loads the main schema first when nothing has read it, so
            # a stats.db writer's lock would be met there and taken for the
            # attached store's (#1199). Loaded here, ATTACH does not reread it.
            conn.execute(
                "SELECT 1 FROM main.sqlite_master LIMIT 1").fetchone()
        # 4. ATTACH read-only URIs (outside any transaction); a writer's
        # attachments are read-write, as its entries write them.
        for role, store in roles[1:]:
            uri = (_rw_uri if writer else _ro_uri)(paths[store])
            state.attach_allowed.add(uri)
            state.attaching = True
            reading = store
            try:
                # A literal, not a bound parameter: the authorizer sees a
                # bound ATTACH argument only as its placeholder at prepare.
                quoted = uri.replace("'", "''")
                conn.execute(f"ATTACH DATABASE '{quoted}' AS {role}")
            finally:
                state.attaching = False
        reading = primary
        for adm in admissions:
            adm.release()
        # 5. BEGIN (deferred).
        conn.execute("BEGIN")
        # 6. Identity and readiness, primary first then attachments by name.
        # The first of these reads pins the snapshot: a held snapshot's pin
        # clock starts here (#862 §1 F2.3), not when the session returns.
        stamp = _PIN_STAMP.get()
        if stamp is not None:
            stamp[1] = stamp[0]()
        attached = {role for role, _s in roles[1:]}
        readiness: "dict[str, Any]" = {}
        identities: "dict[str, StoreIdentity]" = {}
        ordered = [roles[0]] + sorted(roles[1:])
        for role, store in ordered:
            schema = "main" if role == "primary" else role
            reading = store
            r, ident = _read_store(conn, store, schema, attached=attached)
            if store in diag_reasons and r.readable:
                r = _cctally_core.Readiness(store, False, diag_reasons[store],
                                            frozenset())
            readiness[role] = r
            identities[role] = ident
        # 7. Post-read binding against the pre-open observation.
        for row in conn.execute("PRAGMA database_list").fetchall():
            role = "primary" if row[1] == "main" else row[1]
            if role not in observed:
                continue
            now = _file_identity(row[2]) if row[2] else None
            if now is None or now != observed[role]:
                raise _BindingFailed(role)
            identities[role] = dataclasses.replace(
                identities[role], file=observed[role])
        return conn, SessionIdentity(identities), readiness, state, roles
    except _cctally_core.StoreUnavailable:
        _cleanup_build(admissions, conn)
        raise
    except sqlite3.DatabaseError as exc:
        _cleanup_build(admissions, conn)
        if _hot_journal_refusal(primary, exc):
            text = _STATS_JOURNAL_REFUSAL
            if (_beside_writer() is not None and not pathlib.Path(
                    f"{_store_db_path('stats')}-journal").exists()):
                text = "stats.db could not be read"
            refusal = _unavailable(primary, "unavailable", text)
            refusal.rollback_required = True
            raise refusal from exc
        if primary in _TRANSCRIPT_STORES:
            refusal = _transcript_open_refusal(primary, reading, exc)
            if refusal is not None:
                raise refusal from exc
        text = str(exc).lower()
        if "not authorized" in text:
            raise
        if "locked" in text or "busy" in text:
            raise _unavailable(reading if primary == "stats" else primary,
                               "busy", str(exc),
                               sqlite_text=True) from exc
        if "not a database" in text or "malformed" in text:
            raise _unavailable(primary, "corrupt", str(exc),
                               sqlite_text=True) from exc
        raise
    except BaseException:
        for adm in admissions:
            adm.release()
        if conn is not None:
            _close_unit_cursors(getattr(conn, "_unit_state", None))
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            try:
                conn.close()
            except sqlite3.Error:
                pass
        raise


def _transcript_open_refusal(primary: str, reading: str, exc):
    """A transcript store that its owner has to put right first, or that is
    locked now. The owner is told at once."""
    import _lib_transcript_store as transcripts
    if transcripts.is_damaged(exc):
        reason = "corrupt"
    elif transcripts.waits_for_owner(exc):
        reason = "busy"
    else:
        return None
    if reading == primary:
        note_transcript_trouble(primary, exc)
    return _unavailable(reading, reason, str(exc), family=primary,
                        sqlite_text=True)


def note_transcript_trouble(store: str, exc: BaseException) -> None:
    """Tell the owner about an error that only its next visit ends: a broken
    file, or a journal that only a writer may roll back. A lock ends by
    itself."""
    import _lib_transcript_store as transcripts
    if transcripts.is_damaged(exc):
        reason = "corrupt"
    elif getattr(exc, "sqlite_errorcode", None) == _SQLITE_READONLY_ROLLBACK:
        reason = "recovery_pending"
    else:
        return
    _cctally_core.notify_owner(store, _cctally_core.Readiness(
        store, False, reason, frozenset()))


def _cleanup_build(admissions, conn) -> None:
    for adm in admissions:
        adm.release()
    if conn is not None:
        _close_unit_cursors(getattr(conn, "_unit_state", None))
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        try:
            conn.close()
        except sqlite3.Error:
            pass


class _BindingFailed(Exception):
    """The file a schema reads is not the file observed before the open."""


def _check_admissible(readiness: Mapping, policy: str, primary: str,
                      tolerate: "frozenset[str]" = frozenset(),
                      notify: bool = True) -> None:
    for role, r in readiness.items():
        if r.readable:
            continue
        if policy == "diagnostic" and r.reason in _DIAGNOSTIC_ADMITTED:
            continue
        if notify:
            _cctally_core.notify_owner(r.store, r)
        if r.reason in tolerate:
            # Read as it is (R8), but its owner is still told, as the
            # refusal told it, so the owner phase migrates or heals it.
            continue
        raise _unavailable(r.store, r.reason or "unavailable",
                           family=primary)


def _teardown(conn, state) -> None:
    state.body = False
    _close_unit_cursors(state)
    try:
        conn.rollback()
    except sqlite3.Error:
        pass
    try:
        import _lib_codex_metadata
        _lib_codex_metadata.invalidate_codex_threads_table_resolution(conn)
    except Exception:
        pass
    # #862 Task B: no statement runs after the ROLLBACK. Rolling back a
    # session that built TEMP views (the conversations last-good threads,
    # an account scope) resets every schema of the connection, so a listing
    # or a DETACH here re-parsed the whole attached cache.db schema (about
    # 300 objects, 2.6 ms at full size) only for the close to free it; the
    # close detaches every attachment itself.
    state.teardown = True
    try:
        conn.close()
    except sqlite3.Error:
        pass


def _build_admitted(primary: str, attach, account, policy: str,
                    keep: "_KeptConnection | None" = None, *,
                    writer: bool = False):
    """The read unit's admission (`_admit_once`). Inside
    `stats_beside_writer` an ``interactive`` stats.db unit that met a
    writer is admitted again (#1199). Only the admission is: a statement of
    an open unit is never replayed. Returns (built, overruns)."""
    overruns: "list[tuple[str, float]]" = []

    def admit():
        return (_admit_once(primary, attach, account, policy, keep, overruns,
                            writer=writer), overruns)

    scope = (_beside_writer() if primary == "stats"
             and policy == "interactive" else None)
    if scope is None:
        return admit()
    if scope.allowance_s is None:
        return _admit_beside_writer_once_more(admit, policy)
    return _admit_within_allowance(admit, policy, scope)


def _admit_beside_writer_once_more(admit, policy: str):
    """A dashboard request's stats.db admission: a contended one is tried
    once more, `_POLL_S` later, with what is left of the read unit's own
    budget (SQLite's busy cap is half of it). The sleep is an admission of
    its own, so the budget pays for it."""
    try:
        return admit()
    except _cctally_core.StoreUnavailable as exc:
        if not _writer_contention(exc):
            raise
        with _cctally_core.admission_scope(policy):
            remaining = _cctally_core.remaining_deadline()
            if remaining is not None and remaining <= _POLL_S:
                raise
            time.sleep(_POLL_S)
    return admit()


def _admit_within_allowance(admit, policy: str, scope: _BesideWriter):
    """A build's stats.db admission: contended attempts are repeated,
    `_POLL_S` apart and holding nothing between them, while the scope's
    allowance lasts. A hot journal is rechecked once whatever is left of the
    allowance, then refused. With the allowance spent, an admission still
    runs once, without a busy wait. A refusal that ends the build is raised
    as `StatsReadInterrupted`."""
    hot_journal_seen = False
    while True:
        try:
            with scope.attempt(policy):
                return admit()
        except _cctally_core.StoreUnavailable as exc:
            if not _ends_the_build(exc):
                raise
            if exc.rollback_required:
                again = not hot_journal_seen and _tighter_limit_s() > _POLL_S
                hot_journal_seen = True
                pause = _POLL_S
            else:
                pause = min(_POLL_S, scope.wait_left_s())
                again = _writer_contention(exc) and pause > 0
            if not again:
                raise _cctally_core.StatsReadInterrupted(exc) from exc
        scope.pause(pause)


def _admit_once(primary: str, attach, account, policy: str,
                keep: "_KeptConnection | None",
                overruns: "list[tuple[str, float]]", *, writer: bool):
    """`_build_session` inside one admission, retried once on a failed
    binding."""
    sink = _ADMISSION_OVERRUNS.set(overruns)
    try:
        with _cctally_core.admission_scope(policy):
            for attempt in range(2):
                try:
                    return _build_session(primary, attach, account, policy,
                                          keep, writer=writer)
                except _BindingFailed:
                    if attempt == 1:
                        raise _unavailable(
                            primary, "busy",
                            f"{primary}.db changed during the open")
    except _cctally_core.StoreUnavailable as exc:
        # AD19: an overrun is recorded on the refusal too, since a probe that
        # outlived its deadline refuses the store.
        exc.admission_overruns = tuple(overruns)
        if keep is not None:
            keep.close()
        raise
    except BaseException:
        if keep is not None:
            keep.close()
        raise
    finally:
        _ADMISSION_OVERRUNS.reset(sink)
    raise AssertionError("unreachable")  # pragma: no cover


def _admit_request_writer(primary: str, attach: "tuple[str, ...]"):
    """The request writer's admission on its own connection (spec 5.9,
    #862 Task B), returned ready for the entry.

    Every step of a cold ``query(interactive)`` session over the same stores
    runs, in the same scopes and order: the private data directory, each
    store's shared maintenance admission and precheck (conversations, then
    cache), the pre-open file identities, the connect and ATTACH under the
    query authorizer, BEGIN, the readiness and identity reads inside that
    snapshot (a version still only in the WAL included), the post-read
    binding with its one retry, and the typed refusal with its owner notice.
    Only the connection differs: the owner writers' ``mode=rw`` connection
    (`_connect_writer`), so the entry writes through the connection whose
    schema the admission already parsed instead of opening and parsing a
    second one. Before it is returned the snapshot is rolled back, the
    authorizer, the trace hook and the resolver state are removed and the
    interactive busy wait is set, so the entry holds no admission state:
    no transaction, no lock, no TEMP object. Any refusal closes it."""
    policy = "interactive"
    with _cctally_core.operation_budget(policy):
        with _cctally_core.authority_scope("query", policy=policy):
            with _cctally_core.operation_boundary(
                    f"query-session:{primary}") as latch:
                built, _overruns = _build_admitted(primary, attach, None,
                                                   policy, writer=True)
                conn, _identity, readiness, _state, _roles = built
                try:
                    _check_admissible(readiness, policy, primary)
                    conn.rollback()
                    import _lib_codex_metadata
                    _lib_codex_metadata.\
                        invalidate_codex_threads_table_resolution(conn)
                    conn.set_authorizer(None)
                    conn.set_trace_callback(None)
                    conn.execute(
                        f"PRAGMA busy_timeout="
                        f"{int(_INTERACTIVE_BUSY_CAP_S * 1000)}")
                    if latch.violated:
                        first = latch.events[0]
                        raise _cctally_core.QueryAuthorityViolation(
                            first.entry, first.capability, first.authority)
                except BaseException:
                    _cleanup_build((), conn)
                    raise
                return conn


@contextlib.contextmanager
def _session(primary: str, *, attach=(), account=None, source=None,
             policy: str = "interactive",
             tolerate: "frozenset[str]" = frozenset(),
             notify: bool = True,
             keep: "_KeptConnection | None" = None):
    if primary not in _STORES:
        raise ValueError(f"unknown store {primary!r}")
    tolerate = frozenset(tolerate)
    if not tolerate <= SCHEMA_MISMATCH_REASONS:
        raise ValueError(f"cannot tolerate {sorted(tolerate)!r}")
    attach = tuple(attach)
    for name in attach:
        if name not in _ATTACH_ALIAS or name == primary:
            raise ValueError(f"cannot attach {name!r} to {primary!r}")
    if policy not in _POLICIES:
        raise ValueError(f"unknown query policy {policy!r}")
    if account is not None and primary not in _ACCOUNT_SCOPED:
        raise ValueError("account scope applies to transcript sessions")
    if keep is not None and (attach or account is not None or not (
            primary == "stats"
            # #1216 §5.6: a doctor gather's published cache keep, for its
            # own unattached, unscoped diagnostic sessions only.
            or (primary == "cache" and policy == "diagnostic"
                and keep is DIAGNOSTIC_CACHE_KEEP.get()))):
        raise ValueError("only an unattached stats session, or a doctor "
                         "gather's diagnostic cache session, keeps its "
                         "connection")
    if account is not None:
        # Inputs are validated before any lock, attach or sidecar (5.8).
        if not str(account).strip():
            raise ValueError("account_key is required")
        if "cache" not in attach:
            raise ValueError("an account-scoped session attaches cache")
    kind = "diagnostic" if policy == "diagnostic" else "query"
    # AD29 (5.3): the outermost session of this thread creates the read
    # unit's admission budget, and a nested session draws on it. Only the
    # admission below debits it (once, at its exit), never the statements
    # this session yields to nor the caller's computation around it.
    with _cctally_core.operation_budget(policy):
        with _cctally_core.authority_scope(kind, policy=policy):
            with _cctally_core.operation_boundary(
                    f"query-session:{primary}") as latch:
                built, overruns = _build_admitted(primary, attach, account,
                                                  policy, keep)
                conn, identity, readiness, state, roles = built
                failure: "BaseException | None" = None
                try:
                    _check_admissible(readiness, policy, primary, tolerate,
                                      notify)
                    if primary == "transcripts-codex" and "cache" in attach:
                        import _lib_transcript_reader
                        _lib_transcript_reader.install_codex_threads(conn)
                    scope = None
                    if account is not None:
                        scope = str(account).strip()
                        import _lib_transcript_reader
                        _lib_transcript_reader.scope_to_account(
                            conn, primary.removeprefix("transcripts-"), scope)
                    session = QuerySession(conn, identity, readiness, scope,
                                           roles)
                    session.admission_overruns = tuple(overruns)
                    # #1216 §5.6: the session's own setup is done; what
                    # the caller runs from here is the unit's body.
                    state.body = True
                    yield session
                except BaseException as exc:
                    failure = exc
                    raise
                finally:
                    state.body = False
                    # #862 Task B: a clean unit of a keeping reader leaves
                    # its connection, rolled back, for the reader's next.
                    if not (keep is not None and failure is None
                            and not latch.violated
                            and keep.park(conn, state,
                                          identity.stores["primary"].file)):
                        _teardown(conn, state)
                    # Every exit: a denial recorded on this session refuses,
                    # even when the caller swallowed the raising statement.
                    if latch.violated and not isinstance(
                            failure, _cctally_core.QueryAuthorityViolation):
                        first = latch.events[0]
                        raise _cctally_core.QueryAuthorityViolation(
                            first.entry, first.capability,
                            first.authority) from failure


#: The purposes that may hold a query session across computation (#862 §5.5
#: amendment 5a): a dashboard or TUI build's read-model cut handle, which
#: reads every cache.db input that selects, stamps or authorizes reuse of
#: one build's published values in one snapshot.
HELD_SNAPSHOT_PURPOSES = frozenset({"read-model-cut"})
#: The reader page cache of a held snapshot (§5.11: 2 MiB per attached
#: schema, mmap off), in SQLite's negative-KiB form.
HELD_SNAPSHOT_CACHE_KIB = 2048

_HELD_SNAPSHOTS: "set[HeldQuerySnapshot]" = set()
_HELD_SNAPSHOTS_LOCK = threading.Lock()


def held_snapshots_open() -> "tuple[HeldQuerySnapshot, ...]":
    """This process's held snapshots not yet released (a diagnostic and a
    test seam: a build releases its handle before installation)."""
    with _HELD_SNAPSHOTS_LOCK:
        return tuple(_HELD_SNAPSHOTS)


class HeldQuerySnapshot:
    """One query session `QueryService.held_snapshot` opened and holds.

    The session is the ordinary one: the read unit's admission (the shared
    maintenance flock, released before ``BEGIN``), the read-only
    authorizer, one snapshot transaction, the teardown and the violation
    latch at its end. Its generator is entered and left inside one copied
    context, so its authority, latch, budget and admission scopes nest
    inside the holder's and never interleave with the scopes the holder
    opens and closes while it holds it. ``release()`` is idempotent and
    returns the hold in nanoseconds; it runs on the opening thread (the
    admission budget is thread-confined). ``file`` is the main file the
    session bound to (``(st_dev, st_ino)``).

    The snapshot is a read unit of the holder (#862 §5.5 amendment 5a,
    *Authority and admission*): when the holder's thread has no read-unit
    budget of its own, the one the session's admission created is the
    holder's until ``release()``, so every session the holder opens inside
    the interval (stats, accounts, configuration, conversations) draws on
    what the handle's admission left, keeping its own refusals.
    ``admit_by``: an absolute ``time.monotonic()`` caller deadline over
    the admission (the step-2 handoff pins within the remaining D4 time);
    every wait of the admission ends by it. ``pinned_at``: ``clock()``
    (``time.monotonic`` by default) read just before the session's first
    read after ``BEGIN``, the read that pins its snapshot (#862 §1 F2.3), so
    a holder's ceiling counts from the pin, not from this constructor's
    return."""

    __slots__ = ("primary", "purpose", "session", "conn", "file", "_context",
                 "_cm", "_opened_ns", "held_ns", "budget", "_budget_token",
                 "pinned_at", "__weakref__")

    def __init__(self, primary: str, *, purpose: str, policy: str,
                 admit_by: "float | None" = None,
                 clock: "Callable[[], float] | None" = None) -> None:
        self.primary = primary
        self.purpose = purpose
        self.held_ns: "int | None" = None
        self.budget: "_cctally_core.AdmissionBudget | None" = None
        self._budget_token = None
        self.pinned_at: "float | None" = None
        self._context = contextvars.copy_context()
        if admit_by is not None:
            current = self._context.run(_cctally_core._STORE_DEADLINE.get)
            if current is None or admit_by < current:
                self._context.run(_cctally_core._STORE_DEADLINE.set,
                                  admit_by)
        stamp = [clock or time.monotonic, None]
        self._context.run(_PIN_STAMP.set, stamp)
        self._cm = _session(primary, policy=policy)
        self.session = self._context.run(self._cm.__enter__)
        self.pinned_at = stamp[1]
        self._context.run(_PIN_STAMP.set, None)
        self.conn = self.session.conn
        stores = getattr(self.session.identity, "stores", {}) or {}
        primary_identity = stores.get("primary")
        self.file = getattr(primary_identity, "file", None)
        self._opened_ns = time.monotonic_ns()
        try:
            self.conn.execute(
                f"PRAGMA cache_size=-{HELD_SNAPSHOT_CACHE_KIB}")
            self.conn.execute("PRAGMA mmap_size=0")
        except BaseException:
            self.release()
            raise
        # The read unit's budget becomes the holder's for the interval
        # (nested opens draw on it); an enclosing unit's budget already is.
        self.budget = self._context.run(_cctally_core.admission_budget)
        if self.budget is not None \
                and _cctally_core.admission_budget() is None:
            self._budget_token = _cctally_core._ADMISSION_BUDGET.set(
                self.budget)
        with _HELD_SNAPSHOTS_LOCK:
            _HELD_SNAPSHOTS.add(self)

    @property
    def released(self) -> bool:
        return self.held_ns is not None

    def release(self) -> int:
        if self.held_ns is not None:
            return self.held_ns
        self.held_ns = max(0, time.monotonic_ns() - self._opened_ns)
        with _HELD_SNAPSHOTS_LOCK:
            _HELD_SNAPSHOTS.discard(self)
        token, self._budget_token = self._budget_token, None
        if token is not None:
            _cctally_core._reset_scope_var(_cctally_core._ADMISSION_BUDGET,
                                           token)
        self._context.run(self._cm.__exit__, None, None, None)
        return self.held_ns


class QueryService:
    """Query sessions, readiness and the restricted metadata reader."""

    @staticmethod
    def held_snapshot(primary: str, *, purpose: str,
                      policy: str = "interactive",
                      admit_by: "float | None" = None,
                      clock: "Callable[[], float] | None" = None,
                      ) -> "HeldQuerySnapshot":
        """One query session held open across computation: the one bounded
        exception to "a session lives for one read unit" (#862 §5.5
        amendment 5a). Only the ``HELD_SNAPSHOT_PURPOSES`` may hold one, and
        only on cache.db, whose WAL reader blocks no writer's commit (its
        holder verifies WAL mode in the snapshot). Admitted once, at open,
        under the interactive read budget #787 assigns to dashboard and TUI
        builds (500 ms cumulative per thread), with its typed refusals
        (``StoreUnavailable``); computation spends none, and sessions the
        holder opens inside the interval draw on what the admission left
        (``HeldQuerySnapshot``). ``admit_by`` is a tighter absolute caller
        deadline over that admission. The snapshot is pinned when this
        returns (the session's own readiness reads ran in it), and its
        ``pinned_at`` is ``clock()`` (``time.monotonic`` by default) read
        just before the first of those reads. Its reader
        page cache is 2 MiB with mmap off (§5.11). ``release()`` ends it.
        It opens under its own ``query`` scope, whatever the holder's
        authority."""
        if purpose not in HELD_SNAPSHOT_PURPOSES:
            raise ValueError(f"no held snapshot for {purpose!r}")
        if primary != "cache":
            raise ValueError(f"cannot hold a {primary!r} snapshot")
        # Opened under `query` whatever the holder's authority (the build's
        # last owner step opens it): the session's scopes nest in this one,
        # in the context the snapshot copies.
        with _cctally_core.authority_scope("query", policy=policy):
            return HeldQuerySnapshot(primary, purpose=purpose, policy=policy,
                                     admit_by=admit_by, clock=clock)

    @staticmethod
    def session(primary: str, *, attach: "tuple[str, ...]" = (),
                account: "str | None" = None, source: "str | None" = None,
                policy: str = "interactive",
                tolerate: "frozenset[str]" = frozenset(),
                keep: "_KeptConnection | None" = None):
        """``tolerate`` (a subset of `SCHEMA_MISMATCH_REASONS`) admits a
        store whose schema does not match this binary for a caller that
        reads only tables and columns it checks itself and treats their
        absence as no data; every other refusal, the admission and the
        read-only authorizer are unchanged."""
        return _session(primary, attach=attach, account=account,
                        source=source, policy=policy, tolerate=tolerate,
                        keep=keep)

    # Entry readers (spec 5.11): the facades' parameters minus ``skip_sync``,
    # over the same read kernels, inside one query session. They never sync,
    # open a full opener or fall back to direct JSONL: unavailability raises
    # StoreUnavailable and the caller keeps its existing exception path.

    @staticmethod
    def entries(range_start, range_end, *, project: "str | None" = None,
                account_key: "str | None" = None,
                policy: str = "interactive"):
        cache = importlib.import_module("_cctally_cache")
        with _session("cache", policy=policy) as s:
            return cache.iter_entries(
                s.conn, range_start, range_end, project=project,
                account_key=account_key)

    @staticmethod
    def claude_session_entries(range_start, range_end, *,
                               project: "str | None" = None,
                               account_key: "str | None" = None,
                               policy: str = "interactive"):
        cache = importlib.import_module("_cctally_cache")
        with _session("cache", policy=policy) as s:
            return cache._read_claude_session_entries(
                s.conn, range_start, range_end, project=project,
                account_key=account_key)

    @staticmethod
    def codex_entries(range_start, range_end, *,
                      account_key: "str | None" = None, speed: str = "auto",
                      policy: str = "interactive"):
        cache = importlib.import_module("_cctally_cache")
        # The hook's pinned-snapshot policy (#981 A4, #1076) keeps its own
        # read contract, exactly as in get_codex_entries.
        read_policy = cache._active_codex_read_policy()
        if read_policy is not None:
            return read_policy.read_entries(
                range_start, range_end, account_key=account_key, speed=speed)
        with _session("cache", policy=policy) as s:
            return cache.iter_codex_entries(
                s.conn, range_start, range_end, account_key=account_key, speed=speed,
                current_roots_only=True)

    @staticmethod
    def readiness(store: str, *, policy: str = "interactive",
                  notify: bool = True) -> "_cctally_core.Readiness":
        """The effect-free readiness predicate (spec 5.5, AD2).

        ``notify=False`` reads it without telling the owner about a
        not-readable state: the owner's own outstanding-work probe must
        never wake itself (revision 33, R32-V2)."""
        try:
            with _session(store, policy=policy, notify=notify) as s:
                return s.readiness["primary"]
        except _cctally_core.StoreUnavailable as exc:
            return _cctally_core.Readiness(store, False, exc.reason,
                                           frozenset())

    @staticmethod
    @contextlib.contextmanager
    def metadata(store: str):
        """The restricted diagnostic metadata reader (spec 5.12): ``mode=ro``
        under diagnostic admission with recovery suppressed and no
        current-schema gate. A repair marker or pending quarantine refuses
        before connect."""
        if store not in _STORES:
            raise ValueError(f"unknown store {store!r}")
        with _cctally_core.operation_budget("diagnostic"):
            with _cctally_core.authority_scope("diagnostic",
                                               policy="diagnostic"):
                if not _private_data_dir_ok():
                    raise _unavailable(store, "unavailable",
                                       "the cctally data directory is not "
                                       "private")
                conn = None
                overruns: "list[tuple[str, float]]" = []
                sink = _ADMISSION_OVERRUNS.set(overruns)
                try:
                    # AD29: one admission, charged to the budget on exit.
                    with _cctally_core.admission_scope("diagnostic"):
                        adm = _admit(store, "diagnostic")
                        try:
                            try:
                                _precheck(store, "diagnostic")
                            except _cctally_core.StoreUnavailable as exc:
                                if exc.reason not in ("recovery_pending",):
                                    exc.admission_overruns = tuple(overruns)
                                    raise
                            tag = _next_tag(f"metadata:{store}")
                            conn = _connect_ro(store, _store_db_path(store),
                                               "diagnostic", tag)
                            state = _AuthorizerState(tag)
                            conn.set_authorizer(_make_authorizer(state))
                            conn._unit_state = state
                            conn.execute(
                                f"PRAGMA temp_store={QUERY_TEMP_STORE}")
                            conn.admission_overruns = tuple(overruns)
                        finally:
                            adm.release()
                finally:
                    _ADMISSION_OVERRUNS.reset(sink)
                try:
                    yield conn
                finally:
                    _teardown(conn, state)

    @staticmethod
    def notify_owner(store: str, readiness) -> None:
        _cctally_core.notify_owner(store, readiness)


class WriterService:
    @staticmethod
    @contextlib.contextmanager
    def request_writer(store: str):
        """A connection for the restricted request entry points (5.9, 5.10).

        Admitted only on a readable, schema-current store (the attached cache
        and the Codex contract included); anything else raises
        `StoreUnavailable` before any mutation. It is a plain owner
        connection: the request entries' own `require_capability` calls and
        locks govern what it may write."""
        _cctally_core.require_capability("INGEST_CURRENT",
                                         entry="request_writer")
        if store != "cache":
            raise ValueError(f"no request writer for {store!r}")
        # #862 Task B: the admission runs on the writer's own connection, so
        # each store's schema is parsed once per entry, not once for a
        # read-only admission session and again for the writer.
        conn = _admit_request_writer(store, ())
        try:
            yield conn
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass


class StartupService:
    @staticmethod
    def ensure(store: str) -> None:
        """The existing full opener at the caller's authority (process),
        then close. Narrows nothing (spec 5.1)."""
        if store == "stats":
            conn = _cctally_core.open_db()
            try:
                _settle_inert_stats_sidecars(conn)
            finally:
                conn.close()
            return
        elif store == "cache":
            conn = _cache_mod().open_cache_db()
        elif store in _TRANSCRIPT_STORES:
            # Whatever a stopped owner left is rolled back or finished. An
            # index that is missing is not filled here: that reads for
            # minutes.
            import _cctally_transcript_lifecycle
            if store == "transcripts-kept":
                import _lib_transcript_kept
                _lib_transcript_kept.open_kept(mode="rw").close()
            else:
                _cctally_transcript_lifecycle.finish_interrupted(
                    store.removeprefix("transcripts-"))
            return
        else:
            raise ValueError(f"unknown store {store!r}")
        conn.close()


#: How long the startup phase waits for SQLite's EXCLUSIVE lock on stats.db
#: to settle its inert sidecars; on a busy store it leaves them (the query
#: then refuses, as before).
_SETTLE_BUSY_TIMEOUT_MS = 250


def _settle_inert_stats_sidecars(conn) -> None:
    """Remove the stats sidecars a rollback-journal store's owner open
    leaves in place although no connection can be using them (I2f item 2).

    The owner open already does what SQLite does: a read rolls a hot
    `-journal` back, and a `-wal` with frames is opened and checkpointed
    away. What SQLite leaves are files it treats as absent: a `-journal`
    that is not hot (a crash before the writer's first sync leaves its
    header zero; a zero-byte file), a zero-byte `-wal` (the unix VFS counts
    a zero-size file as nonexistent) and a `-shm` outside WAL mode. Base
    read the store with them present; the query layer refuses any of them
    (5.4) and never recovers, so the owner, which may, removes them here.

    Only under SQLite's EXCLUSIVE lock on the main file, taken without
    writing: no connection is then reading or writing the rollback-journal
    store, and SQLite has rolled back any journal that was hot before
    granting the lock. Only when the main header is rollback-journal and
    any `-wal` holds no frames, so no WAL-mode connection can exist. On a
    busy store, or in any other state, nothing is touched.

    No descriptor on stats.db is ever opened in this process while the
    lock is held: closing one drops every POSIX lock the process holds on
    the inode, SQLite's EXCLUSIVE lock included (AD19). So the header is
    read before the lock, through the AD19 child, and under the lock the
    state is re-read only through the locked connection: SQLite reads the
    header when it takes the lock and opens WAL mode if it declares WAL."""
    path = _store_db_path("stats")
    sidecars = [pathlib.Path(f"{path}{s}") for s in ("-journal", "-wal",
                                                     "-shm")]
    if not any(p.exists() for p in sidecars) or conn.in_transaction:
        return
    if _stats_header_kind(pathlib.Path(path)) != "rollback":
        return
    try:
        conn.execute(f"PRAGMA busy_timeout={_SETTLE_BUSY_TIMEOUT_MS}")
        conn.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError:
        return
    try:
        try:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            mode = conn.execute("PRAGMA journal_mode").fetchone()
        except sqlite3.Error:
            return
        if not mode or str(mode[0]).lower() == "wal":
            return
        try:
            if os.stat(sidecars[1]).st_size:
                return
        except FileNotFoundError:
            pass
        for sidecar in sidecars:
            try:
                sidecar.unlink()
            except FileNotFoundError:
                pass
    except OSError:
        return
    finally:
        conn.rollback()


# ── CLI command phases (spec 5.11, AD2) ──────────────────────────────────

#: The obligations a CLI startup phase drains through the full opener (AD2);
#: `quota_projection_incomplete` stays with armed processes and
#: `codex_maintenance_debt` with the refresh phase (5.5).
CLI_DRAINED_OBLIGATIONS = frozenset({
    "content_revision_missing", "legacy_migration_pending",
    "migration_error_sentinel",
})


def ensure_command_store(store: str) -> None:
    """A CLI command's startup phase for `store` (spec 5.11, AD2).

    Evaluates the effect-free readiness predicate first and runs the
    existing full opener, at the caller's authority (`process`), only when
    the store is not readable or carries a CLI-drained obligation: exactly
    what today's CLI open does (create, migrate, recover, epoch deferral and
    its worker launch). The predicate uses the interactive budget: a
    not-readable answer only hands the decision to the owner opener, which
    keeps its own (AD7-bounded) wait and its existing errors."""
    if _command_store_ready(store):
        return
    StartupService.ensure(store)


def _command_store_ready(store: str) -> bool:
    """AD2's predicate: readable and free of CLI-drained obligations."""
    try:
        with _session(store, policy="interactive") as s:
            states = list(s.readiness.values())
    except _cctally_core.StoreUnavailable:
        return False
    return all(r.readable and not (r.obligations & CLI_DRAINED_OBLIGATIONS)
               for r in states)


def _command_unavailable(exc: "_cctally_core.StoreUnavailable"):
    """A query-phase race to unavailability keeps the store's existing CLI
    message and class (spec 5.5): stats maintenance is today's
    `StatsDbMaintenanceError` (exit 3); cache and conversations already
    carry `<store>.db maintenance is in progress`. A refusal by a stranded
    or unreadable control names `db unblock` instead of a wait (#1220)."""
    if exc.store == "stats" and exc.reason == "maintenance":
        source = getattr(exc, "maintenance_source", None)
        return _db().stats_control_error(
            _store_mod()._stats_open_maintenance_timeout_message(),
            kinds=((source,) if source in (
                "repair_marker", "pending_quarantine") else ()))
    return None


def query_refusal(exc: BaseException
                  ) -> "_cctally_core.StoreUnavailable | None":
    """The query layer's refusal ``exc`` is, or that a command session mapped
    to ``exc`` (`_command_unavailable`), when the store may answer later;
    None for corruption and for any other error (#1199)."""
    for candidate in (exc, exc.__cause__):
        if (isinstance(candidate, _cctally_core.StoreUnavailable)
                and getattr(candidate, "query_refusal", False)):
            return None if candidate.reason == "corrupt" else candidate
    return None


def raise_if_unread(exc: BaseException) -> None:
    """Raise the refusal behind ``exc`` (`query_refusal`) for a reader that
    would otherwise answer "nothing recorded" (#1199). A store that was never
    created does hold nothing, so its absence is that answer; a missing lock
    beside an existing store is a refusal."""
    refusal = query_refusal(exc)
    if refusal is not None and not (
            refusal.reason == "absent"
            and not _store_db_path(refusal.store).is_file()):
        raise refusal


def open_command_session(primary: str, **kwargs):
    """`command_session` entered on an `ExitStack`: returns ``(session,
    stack)`` for a call site whose ``try/finally: conn.close()`` shape closes
    ``stack`` instead. The stack is closed if the entry raises."""
    stack = contextlib.ExitStack()
    try:
        session = stack.enter_context(command_session(primary, **kwargs))
    except BaseException:
        stack.close()
        raise
    return session, stack


#: Refusals a command session reports as they are instead of handing the
#: store to the startup phase: contention (the owner opener would wait the
#: same bounded maintenance again) and corruption (today's open reports it).
_COMMAND_RAISES = frozenset({"maintenance", "busy"})


def _needs_startup(session) -> bool:
    return not all(r.readable and not (r.obligations & CLI_DRAINED_OBLIGATIONS)
                   for r in session.readiness.values())


def _default_read_policy() -> str:
    """The admission policy of a reader that names none (5.3): the current
    authority's policy (a `query(interactive)` build or request reads at
    ``interactive``, a ``diagnostic`` gather at ``diagnostic``), else
    ``command`` under an established authority that names none (CLI query
    phases at ``process``), else ``interactive``."""
    a = _cctally_core.current_authority()
    if a is None:
        return "interactive"
    if a.policy is not None:
        return a.policy
    return "command"


@contextlib.contextmanager
def command_session(primary: str, *, attach: "tuple[str, ...]" = (),
                    account: "str | None" = None, startup: bool = True,
                    row_factory: Any = None, policy: "str | None" = None,
                    tolerate: "frozenset[str]" = frozenset(),
                    keep: "_KeptConnection | None" = None):
    """One CLI read unit over `primary` (spec 5.11, AD2, AD21).

    The session is the read unit: the caller reads (and captures what it
    needs) inside it and leaves before rendering or computing, so a
    rollback-journal stats session's SHARED lock is held only while the
    unit reads and a `record-usage` commit never waits on a command's
    computation (AD21).

    Startup (AD2) is evaluated from the session itself: a readable store
    with no CLI-drained obligation is read directly. Otherwise the session
    is closed, the existing full owner opener runs for every store the
    session reads, at the caller's `process` authority (create, migrate,
    recover, epoch deferral and its worker launch, as today's CLI open),
    and the session opens again. Maintenance and busy refusals are reported
    as they are (the owner opener would wait the same bounded maintenance
    again); stats maintenance keeps today's `StatsDbMaintenanceError`.

    The session connection gets the owner opener's row factory for
    `primary` (``sqlite3.Row`` for stats, plain tuples for cache and
    conversations), so an existing kernel reads it exactly as it read the
    owner connection; ``row_factory`` overrides it. ``startup=False`` is
    for a caller whose own startup phase already ran, or that must never run
    it. ``policy`` overrides the default, e.g. ``diagnostic`` for a reader
    that reads whatever schema the store has. The default is the current
    authority's own policy when it names one (5.3: ``interactive`` for a
    snapshot build, a TUI render and a dashboard request narrowed to
    ``query(interactive)``), ``command`` under an authority that names none
    (the CLI's ``process`` main thread: its query phases), and
    ``interactive`` with no authority established. ``tolerate`` is
    `QueryService.session`'s."""
    if policy is None:
        policy = _default_read_policy()

    def _open(stack):
        return stack.enter_context(QueryService.session(
            primary, attach=attach, account=account, policy=policy,
            tolerate=tolerate, keep=keep))

    # Decided at the caller's authority, before the session narrows this
    # thread to `query`: inside the open session no thread holds the
    # full-opener capabilities, so a CLI-drained obligation would never be
    # drained (5.11, AD2).
    permitted = _startup_permitted() if startup else False
    try:
        stack = contextlib.ExitStack()
        try:
            session = None
            if startup:
                try:
                    session = _open(stack)
                except _cctally_core.StoreUnavailable as exc:
                    if exc.reason in _COMMAND_RAISES:
                        raise
                    if not permitted:
                        # A request ceiling never runs the startup phase:
                        # the owner is told and the refusal stands (5.5).
                        _cctally_core.notify_owner(exc.store, _cctally_core.
                                                   Readiness(exc.store, False,
                                                             exc.reason,
                                                             frozenset()))
                        raise
                if session is not None and _needs_startup(session):
                    if not permitted:
                        # Readable (an obligation only): read it as it is;
                        # the obligation stays with its owner (5.5).
                        startup = False
                    else:
                        stack.close()
                        session = None
                if session is None and startup:
                    # Attachments first: the conversations owner opener opens
                    # cache.db itself, so cache is established first, as today.
                    for store in tuple(attach) + (primary,):
                        StartupService.ensure(store)
            if session is None:
                session = _open(stack)
        except BaseException:
            stack.close()
            raise
        with stack:
            if row_factory is not None:
                session.conn.row_factory = row_factory
            elif primary == "stats":
                session.conn.row_factory = sqlite3.Row
            yield session
    except _cctally_core.StoreUnavailable as exc:
        mapped = _command_unavailable(exc)
        if mapped is None:
            raise
        raise mapped from exc


def read_unit(primary: str, **kwargs):
    """`command_session` under its AD21 name, for a consumer read function
    or a read group that today runs in one transaction."""
    return command_session(primary, **kwargs)


class HeldSessionConnection:
    """A query session's connection whose ``close()`` ends the session
    (rollback, TEMP dropped, detach, close, authority restored, and the read
    unit's admission budget disposed of when this session created it).

    For a consumer read function whose existing shape is ``conn = open();
    try: ... finally: conn.close()`` (AD21: the function is the read unit).
    Everything else is the session connection's own attribute."""

    def __init__(self, session, stack):
        self._conn = session.conn
        self._stack = stack
        self.session = session

    _OWN = frozenset({"_conn", "_stack", "session"})

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        # A consumer that sets ``row_factory`` (or any connection attribute)
        # sets it on the session's connection, as it did on the owner one.
        if name in HeldSessionConnection._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self._conn, name, value)

    def close(self) -> None:
        self._stack.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False


def held_session(primary: str, *, row_factory: Any = None,
                 **kwargs) -> HeldSessionConnection:
    """`QueryService.session(primary, **kwargs)` entered and handed back as a
    `HeldSessionConnection`; the stack is closed if the entry raises. Never
    runs a startup phase (a reader that may convert a store says so with
    `reader_retry`)."""
    stack = contextlib.ExitStack()
    try:
        session = stack.enter_context(QueryService.session(primary, **kwargs))
        if row_factory is not None:
            session.conn.row_factory = row_factory
    except BaseException:
        stack.close()
        raise
    return HeldSessionConnection(session, stack)


def held_dashboard_cache() -> HeldSessionConnection:
    """Read base rows for the dashboard source bundle during a deferred 050.

    #1215: a deferred dispatcher leaves its migration fence in place. The
    generic schema refusal still applies to cuts, dispatch memoization and
    rollup reuse. Verify the compatibility table and automatic tier proof
    on this read unit's own snapshot without changing its readiness.
    """
    conn = held_session("cache", tolerate=frozenset({"schema_behind"}))
    try:
        if not conn.session.readiness["primary"].readable:
            version = conn.session.identity.stores["primary"].user_version
            if not 0 <= version < 50 or conn.execute(
                    "SELECT 1 FROM main.sqlite_master "
                    "WHERE name='conversation_messages'").fetchone() is None:
                raise _unavailable("cache", "schema_behind")
            cache = _cache_mod()
            try:
                conn.session.cache_upgrade = cache._require_codex_service_tier(conn)
            except cache.CodexHistoryUnavailable as exc:
                raise _unavailable("cache", "schema_behind") from exc
        return conn
    except BaseException:
        conn.close()
        raise


def reads_through_query() -> bool:
    """Whether this thread reads as a pure query caller (spec 5.11): an
    established authority without WRITE (a request ceiling, a narrowed query
    or diagnostic scope). An owner phase (`process`) and a thread with no
    authority keep the owner facades and openers, as before."""
    a = _cctally_core.current_authority()
    return a is not None and "WRITE" not in a.capabilities


def _startup_permitted() -> bool:
    """Whether a reader's startup phase may run on this thread: under an
    established authority only with every full-opener capability; with none
    established, as unspecified authority permits (landing parts 1–2)."""
    if _cctally_core.current_authority() is None:
        return all(_cctally_core.has_capability(c)
                   for c in _READER_STARTUP_CAPABILITIES)
    return holds_owner_startup()


def holds_owner_startup() -> bool:
    """Whether the current thread may run a store's startup phase: an
    established authority holding every capability a full opener's branch
    may need. A request ceiling (`query`, `diagnostic`, `request_writer`)
    and a thread with no authority do not."""
    return (_cctally_core.current_authority() is not None
            and all(_cctally_core.has_capability(c)
                    for c in _READER_STARTUP_CAPABILITIES))


#: Test seam (#862 §1 F2.4): called as ``(sql, rows)`` for every page
#: `StatementReader.stream` holds, so a test can bound the rows a streamed
#: read keeps at once. ``None`` in production.
_ROWS_HELD_OBSERVER: "Callable[[str, int], Any] | None" = None


def _close_stream_cursor(cur) -> None:
    """A streamed read's cursor, closed when its generator ends; a unit that
    ended first already closed its connection, which is not an error."""
    try:
        cur.close()
    except sqlite3.ProgrammingError:
        pass


class _MaterializedCursor:
    """A cursor-shaped view of rows already read inside a closed session."""

    def __init__(self, rows: list, description):
        self._rows = rows
        self._pos = 0
        self.description = description
        self.rowcount = -1
        self.lastrowid = None

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchmany(self, size: int = 1):
        out = self._rows[self._pos:self._pos + size]
        self._pos += len(out)
        return out

    def fetchall(self):
        out = self._rows[self._pos:]
        self._pos = len(self._rows)
        return out

    def __iter__(self):
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row

    def close(self) -> None:
        self._rows = []


class StatementReader:
    """A read-only, connection-shaped reader whose every statement is one read
    unit (AD21: "today's per-statement reads become sessions of one read
    unit").

    A command that handed an owner `open_db()` connection to a kernel read
    it one autocommit statement at a time. Each `execute` here opens a
    `command_session`, runs the statement, materializes its rows and closes
    the session before returning, so no SHARED lock outlives the statement
    and the kernel's computation between statements never blocks a stats
    writer.

    A kernel that brackets several statements in an explicit ``BEGIN`` ...
    ``ROLLBACK``/``COMMIT`` to read one consistent snapshot already names a
    read unit: the ``BEGIN`` opens one session (whose own deferred
    transaction is the snapshot), the bracketed statements read it, and the
    closing statement ends the session. ``in_transaction`` reports whether
    such a unit is open, as on a connection, and ``commit()`` /
    ``rollback()`` end it as they end a connection's read transaction.

    Construction runs the startup phase (AD2) once, so an open failure is
    reported where today's `open_db()` reported it; later statements read
    the established store. A write, DDL or denied PRAGMA is refused by the
    session's authorizer as for any query. `close()` ends an open unit.

    ``on_session(conn)``, when given, runs on every session's connection
    right after it opens, before the statement: per-connection TEMP state a
    kernel reads through (a TEMP view naming an attached table), which a
    per-statement session would otherwise lose between statements. The
    session's authorizer governs it like any other statement.

    ``reuse_connection`` (#862 Task B; an unattached stats reader without
    ``on_session``) keeps the connection between units (`_KeptConnection`):
    each unit is still admitted, prechecked, bound to the file and ended,
    but does not re-open and re-parse the store's schema. A unit that runs
    anything but a read (``SELECT``, ``WITH`` or a PRAGMA read form,
    `_reusable`) is closed instead of kept, as
    every unit used to be. `close()` closes the kept connection."""

    #: An explicit ``BEGIN`` opens one session whose own read transaction
    #: every bracketed statement reads (the class docstring), so a kernel that
    #: needs one snapshot across several statements may bracket them (#862
    #: I8v: the Codex digest's content key, `_lib_dashboard_sources`).
    brackets_read_snapshot = True

    #: The statements a unit may run and still leave its connection kept:
    #: plain reads, and the read forms of the PRAGMAs readers query (no
    #: ``=`` and, for an argument-free PRAGMA, no ``(value)`` either, which
    #: would set it; a table-valued PRAGMA's argument names a table). The
    #: PRAGMA classification is the module's one shared policy
    #: (`pragma_reads_only`), which the query authorizer also applies.
    _REUSABLE_VERBS = frozenset({"SELECT", "WITH"})
    _READ_PRAGMAS = _READ_PRAGMAS
    _READ_TABLE_PRAGMAS = _READ_TABLE_PRAGMAS

    @classmethod
    def _reusable(cls, sql: str, verb: str) -> bool:
        if verb in cls._REUSABLE_VERBS:
            return True
        if verb != "PRAGMA":
            return False
        body = sql.lstrip()[len("PRAGMA"):].strip().rstrip(";").strip()
        if "=" in body:
            return False
        name = body.split("(", 1)[0].strip()
        return pragma_reads_only(name, body if "(" in body else None)

    def __init__(self, primary: str, *, attach: "tuple[str, ...]" = (),
                 row_factory: Any = None, startup: bool = True,
                 policy: "str | None" = None,
                 on_session: "Callable[[sqlite3.Connection], Any] | None"
                 = None, reuse_connection: bool = False):
        self._primary = primary
        self._attach = tuple(attach)
        self._policy = policy
        self._on_session = on_session
        self._keep = (_KeptConnection() if reuse_connection
                      and primary == "stats" and not self._attach
                      and on_session is None else None)
        #: #1216 §5.6: a diagnostic cache reader inside a doctor gather
        #: (no attachment, no startup, no ``on_session``) borrows the
        #: gather's kept connection, which only the gather closes.
        self._borrowed_keep = False
        if (self._keep is None and primary == "cache"
                and policy == "diagnostic" and not self._attach
                and not startup and on_session is None):
            shared = DIAGNOSTIC_CACHE_KEEP.get()
            if shared is not None:
                self._keep = shared
                self._borrowed_keep = True
        self.row_factory = (row_factory if row_factory is not None
                            else (sqlite3.Row if primary == "stats"
                                  else None))
        self._unit: "tuple[Any, contextlib.ExitStack] | None" = None
        #: #1218: the `read_group` around the caller's statements, if any:
        #: ``declared`` until its first statement asks for the unit, then
        #: ``open``, or ``alone`` once that unit was refused or has ended.
        self._group: "str | None" = None
        self._group_error: "sqlite3.Error | None" = None
        self._trace = None
        if startup:
            with command_session(primary, attach=self._attach,
                                 policy=policy):
                pass

    @property
    def in_transaction(self) -> bool:
        return self._unit is not None or self._group == "declared"

    def unit_in_transaction(self) -> bool:
        """Whether the open unit's SQLite transaction is still live
        (``Connection.in_transaction``), unlike `in_transaction`, the
        reader's logical flag: SQLite may end the transaction on an error
        (an I/O error) while the unit stays open (#1216 §5.4, review N5)."""
        return self._unit is not None and self._unit[0].conn.in_transaction

    def unit_identity(self) -> "StoreIdentity | None":
        """The primary store's identity, read in the open unit's own snapshot
        (spec 5.13), or ``None`` without a unit whose transaction is live."""
        if not self.unit_in_transaction():
            return None
        return self._unit[0].identity.stores["primary"]

    def _open_session(self, stack: contextlib.ExitStack):
        keep = self._keep
        if self._borrowed_keep and keep is not DIAGNOSTIC_CACHE_KEEP.get():
            keep = None     # the gather that lent it has ended
        return stack.enter_context(command_session(
            self._primary, attach=self._attach, startup=False,
            row_factory=self.row_factory, policy=self._policy,
            keep=keep))

    def _session(self, stack: contextlib.ExitStack, reusable: bool = False):
        session = self._open_session(stack)
        if not reusable:
            _discard_unit(session.conn)
        if self.row_factory is None:
            session.conn.row_factory = None
        if self._trace is not None:
            session.conn.set_trace_callback(self._trace)
        if self._on_session is not None:
            self._on_session(session.conn)
        return session

    def set_trace_callback(self, callback) -> None:
        """Traces every later statement, in whichever session runs it."""
        self._trace = callback
        if self._unit is not None:
            self._unit[0].conn.set_trace_callback(callback)

    @staticmethod
    def _verb(sql: str) -> str:
        head = sql.lstrip().split(None, 1)
        return head[0].rstrip(";").upper() if head else ""

    def execute(self, sql, parameters=()):
        verb = self._verb(sql)
        if verb == "BEGIN":
            if self.in_transaction:
                raise sqlite3.OperationalError(
                    "cannot start a transaction within a transaction")
            self._open_unit()
            return _MaterializedCursor([], None)
        if verb in ("ROLLBACK", "COMMIT", "END"):
            if not self.in_transaction:
                raise sqlite3.OperationalError(
                    "cannot %s - no transaction is active" % verb.lower())
            self._end_unit()
            return _MaterializedCursor([], None)
        self._admit_group()
        if self._unit is not None:
            conn = self._unit[0].conn
            if not self._reusable(sql, verb):
                _discard_unit(conn)
            conn.row_factory = self.row_factory
            try:
                cur = conn.execute(sql, parameters)
                return _MaterializedCursor(cur.fetchall(), cur.description)
            except sqlite3.Error as exc:
                self._note_lost_group(conn, exc)
                raise
        with contextlib.ExitStack() as stack:
            cur = self._session(
                stack, reusable=self._reusable(sql, verb),
            ).conn.execute(sql, parameters)
            rows = cur.fetchall()
            description = cur.description
        return _MaterializedCursor(rows, description)

    def _open_unit(self) -> None:
        stack = contextlib.ExitStack()
        try:
            session = self._session(stack, reusable=True)
        except BaseException:
            stack.close()
            raise
        self._unit = (session, stack)

    def declare_group(self) -> bool:
        """`read_group`'s start. False inside an open unit or another group:
        the statements join that one, which its own caller ends."""
        if self._unit is not None or self._group is not None:
            return False
        self._group = "declared"
        return True

    def end_group(self) -> None:
        self._end_unit()
        self._group = self._group_error = None

    def _admit_group(self) -> None:
        """Before a statement: open the declared group's unit, or refuse a
        group whose snapshot is gone."""
        if self._group_error is not None:
            raise self._group_error
        if self._group == "declared":
            # A refusal is this statement's, once: the next ones run alone.
            self._group = "alone"
            self._open_unit()
            self._group = "open"

    def _note_lost_group(self, conn, exc: sqlite3.Error) -> None:
        """An error that ended the group's transaction ended its snapshot."""
        if self._group == "open" and not conn.in_transaction:
            self._group_error = exc

    #: #862 §1 F2.4: the most rows `stream` holds at once unless told.
    STREAM_PAGE_ROWS = 512

    def stream(self, sql, parameters=(), *, page_rows: "int | None" = None):
        """Yield one read's rows inside the open unit, holding at most
        ``page_rows`` of them at once (#862 §1 F2.4(a)(b)).

        `execute` reads a statement's whole result before its caller sees a
        row (`_MaterializedCursor(cur.fetchall())`), which is what an ordinary
        reader wants. A whole-history read — the verify's shard query, the
        settlement's change-ledger scan — then holds every row at once (429
        of 481 MB traced in a full-size verify). This reads the same
        statement through the unit's own cursor a page at a time, so the rows
        come from the unit's snapshot exactly as `execute`'s would. It needs
        an open unit (``BEGIN``): outside one each statement is its own
        session, which a half-consumed generator would hold open. Only a read
        (`_reusable`) may stream."""
        verb = self._verb(sql)
        if not self._reusable(sql, verb):
            raise sqlite3.OperationalError(
                "stream reads only: %s" % (verb or "<empty>"))
        self._admit_group()
        if self._unit is None:
            raise sqlite3.OperationalError("stream needs an open read unit")
        size = max(1, int(page_rows or self.STREAM_PAGE_ROWS))
        observer = _ROWS_HELD_OBSERVER
        conn = self._unit[0].conn
        conn.row_factory = self.row_factory
        try:
            cur = conn.execute(sql, parameters)
        except sqlite3.Error as exc:
            self._note_lost_group(conn, exc)
            raise
        try:
            while True:
                try:
                    page = cur.fetchmany(size)
                except sqlite3.Error as exc:
                    self._note_lost_group(conn, exc)
                    raise
                if not page:
                    return
                if observer is not None:
                    observer(sql, len(page))
                yield from page
                page = None
        finally:
            _close_stream_cursor(cur)

    def _end_unit(self) -> None:
        unit, self._unit = self._unit, None
        if self._group is not None:
            self._group = "alone"
        if unit is not None:
            unit[1].close()

    def commit(self) -> None:
        """Ends an open read unit, as a connection's ``commit()`` ends its
        read transaction; nothing is written."""
        self._end_unit()

    def rollback(self) -> None:
        self._end_unit()

    def close(self) -> None:
        self._end_unit()
        if self._keep is not None and not self._borrowed_keep:
            self._keep.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False


class DashboardCycleReader(StatementReader):
    """#1215: recheck the deferred export on each post-capture cost read."""

    def __init__(self):
        super().__init__("cache", startup=False)

    def _open_session(self, stack: contextlib.ExitStack):
        held = stack.enter_context(held_dashboard_cache())
        held.row_factory = self.row_factory
        return held.session


@contextlib.contextmanager
def read_group(conn):
    """Consecutive statements of one caller as one read unit (#1218).

    Every statement a `StatementReader` runs by itself is admitted,
    prechecked, bound and ended on its own, which costs a dashboard build
    more CPU than the small statements it runs. A caller whose statements
    follow each other brackets them here: they read one snapshot, and the
    unit ends with the block. The unit holds stats.db's SHARED lock, which a
    `record-usage` commit waits for (AD21), and the CPU pacer may pause
    inside it, so keep the block to short statements: no work over a history,
    no read of a source or configuration file and no `_perf.phase`.

    The block's first statement opens the unit, inside its caller's own
    handler. A refusal is that statement's, once, and the later ones run
    alone. A statement that fails while SQLite keeps the transaction leaves
    the group as it is; one that loses it (an I/O error) ends the snapshot,
    so every later statement of the block raises that error too.

    Any other connection, and a reader already in a unit or a group, is left
    as it is."""
    declare = getattr(type(conn), "declare_group", None)
    declared = declare is not None and declare(conn)
    try:
        yield conn
    finally:
        if declared:
            conn.end_group()


#: Refusals a reader's base opener (`stats_open_guarded`, recovering, then
#: ``mode=ro``) read through and that the owner opener resolves: a
#: not-yet-converted WAL header or other unreadable file state, an
#: interrupted rebuild, a missing maintenance lock (item 6, AD2).
_READER_STARTUP_REASONS = frozenset({"unavailable", "recovery_pending",
                                     "absent"})
#: Refusals base's ``mode=ro`` open read as they were; the diagnostic policy
#: admits them read-only (5.12).
_READER_DIAGNOSTIC_REASONS = frozenset({"schema_behind", "schema_ahead"})
_READER_STARTUP_CAPABILITIES = ("WRITE", "STARTUP", "MAINTENANCE", "LAUNCH")


def reader_startup(store: str) -> "str | None":
    """The startup phase of a reader that runs no command startup of its own
    (`alerts`' label and test-alert account, `config`'s account-budget refs;
    spec AD2, Task 2 item 6; CLI `explain` before its query phase, revision
    31). Returns the policy to read `store` with.

    Effect-free first: a readable store is read as it is (obligations stay
    with the command openers, as before). Any refusal is then handed to
    `reader_retry`, whose policy is returned; when it declines, the reader
    reads with its default policy and keeps its existing handling."""
    try:
        with _session(store, policy="interactive"):
            return None
    except _cctally_core.StoreUnavailable as exc:
        reason = exc.reason
    return reader_retry(store, reason)[1]


def reader_retry(store: str, reason: str) -> "tuple[bool, str | None]":
    """What a reader does about a query refusal for `reason` that base's
    reader (a raw or guarded ``mode=ro`` open) read through (spec AD2; Task 2
    item 6, I2f item 1). Returns ``(retry, policy)``: whether to open the
    session again, and with which policy (``None``: the default).

    A schema-behind or -ahead store is read read-only under the diagnostic
    policy, as base's ``mode=ro`` open read it: running the owner opener
    there would start the epoch rebuild and refuse the read. It needs the
    diagnostic capabilities, which a `query`-ceiling caller (an HTTP read
    route) or a thread with no authority lacks; such a caller keeps the
    refusal. Any other refusal the
    owner opener resolves (a WAL-header or otherwise unreadable stats file,
    an interrupted rebuild, a missing lock beside an existing store; never
    a missing store, which a reader does not create) runs the existing full
    opener
    when the caller holds the authority to (the `process` capabilities),
    then reads the established store. Corruption, maintenance and busy are
    the reader's existing handling, as is a deferral the opener raises (the
    read is then retried and refused again)."""
    def holds(*capabilities):
        # An established authority only: a thread or worker with none (a
        # dashboard diagnosis worker) never converts a store or widens.
        return (_cctally_core.current_authority() is not None
                and all(_cctally_core.has_capability(c) for c in capabilities))

    if reason in _READER_DIAGNOSTIC_REASONS:
        if holds("METADATA"):
            return True, "diagnostic"
        return False, None
    if reason == "absent" and not _store_db_path(store).is_file():
        # A missing lock beside an existing store is the owner's to create;
        # a missing store is not created by a reader (base reported it).
        return False, None
    if reason in _READER_STARTUP_REASONS and holds(
            *_READER_STARTUP_CAPABILITIES):
        try:
            StartupService.ensure(store)
        except _db().StatsRebuildDeferred:
            pass
        return True, None
    return False, None


def statement_reader(primary: str, **kwargs) -> StatementReader:
    """A `StatementReader` over `primary` (spec AD21)."""
    return StatementReader(primary, **kwargs)
