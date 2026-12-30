"""Query side of the incremental accounting read models (#862 §5.5, §5.8).

Query only: nothing here writes, opens an owner connection or projects. A
build captures one **matching cut** (``capture_cut``) and every reader then
reads projection rows visible at that cut's ``applied_seq`` plus the
partial-slot edges of its windows from base rows, so a published value
costs work in proportion to the published scope and the change, never to
the retained history.

The cut (§5.5, ruling 1 of #862 I4)
-----------------------------------
``capture_cut(session, providers)`` reads, in one short #787 query session,
each requested provider's serving generation (``_cctally_read_model_owner.
serving_generation``: armed, provider ``ready``, current epoch, at or above
the floor) and the provider's feed head. The cut is **matching** only when
``applied_seq == head`` for every requested provider; otherwise it returns
``None`` and the owner runs its fallback (projector, then the
``owner_phase_capture`` handoff) or the caller keeps its cold path. It never
reads a consumer row: what a projection reflects is its generation's
``applied_seq``.

A ``Cut`` is an immutable value. A dashboard or TUI build reads it
through its **cut handle** (#862 §5.5 amendment 5a, ``open_cut_handle``):
one held, read-only ``cache.db`` query session
(``QueryService.held_snapshot``), opened after the build's owner phase and
before its first consumer, in whose snapshot the cut itself is read. Every
projection reader of the build reads in that snapshot (``reading``), and so
does every other cache input that selects, stamps or authorizes reuse of the
build's published values (the dispatch signature, the retraction counts, the
Codex read scope, the quota dependency: ``held_connection``,
``require_handle``). Nothing re-verifies the cut mid-build, because nothing
can move inside the snapshot; a hook commit during the build is published by
the next build. The handle is released when the last such read returns,
before installation, any output and any read of a provider the cut does not
cover (``release_build_handle``; #862 §1 Amendment F1, F1.2); a projection
or stamp read of a held build outside it raises ``HeldSnapshotViolation``,
and a read past its pin ceiling (``PIN_CEILING_SECONDS``) releases it and
raises ``CutHandleExpired``, so the build's owner decides each covered
provider again (F1.3).

A cut read outside a held build (a request route's own capture, tests:
``using_cut``) keeps per-read verification: each reader opens its own short
query session (or reuses the one ``reading`` holds, or the connection it is
given) and verifies the cut there first; a moved cut raises ``CutMoved`` and
the caller abandons the projection read instead of mixing two states.

Windows and endpoint conventions (§5.4)
---------------------------------------
``Window`` carries the exact interval in integer microseconds with explicit
endpoint inclusion, and optionally the cold reader's **text predicate**
(``iter_entries`` and the session reader compare the stored
``timestamp_utc`` text with ``isoformat()`` bounds). Complete slots come
from the projections; each partial slot is read from base rows through
``outward_text_bounds`` and decided by the exact parsed instant and, when the
window carries one, by the same text predicate the cold reader applies, so a
row exactly at a boundary is admitted exactly when the cold reader admits it.
(A row strictly inside a complete slot satisfies both predicates: the two
orders differ only at an instant equal to a bound, which lies in an edge.)

Arithmetic (§5.3)
-----------------
Money is returned as exact sums (``_lib_exact_sum.ExactSum``) per node; the
caller rounds once with the node's semantics (``"ieee"`` for a node that was
a left fold or builtin ``sum``, ``"fsum"`` for an ``fsum``/``stable_sum``
node). Tokens and counts are integers.
"""
from __future__ import annotations

import bisect
import contextlib
import contextvars
import datetime as dt
import os
import sqlite3
import threading
import time
import weakref
from dataclasses import dataclass, field, replace as _replace
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

import _lib_read_models as rm
from _lib_exact_sum import ExactSum

#: The providers ``holding_cut`` and ``route_cut`` capture by default (the
#: dashboard's and every legacy reader's; #1144 S1 §6.12, S3 serves
#: Antigravity).
DEFAULT_PROVIDERS = ("claude", "codex")
#: The legacy name of ``DEFAULT_PROVIDERS``.
PROVIDERS = DEFAULT_PROVIDERS
#: Every provider ``capture_cut`` admits (#1144 S1 §6.12): Antigravity only
#: through an explicit request.
CUT_PROVIDERS = ("claude", "codex", "antigravity")
ANTIGRAVITY = "antigravity"
SYNTHETIC_MODEL = "<synthetic>"
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
_ONE_US = dt.timedelta(microseconds=1)
_SLOT_US = rm.SLOT_SECONDS * 1_000_000

CLAUDE_TOKEN_COLUMNS = {
    "input": "input_tokens", "output": "output_tokens",
    "cache_read": "cache_read_tokens", "cache_create": "cache_create_tokens",
    "cache_create_5m": "cache_create_5m_tokens",
    "cache_create_1h": "cache_create_1h_tokens",
}
CLAUDE_OPERANDS = (
    "source_path", "line_offset", "timestamp_utc", "msg_id", "req_id",
    "model", "account_key", "input_tokens", "output_tokens",
    "cache_read_tokens", "cache_create_tokens", "cache_create_5m_tokens",
    "cache_create_1h_tokens", "speed", "cost_usd_raw")
_MEASURES_SQL = ("n, first_ts, first_id, last_ts, last_id, "
                 + ", ".join(CLAUDE_TOKEN_COLUMNS.values()) + ", money")
_VISIBLE = " AND v_from <= ? AND (v_to IS NULL OR v_to > ?)"


def _owner():
    import _cctally_read_model_owner
    return _cctally_read_model_owner


def _db():
    import _cctally_db
    return _cctally_db


_PRICING: "list[rm.PricingKernels]" = []


def _pricing() -> rm.PricingKernels:
    """The per-entry kernels this process's generations price with (the
    applier's default kernels; one per process, like its pricing digest)."""
    if not _PRICING:
        _PRICING.append(rm.default_pricing())
    return _PRICING[0]


def set_pricing(kernels: "rm.PricingKernels | None") -> None:
    """Tests: install the kernels the applier was given (``None`` resets)."""
    _PRICING.clear()
    if kernels is not None:
        _PRICING.append(kernels)


def to_us(value: dt.datetime) -> int:
    """Integer microseconds since the epoch of an instant. A naive one is
    read as ``astimezone`` reads it (host-local), exactly as the cold
    readers' ``astimezone(utc).isoformat()`` bounds do."""
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.astimezone(dt.timezone.utc)
    return (value - _EPOCH) // _ONE_US


def _load_token(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
        if not data or data[0] != 1:
            raise ValueError("unknown token-lane encoding")
        return int.from_bytes(data[1:], "big", signed=True)
    return int(value)


# ── the cut ─────────────────────────────────────────────────────────────────

class CutMoved(Exception):
    """The store moved past the captured cut before a reader ran: the build
    must not combine reads of two states."""


class HeldSnapshotViolation(BaseException):
    """A read of a held build outside its cut handle: a projection read
    before the handle opened or after it was released, a dispatch-stamp read
    with no handle open, or an owner-only (``process``) step inside the
    handle (#862 §5.5 amendment 5a). A programming error, never a race: a
    ``BaseException`` for the same reason #787's authority violation is
    one, so a consumer's ``except Exception`` cannot turn it into a silent
    cold read."""

    def __init__(self, what: str, why: str) -> None:
        super().__init__(f"{what} {why}")
        self.what = what


class CutHandleExpired(BaseException):
    """A held build's protected read phase reached the cut handle's
    absolute ceiling (``PIN_CEILING_SECONDS`` from the pin; #862 §1
    Amendment F1, F1.2): the handle is released and the build unwinds, and
    its owner builds once more deciding each provider the handle's cut
    covered on its own (F1.3): a live publication is kept, a readable
    ``ready`` provider with none is built cold once, and the next tick
    builds again. A ``BaseException`` so no consumer handler keeps
    reading."""

    def __init__(self, held_s: float, providers=()) -> None:
        super().__init__(f"cut handle held {held_s:.3f}s past its ceiling")
        self.held_s = held_s
        #: The providers the expired handle's cut covered: the ones the
        #: build's owner decides again (``keep_uncovered``'s ``keep``).
        self.providers = tuple(providers)


class GenerationLeaseLost(CutHandleExpired):
    """A held build's reader lease on a generation its cut read is gone
    when the build is about to install (§5.5 amendment 5a, *Lifetime*: the
    lease is revalidated before installation; another owner collected or
    took it over during a long build). Nothing the build read is installed:
    its owner keeps the last coherent publication of every provider the
    handle's cut covered, exactly as after an expiry, and the next owner
    phase leases again. Not an expiry, so it never moves the expiry
    cycle."""

    def __init__(self, providers=(), generations=()) -> None:
        super().__init__(0.0, providers)
        self.args = (f"reader lease lost on generation(s) "
                     f"{sorted(generations)}",)
        self.generations = tuple(sorted(generations))


class UncoveredReadMoved(CutHandleExpired):
    """A provider the build's cut did not cover is read after the cut
    handle's release (#862 §1 Amendment F1, F1.2), and that read must find
    the identities the handle read for it: the store file and its
    incarnation, the provider's readiness and generation state, and its
    external dependencies' file binding. Its own data counters may advance
    (the read is stamped with the ones it saw). A writer moved a bound
    identity between the two: nothing the build read is installed, exactly
    as after a lost lease, and its owner decides the covered providers
    again. Raised before the uncovered provider's capture, so no cold leg
    was built."""

    def __init__(self, provider: str, providers=()) -> None:
        super().__init__(0.0, providers)
        self.args = (f"{provider} moved between the cut and its own read",)
        self.provider = provider


class RebuildStraddled(CutHandleExpired):
    """A provider was ``ready`` at both ends of a build under another
    rebuild token (a rebuild started and completed while the build read,
    #862 F6), so what the build read for it may straddle the refill, and
    this process has no live publication of it to serve in place (#862 §1
    Amendment F1, F1.3). The provider is readable and ready, so its owner
    builds once more under the keep plan (``providers``: the cut's covered
    providers and this one), where it is built cold and published with its
    actual values. Raised only by a first attempt, so the retry is
    bounded: a retry that straddles another rebuild serves the provider
    unavailable for one tick, as before."""

    def __init__(self, provider: str, providers=()) -> None:
        super().__init__(0.0, providers)
        self.args = (f"{provider} was rebuilt while the build read it",)
        self.provider = provider


class HandoffRefused(CutHandleExpired):
    """The §5.5 step-2 handoff committed the projector's tail, but its pin
    admission was refused, or its verification raised, after the writer
    flock was released (#862 §1 Amendment F2, F2.2, revision 5). The commit
    stands, so the projector's progress is kept, and the attempt opens no
    second cut: its owner builds once more under the keep plan of the
    build's ``providers`` (a live publication kept under its original
    stamps, a provider with none built cold once), exactly as after an
    expiry. Not an expiry, so it never moves the expiry cycle."""

    def __init__(self, providers=()) -> None:
        super().__init__(0.0, providers)
        self.args = ("the step-2 handoff committed but opened no cut",)


@dataclass(frozen=True)
class ProviderCut:
    provider: str
    generation: int
    applied_seq: int
    head_seq: int
    feed_epoch: str
    retraction_seq: int
    pricing_digest: str


@dataclass(frozen=True)
class Cut:
    """One matching cut: every requested provider's generation reflects its
    feed head. ``retraction_total`` is the source-deletion count the build
    stamps (§5.10, consumed by the ``.k<n>`` fragment)."""

    incarnation: "str | None"
    providers: "tuple[ProviderCut, ...]"

    def of(self, provider: str) -> "ProviderCut | None":
        for item in self.providers:
            if item.provider == provider:
                return item
        return None

    def covers(self, provider: str) -> bool:
        return self.of(provider) is not None

    @property
    def generations(self) -> "tuple[int, ...]":
        return tuple(item.generation for item in self.providers)

    @property
    def retraction_total(self) -> int:
        return sum(item.retraction_seq for item in self.providers)

    def only(self, provider: str) -> "Cut | None":
        """This cut restricted to ``provider`` (None when it does not cover
        it): what one provider's readers read."""
        item = self.of(provider)
        if item is None:
            return None
        if len(self.providers) == 1:
            return self
        return Cut(incarnation=self.incarnation, providers=(item,))

    def without(self, providers) -> "Cut | None":
        """This cut minus ``providers`` (None when nothing is left)."""
        kept = tuple(item for item in self.providers
                     if item.provider not in providers)
        if len(kept) == len(self.providers):
            return self
        return Cut(incarnation=self.incarnation, providers=kept) if kept \
            else None


def _conn_of(session) -> Any:
    return getattr(session, "conn", session)


def _feed_row(conn, provider: str) -> "tuple[str, int, int] | None":
    row = conn.execute(
        "SELECT feed_epoch, head_seq, retraction_seq FROM accounting_feed_state"
        " WHERE provider = ?", (provider,)).fetchone()
    return None if row is None else (row[0], int(row[1]), int(row[2]))


def capture_cut(session, providers: "Sequence[str]", *,
                each: bool = False, selection=None) -> "Cut | None":
    """The matching cut for ``providers`` in ``session``'s snapshot, or None.

    ``session`` is a #787 ``QuerySession`` (or, for the owner's capture, a
    cut handle and tests, a connection whose current transaction is the
    snapshot). None when the feed is disarmed, a provider is rebuilding or
    has no serving generation, or any generation's ``applied_seq`` differs
    from its feed head; never a partial cut.

    ``each``: decide every provider on its own (a build's cut, where each
    provider's consumers request only their own provider, ruling 3 of
    #862 I5): the cut covers exactly the providers whose generation matches
    its head in this one snapshot, and is None only when none does. A
    provider it omits is never read from projections (``build_cut``
    answers None for it), so it still never mixes states.

    Antigravity (#1144 S1 §6.12) is admitted only on a store that admits it
    (``accounting_admits_antigravity``); with ``selection`` (an
    ``_cctally_antigravity_ingest.Selection``) it is also withheld unless the
    §6.0 admission rule certifies that selection at the cut's head, in this
    same snapshot (a missing receipt, a newer selected population or a cut
    behind the receipt's feed head is stale)."""
    conn = _conn_of(session)
    owner = _owner()
    if not _db().accounting_feed_armed(conn):
        return None
    items = []
    for provider in dict.fromkeys(providers):
        if provider not in CUT_PROVIDERS:
            raise ValueError(f"unknown provider {provider!r}")
        if (provider == ANTIGRAVITY
                and not _db().accounting_admits_antigravity(conn)):
            generation = feed = None
        else:
            generation = owner.serving_generation(conn, provider)
            feed = _feed_row(conn, provider)
        if generation is None or feed is None:
            if each:
                continue
            return None
        epoch, head, retractions = feed
        if generation.applied_seq != head or generation.feed_epoch != epoch:
            if each:
                continue
            return None
        if provider == ANTIGRAVITY and selection is not None:
            import _cctally_antigravity_ingest as ingest
            if not ingest.admission(conn, selection,
                                    cut_head=generation.applied_seq).certified:
                if each:
                    continue
                return None
        items.append(ProviderCut(
            provider=provider, generation=generation.generation,
            applied_seq=generation.applied_seq, head_seq=head,
            feed_epoch=epoch, retraction_seq=retractions,
            pricing_digest=generation.pricing_digest))
    if not items:
        return None
    return Cut(incarnation=owner.store_incarnation(conn),
               providers=tuple(items))


def verify_cut(conn, cut: Cut) -> None:
    """Raise ``CutMoved`` unless ``conn``'s snapshot is still at ``cut``."""
    db = _db()
    if not db.accounting_feed_armed(conn):
        raise CutMoved("feed disarmed")
    if _owner().store_incarnation(conn) != cut.incarnation:
        raise CutMoved("store incarnation changed")
    for item in cut.providers:
        readiness = db.accounting_provider_readiness(conn, item.provider)
        if readiness is None or readiness[0] != "ready":
            raise CutMoved(f"{item.provider} is not ready")
        feed = _feed_row(conn, item.provider)
        if feed is None or feed[0] != item.feed_epoch \
                or feed[1] != item.head_seq:
            raise CutMoved(f"{item.provider} feed moved")
        row = conn.execute(
            "SELECT state, applied_seq FROM read_model_generations"
            " WHERE generation = ?", (item.generation,)).fetchone()
        if row is None or row[0] != "active" \
                or int(row[1]) != item.applied_seq:
            raise CutMoved(f"{item.provider} generation moved")


# ── the cut handle (#862 §5.5 amendment 5a) ─────────────────────────────────

#: The absolute ceiling of a cut handle's protected read phase, from its
#: pin (#862 §1 Amendment F1, F1.2): a read at or past it releases the
#: handle and raises ``CutHandleExpired``. Checked at every read boundary of
#: the handle (each statement through its connection, each projection read
#: scope), long readers' inner statements included; work after the release
#: cannot expire a completed capture. Well inside the generation lease
#: (``LEASE_SECONDS``, ten minutes renewed at five). It bounds checkpoint
#: delay; the 10 s full-size build P95 (R11) is an acceptance limit, not a
#: discard deadline.
PIN_CEILING_SECONDS = 60.0
#: The handle's purpose in ``QueryService.held_snapshot``.
HANDLE_PURPOSE = "read-model-cut"
#: The WAL size the last released handle of this process left (for the next
#: handle's checkpoint catch-up), None before the first.
_LAST_RELEASE_WAL: "list[int | None]" = [None]


def _wal_bytes() -> "int | None":
    """The size of cache.db's WAL now (None when it cannot be stat'ed)."""
    import _cctally_core
    try:
        return os.stat(f"{_cctally_core.CACHE_DB_PATH}-wal").st_size
    except OSError:
        return None


class _HandleView:
    """The cut handle's connection as a borrowed read unit: its reads share
    the handle's snapshot (each checks the pin ceiling first), its
    ``rollback``/``close`` leave the snapshot to the handle's release, and
    a ``row_factory`` it is given applies to its own cursors only (the
    connection is shared by every reader of the build)."""

    __slots__ = ("_conn", "_handle", "_row_factory", "_own_rows")

    def __init__(self, conn, handle: "CutHandle") -> None:
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_handle", handle)
        object.__setattr__(self, "_row_factory", None)
        object.__setattr__(self, "_own_rows", False)

    def __getattr__(self, name):
        if name == "row_factory" and self._own_rows:
            return self._row_factory
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        if name == "row_factory":
            object.__setattr__(self, "_row_factory", value)
            object.__setattr__(self, "_own_rows", True)
            return
        setattr(self._conn, name, value)

    def cursor(self, *args, **kwargs):
        self._handle.check()
        cur = self._conn.cursor(*args, **kwargs)
        if self._own_rows:
            cur.row_factory = self._row_factory
        return _HandleCursor(cur, self._handle)

    def _refuse(self, sql) -> None:
        refuse = getattr(self._conn, "_refuse_if_maintenance", None)
        if refuse is not None:
            refuse(sql)

    def execute(self, sql, *args, **kwargs):
        cur = self.cursor()
        self._refuse(sql)
        return cur.execute(sql, *args, **kwargs)

    def executemany(self, sql, *args, **kwargs):
        cur = self.cursor()
        self._refuse(sql)
        return cur.executemany(sql, *args, **kwargs)

    def rollback(self) -> None:
        pass

    def commit(self) -> None:
        pass

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


#: The rows one fetch boundary of a cut handle's cursor reads before the pin
#: ceiling is checked again (iteration reads in batches of this size).
_HANDLE_FETCH_ROWS = 256


class _HandleCursor:
    """A cut handle view's cursor (#862 §1 Amendment F1, F1.2): the pin
    ceiling is checked at every statement and fetch boundary (each
    ``fetchone``/``fetchmany``/``fetchall`` call, and every
    ``_HANDLE_FETCH_ROWS`` rows of an iteration), and inside a long
    statement the handle's progress callback interrupts SQLite once the
    ceiling passed; that interruption surfaces as ``CutHandleExpired``, the
    handle released, never as ``sqlite3.OperationalError``. Every other
    attribute is the underlying cursor's."""

    __slots__ = ("_cur", "_handle")

    def __init__(self, cur, handle: "CutHandle") -> None:
        object.__setattr__(self, "_cur", cur)
        object.__setattr__(self, "_handle", handle)

    def __getattr__(self, name):
        return getattr(self._cur, name)

    def __setattr__(self, name, value):
        setattr(self._cur, name, value)

    def _run(self, fn, *args, **kwargs):
        self._handle.check()
        try:
            return fn(*args, **kwargs)
        except sqlite3.OperationalError:
            # A statement the progress callback interrupted at the ceiling.
            self._handle.check()
            raise

    def execute(self, sql, *args, **kwargs):
        self._run(self._cur.execute, sql, *args, **kwargs)
        return self

    def executemany(self, sql, *args, **kwargs):
        self._run(self._cur.executemany, sql, *args, **kwargs)
        return self

    def fetchone(self):
        return self._run(self._cur.fetchone)

    def fetchmany(self, *args, **kwargs):
        return self._run(self._cur.fetchmany, *args, **kwargs)

    def fetchall(self):
        return self._run(self._cur.fetchall)

    def __iter__(self):
        while True:
            rows = self._run(self._cur.fetchmany, _HANDLE_FETCH_ROWS)
            if not rows:
                return
            yield from rows

    def __next__(self):
        row = self._run(self._cur.fetchone)
        if row is None:
            raise StopIteration
        return row


class CutHandle:
    """A build's cut handle: one held, read-only ``cache.db`` query session
    (``QueryService.held_snapshot``) whose snapshot every cache input that
    selects, stamps or authorizes reuse of the build's published values
    reads (§5.5 amendment 5a). ``cut`` is the matching cut read in that
    snapshot (None when no provider matches), ``servable`` the providers
    with a serving generation in it. ``file`` is the cache file the handle
    bound to. Released once (``release``), before installation, any output
    and any read of a provider ``cut`` does not cover; a read at or after
    ``deadline`` (``PIN_CEILING_SECONDS`` from the pin) releases it and
    raises ``CutHandleExpired``."""

    __slots__ = ("snapshot", "cut", "servable", "file", "deadline",
                 "wal_open_bytes", "wal_peak_bytes", "wal_release_bytes",
                 "catchup_bytes", "held_ns", "expired", "_view",
                 "verifying", "_after_release")

    def __init__(self, snapshot, cut, servable, *,
                 opened_at: "float | None" = None) -> None:
        self.snapshot = snapshot
        self.cut = cut
        self.servable = frozenset(servable)
        self.file = getattr(snapshot, "file", None)
        # The ceiling counts from the pin (``opened_at``), not from the
        # verification that follows it.
        self.deadline = (time.monotonic() if opened_at is None
                         else opened_at) + PIN_CEILING_SECONDS
        self.wal_open_bytes = _wal_bytes()
        self.wal_peak_bytes = self.wal_open_bytes
        self.wal_release_bytes: "int | None" = None
        # Checkpoint catch-up across consecutive builds under writes: how
        # far the WAL shrank between the previous handle's release and this
        # open (0 when it did not; None when either size is unknown).
        previous = _LAST_RELEASE_WAL[0]
        self.catchup_bytes = (
            None if previous is None or self.wal_open_bytes is None
            else max(0, previous - self.wal_open_bytes))
        self.held_ns: "int | None" = None
        self.expired = False
        #: The providers a verification still in progress was asked for
        #: (``verify_cut_handle``): an expiry before ``cut`` is set names
        #: them.
        self.verifying: "tuple[str, ...]" = ()
        self._after_release: "list[Callable[[], None]]" = []
        self._view: "_HandleView | None" = _HandleView(snapshot.conn, self)
        # The ceiling inside a long statement: SQLite's one progress-handler
        # slot carries the CPU pacer's checkpoint and this handle's ceiling
        # check as one callback (the pacer's behaviour unchanged), which
        # interrupts the statement once the ceiling passed; the view's
        # cursor turns that into ``CutHandleExpired``.
        setter = getattr(snapshot.conn, "set_progress_handler", None)
        if setter is not None:
            import _lib_cpu_pacer
            setter(_lib_cpu_pacer.combined_progress_handler(
                self._past_ceiling), _lib_cpu_pacer.PROGRESS_HANDLER_STEPS)

    def _past_ceiling(self) -> bool:
        """Whether a statement still reading in the open handle has reached
        its pin ceiling (the progress callback's stop test)."""
        return self.held_ns is None and time.monotonic() >= self.deadline

    @property
    def conn(self):
        return self.snapshot.conn

    @property
    def view(self) -> "_HandleView":
        """The connection its readers share. The handle and its view name
        each other, so the handle keeps it only until ``release`` (#1104: a
        collection during the build would freeze the cycle for good). One
        asked for later refuses every read, as the kept one would."""
        if self._view is not None:
            return self._view
        return _HandleView(self.snapshot.conn, self)

    @property
    def released(self) -> bool:
        return self.held_ns is not None

    def check(self) -> None:
        """Raise ``CutHandleExpired`` (after releasing) once the pin
        ceiling passed; ``HeldSnapshotViolation`` after the release."""
        if self.held_ns is not None:
            raise HeldSnapshotViolation(
                "cut-handle read", "after the handle was released")
        if time.monotonic() >= self.deadline:
            self.expired = True
            held_ns = self.release()
            _owner()._diagnostic(
                "read-model-capture", "pin-ceiling",
                detail=f"held_ms={held_ns / 1e6:.3f}")
            raise CutHandleExpired(
                held_ns / 1e9,
                self.verifying if self.cut is None
                else tuple(item.provider for item in self.cut.providers))

    def release(self) -> int:
        """End the handle (idempotent); returns its hold in
        nanoseconds."""
        if self.held_ns is not None:
            return self.held_ns
        wal = _wal_bytes()
        self.wal_release_bytes = wal
        _LAST_RELEASE_WAL[0] = wal
        if wal is not None and (self.wal_peak_bytes is None
                                or wal > self.wal_peak_bytes):
            self.wal_peak_bytes = wal
        self._view = None
        self.held_ns = self.snapshot.release()
        work, self._after_release = self._after_release, []
        for fn in work:
            try:
                fn()
            except Exception:  # noqa: BLE001 - deferred maintenance only
                pass
        return self.held_ns

    def after_release(self, fn: "Callable[[], None]") -> None:
        """Run ``fn`` once this handle has been released, with its snapshot
        no longer pinning the WAL (#862 §1 F2.2: the checkpoint the step-2
        handoff's commit made due). Best-effort: an exception is dropped."""
        if self.held_ns is not None:
            try:
                fn()
            except Exception:  # noqa: BLE001 - deferred maintenance only
                pass
            return
        self._after_release.append(fn)


#: When each pinned snapshot was pinned, on this module's monotonic clock
#: (the one a handle's ``deadline`` and its checks read): a cut handle's
#: ceiling counts from its pin, not from the verification that follows it
#: (#862 §1 F2.3, revision 5).
_PINNED_AT: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def pin_cut_snapshot(*, admit_by: "float | None" = None):
    """Admit and pin a cut handle's snapshot (``QueryService.held_snapshot``
    under the interactive read budget; its own readiness reads pin it), or
    None when the store refuses the session, the refusal's typed reason
    recorded. ``admit_by``: the step-2 handoff's remaining D4 time, as an
    absolute ``time.monotonic()`` deadline over the admission. No cut,
    generation or feed read runs here (``verify_cut_handle`` does, after
    the step-2 handoff released the writer flock)."""
    import _cctally_store_access
    try:
        # The pin is stamped on this module's clock (the one a handle's
        # ``deadline`` and its checks read) just before the session's first
        # read after ``BEGIN``, inside ``held_snapshot()`` (#862 §1 F2.3,
        # FIX12): the readiness read already pins the WAL.
        snapshot = _cctally_store_access.QueryService.held_snapshot(
            "cache", purpose=HANDLE_PURPOSE, policy="interactive",
            admit_by=admit_by, clock=lambda: time.monotonic())
    except Exception as exc:  # noqa: BLE001 — a refused store reads cold
        _owner()._diagnostic("read-model-capture", "handle-refused",
                             detail=f"reason={getattr(exc, 'reason', '')}",
                             exc=exc)
        return None
    pinned_at = getattr(snapshot, "pinned_at", None)
    try:
        _PINNED_AT[snapshot] = (time.monotonic() if pinned_at is None
                                else pinned_at)
    except TypeError:  # a snapshot that cannot be weakly referenced
        pass
    return snapshot


def verify_cut_handle(snapshot, providers: "Sequence[str]",
                      ) -> "CutHandle | None":
    """The cut handle over a pinned ``snapshot`` (``pin_cut_snapshot``):
    verify WAL mode and read the cut of the whole provider set in that
    snapshot (``capture_cut``, each provider on its own), or None (the
    snapshot released) when ``cache.db`` is not in WAL mode (a
    rollback-journal reader would block writers). Every handle pins under
    the one ``PIN_CEILING_SECONDS`` (#862 §1 Amendment F1, F1.2), a first
    publication included, counted from the pin's acquisition
    (``pin_cut_snapshot``; #862 §1 F2.3, revision 5), so a slow
    verification spends the handle's lifetime. The handle is constructed
    inside the cleanup guard (F2.2): a construction that raises releases
    the snapshot."""
    if snapshot is None:
        return None
    try:
        opened_at = _PINNED_AT.pop(snapshot, None)
    except TypeError:
        opened_at = None
    if opened_at is None:
        opened_at = time.monotonic()
    handle = None
    try:
        # The handle is built first, so every verification read runs through
        # its view under the pin's ceiling (#862 §1 F2.3, FIX12): checked at
        # each statement and fetch boundary and inside a long statement. An
        # expiry here names every provider the build asked for, since none
        # is verified yet: the build decides each on its own (F1.3).
        handle = CutHandle(snapshot, None, (), opened_at=opened_at)
        handle.verifying = tuple(dict.fromkeys(providers))
        view = handle.view
        mode = view.execute("PRAGMA journal_mode").fetchone()
        if mode is None or str(mode[0]).lower() != "wal":
            handle.release()
            _owner()._diagnostic("read-model-capture", "handle-not-wal")
            return None
        cut = capture_cut(view, providers, each=True)
        servable = {p for p in dict.fromkeys(providers)
                    if _owner().serving_generation(view, p) is not None}
        handle.check()
        handle.cut = cut
        handle.servable = frozenset(servable)
        handle.verifying = ()
        return handle
    except BaseException:
        if handle is not None:
            handle.release()
        else:
            snapshot.release()
        raise


def open_cut_handle(providers: "Sequence[str]") -> "CutHandle | None":
    """Open a build's cut handle and read its cut in it (``capture_cut``,
    each provider on its own), or None when the store refuses the session
    or ``cache.db`` is not in WAL mode (a rollback-journal reader would
    block writers). The snapshot pins at its open (``pin_cut_snapshot``);
    the cut is then verified in it (``verify_cut_handle``)."""
    return verify_cut_handle(pin_cut_snapshot(), providers)


_READING: "contextvars.ContextVar[tuple[Cut, Any] | None]" = \
    contextvars.ContextVar("cctally_read_model_reading", default=None)
#: A request route's cut and the query connection whose snapshot it was
#: read in (``route_cut``), or None.
_ROUTE: "contextvars.ContextVar[tuple[Cut, Any] | None]" = \
    contextvars.ContextVar("cctally_read_model_route", default=None)


def _within(cut: Cut, build: Cut) -> bool:
    """Whether every provider of ``cut`` is the build's own cut of it."""
    return cut.incarnation == build.incarnation and all(
        build.of(item.provider) == item for item in cut.providers)


@contextlib.contextmanager
def reading(cut: Cut, conn=None):
    """One read scope for ``cut``: the connection every reader in the block
    uses.

    Inside a held build a cut the build installed is read in the build's
    cut handle, whatever connection the caller passes (the cut was read in
    that snapshot and nothing can move inside it); with the handle not open
    the read raises ``HeldSnapshotViolation``, and past its pin ceiling
    ``CutHandleExpired``. Otherwise it reuses an enclosing scope of the
    same cut, or verifies ``conn`` (a route's own capture session, tests,
    the owner's capture transaction), or opens one short #787 query session
    on ``cache.db`` and verifies it there."""
    holder = _BUILD_CUT.get()
    if holder is not None and holder.held and holder.cut is not None \
            and _within(cut, holder.cut):
        handle = holder.handle
        if handle is None or handle.released:
            raise HeldSnapshotViolation(
                f"{cut.providers[0].provider} projection read",
                "after the cut handle was released" if holder.released
                else "outside the cut handle")
        handle.check()
        token = _READING.set((cut, handle.view))
        try:
            yield handle.view
        finally:
            _READING.reset(token)
        return
    route = _ROUTE.get()
    if route is not None and conn is None and _within(cut, route[0]):
        # A request route's own snapshot (``route_cut``): the cut was read
        # in it and nothing can move inside it.
        token = _READING.set((cut, route[1]))
        try:
            yield route[1]
        finally:
            _READING.reset(token)
        return
    active = _READING.get()
    if active is not None and active[0] == cut and conn is None:
        yield active[1]
        return
    if conn is not None:
        verify_cut(conn, cut)
        token = _READING.set((cut, conn))
        try:
            yield conn
        finally:
            _READING.reset(token)
        return
    import _cctally_store_access
    with _cctally_store_access.QueryService.session("cache") as session:
        verify_cut(session.conn, cut)
        token = _READING.set((cut, session.conn))
        try:
            yield session.conn
        finally:
            _READING.reset(token)


# ── the build's cut (set by the owner phase of a build) ─────────────────────

class _BuildCut:
    """The cut one build reads; for a held build, its cut handle and
    whether the handle was released. ``opened``: the handle the build's
    owner phase opened, even one released at once because its cut covered
    nothing (what it found decides which providers are kept)."""

    __slots__ = ("cut", "held", "handle", "released", "opened")

    def __init__(self, cut: "Cut | None", handle: "CutHandle | None" = None,
                 opened: "CutHandle | None" = None) -> None:
        self.cut = cut
        self.held = handle is not None
        self.handle = handle
        self.released = False
        self.opened = opened if opened is not None else handle


_BUILD_CUT: "contextvars.ContextVar[_BuildCut | None]" = \
    contextvars.ContextVar("cctally_read_model_build_cut", default=None)

#: ``read_through``'s answer when the build has no usable cut.
MISS = object()


def build_cut(provider: "str | None" = None) -> "Cut | None":
    """The cut the current build reads (None outside a projecting build or
    when it does not cover ``provider``). Without ``provider``: the whole
    cut."""
    holder = _BUILD_CUT.get()
    if holder is None or holder.cut is None:
        return None
    if provider is not None and not holder.cut.covers(provider):
        return None
    return holder.cut


def build_handle() -> "CutHandle | None":
    """The current build's cut handle while it is open, else None."""
    holder = _BUILD_CUT.get()
    if holder is None or holder.handle is None or holder.handle.released:
        return None
    return holder.handle


def opened_handle() -> "CutHandle | None":
    """The cut handle the current build's owner phase opened (open, or
    already released), else None."""
    holder = _BUILD_CUT.get()
    return None if holder is None else holder.opened


def held_build() -> bool:
    """Whether the current build reads through a cut handle (open or
    already released)."""
    holder = _BUILD_CUT.get()
    return holder is not None and holder.held


def held_connection():
    """The open cut handle's connection as a borrowed read unit (its
    ``rollback`` and ``close`` leave the snapshot to the handle's release),
    or None when this build holds none."""
    handle = build_handle()
    return None if handle is None else handle.view


def require_handle(what: str) -> None:
    """A held build's stamp read (``what``) must read in its open cut
    handle: raise ``HeldSnapshotViolation`` when the build holds one that is
    not open (released, or a read before it opened)."""
    holder = _BUILD_CUT.get()
    if holder is None or not holder.held:
        return
    if holder.handle is None or holder.handle.released:
        raise HeldSnapshotViolation(
            what, "after the cut handle was released" if holder.released
            else "outside the cut handle")
    holder.handle.check()


def forbid_owner_step(what: str) -> None:
    """Raise ``HeldSnapshotViolation`` when an owner-only (``process``)
    step runs while this build's cut handle is open (§5.5 amendment 5a,
    *Interval*)."""
    if build_handle() is not None:
        raise HeldSnapshotViolation(what, "inside the open cut handle")


def read_through(provider: str, fn) -> Any:
    """``fn(cut)`` over the build's cut for ``provider``, or ``MISS``.

    ``fn`` receives the cut restricted to ``provider`` (``Cut.only``).
    ``MISS`` when the build has no matching cut for ``provider``: the
    consumer then takes its cold path for this value. In a held build every
    reader reads in its cut handle (``reading``), where nothing can move;
    a cut installed without a handle (``using_cut``: tests, an externally
    captured cut) is re-verified per read and a moved one answers
    ``MISS``."""
    cut = build_cut(provider)
    if cut is None:
        return MISS
    try:
        return fn(cut.only(provider))
    except CutMoved:
        if held_build():
            raise
        return MISS


@contextlib.contextmanager
def using_cut(cut: "Cut | None"):
    """Install ``cut`` as the build's cut for the block (``None``: a build
    with no matching cut, the cold builder), without a handle: its readers
    verify the cut per read. ``holding_cut`` is the held form."""
    token = install_build_cut(cut)
    try:
        yield cut
    finally:
        uninstall_build_cut(token)


@contextlib.contextmanager
def holding_cut(providers: "Sequence[str]" = DEFAULT_PROVIDERS):
    """Open a cut handle for ``providers``, install its cut held for the
    block and release it on exit, as a build does; yields the handle (None
    when none could be opened)."""
    handle = open_cut_handle(providers)
    token = install_build_cut(None if handle is None else handle.cut,
                              handle=handle)
    try:
        yield handle
    finally:
        uninstall_build_cut(token)


@contextlib.contextmanager
def route_cut(providers: "Sequence[str]" = DEFAULT_PROVIDERS, *, conn=None):
    """A request route's matching cut for the block (§5.8): captured, each
    provider on its own, in one #787 query session on ``cache.db`` (or in
    ``conn``, a query session the route already holds for its read unit),
    and installed so every projection reader of the route reads that one
    snapshot, bounded by the route's own scope. Yields the cut, or None
    when no provider matches (the route then reads its own scope cold).

    The route acquires no projector authority, writes nothing and holds no
    cut handle (§5.5 amendment 5a, *Callers*): its session is the route's
    read unit under ``_ROUTE_CEILINGS``. Process state a build owns (the
    cold caches a projected build retires, provenance a build consumes) is
    left to the build (``in_route``)."""
    if conn is None:
        import _cctally_store_access
        stack = contextlib.ExitStack()
        try:
            session = stack.enter_context(
                _cctally_store_access.QueryService.session("cache"))
        except Exception:  # noqa: BLE001 — the route's own path decides
            stack.close()
            yield None
            return
        with stack:
            with route_cut(providers, conn=session.conn) as cut:
                yield cut
        return
    try:
        cut = capture_cut(conn, providers, each=True)
    except sqlite3.Error:
        cut = None
    token = install_build_cut(cut)
    route = _ROUTE.set(None if cut is None else (cut, conn))
    try:
        yield cut
    finally:
        _ROUTE.reset(route)
        uninstall_build_cut(token)


def in_route() -> bool:
    """Whether the current cut is a request route's (``route_cut``), not a
    build's: process state a build owns must not be changed from it."""
    return _ROUTE.get() is not None


def install_build_cut(cut: "Cut | None", *,
                      handle: "CutHandle | None" = None,
                      opened: "CutHandle | None" = None):
    """Install ``cut`` for the rest of the caller's build; returns the token
    ``uninstall_build_cut`` takes (for a body too long to re-indent).
    ``handle``: the build's open cut handle, which every reader of ``cut``
    reads in until ``release_build_handle``; ``opened``: a handle the owner
    phase opened and already released (``opened_handle``).

    A build publishes exact money (spec §4.2 item 1, §5.3a) whether or not
    it captured a cut: the cold builder rounds the same nodes the projection
    path does, so both publish the same bytes (`_lib_exact_sum.exact_money`)."""
    import _lib_exact_sum
    return (_BUILD_CUT.set(_BuildCut(cut, handle, opened)),
            _lib_exact_sum.set_exact_money(True))


def release_build_handle() -> "CutHandle | None":
    """End the build's cut handle (the last read that selects, stamps or
    authorizes reuse returned; installation and output follow); returns
    the released handle, or None when none was open. Later projection and
    stamp reads of the build raise ``HeldSnapshotViolation``."""
    holder = _BUILD_CUT.get()
    if holder is None or holder.handle is None or holder.released:
        return None
    holder.released = True
    holder.handle.release()
    return holder.handle


def uninstall_build_cut(token) -> None:
    """Reset the build's cut; a handle still open (a build that raised
    before its release point) is released first."""
    import _lib_exact_sum
    cut_token, money_token = token
    try:
        release_build_handle()
    finally:
        _lib_exact_sum.reset_exact_money(money_token)
        _BUILD_CUT.reset(cut_token)


# ── windows ─────────────────────────────────────────────────────────────────

class Window(NamedTuple):
    """An interval of instants with explicit endpoint inclusion.

    ``text`` is the cold reader's text predicate ``(lo, hi)`` on
    ``timestamp_utc``, inclusive at both ends unless ``text_hi_open``
    (``None``: the exact instant alone, as the shared range contract
    decides)."""

    start_us: int
    end_us: int
    start_incl: bool
    end_incl: bool
    text: "tuple[str, str] | None" = None
    text_hi_open: bool = False

    @classmethod
    def closed_text(cls, start: dt.datetime, end: dt.datetime) -> "Window":
        """``[start, end]`` exactly as ``iter_entries`` and the session reader
        select it: ``timestamp_utc >= start.isoformat() AND <= end...``."""
        return cls(to_us(start), to_us(end), True, True, (
            start.astimezone(dt.timezone.utc).isoformat(),
            end.astimezone(dt.timezone.utc).isoformat()))

    @classmethod
    def half_open(cls, start: dt.datetime, end: dt.datetime) -> "Window":
        """``[start, end)`` on the parsed instant (the shared range
        contract, ``iter_shared_range_entries``)."""
        return cls(to_us(start), to_us(end), True, False, None)

    @classmethod
    def half_open_text(cls, start: dt.datetime, end: dt.datetime,
                       ) -> "Window":
        """``[start, end)`` exactly as the calibration's week read selects
        it (``_week_entry_records``): ``timestamp_utc >= start.isoformat()
        AND < end.isoformat()`` and the parsed instant in ``[start, end)``.
        Only UTC bounds: with another offset the text predicate disagrees
        with the instant inside complete slots, which no projection can
        reproduce, so the caller keeps its cold read."""
        for bound in (start, end):
            if bound.utcoffset() != dt.timedelta(0):
                raise ValueError("half_open_text needs UTC bounds")
        return cls(to_us(start), to_us(end), True, False,
                   (start.isoformat(), end.isoformat()), True)

    @classmethod
    def closed(cls, start: dt.datetime, end: dt.datetime) -> "Window":
        """``[start, end]`` on the parsed instant."""
        return cls(to_us(start), to_us(end), True, True, None)

    def plan(self) -> rm.WindowPlan:
        return rm.decompose_window(self.start_us, self.end_us,
                                   start_incl=self.start_incl,
                                   end_incl=self.end_incl)

    def admits_text(self, text: Any) -> bool:
        if self.text is None:
            return True
        value = str(text)
        if self.text_hi_open:
            return self.text[0] <= value < self.text[1]
        return self.text[0] <= value <= self.text[1]


# ── accumulation ────────────────────────────────────────────────────────────

@dataclass
class _Acc:
    count: int = 0
    tokens: "dict[str, int]" = field(default_factory=dict)
    money: "dict[str, ExactSum]" = field(default_factory=dict)
    first: "tuple[int, int] | None" = None
    last: "tuple[int, int] | None" = None

    def add(self, count: int, tokens: Mapping[str, int],
            money: Mapping[str, ExactSum], first, last) -> None:
        self.count += count
        for lane, value in tokens.items():
            self.tokens[lane] = self.tokens.get(lane, 0) + int(value)
        for lane, value in money.items():
            self.money[lane] = self.money.get(lane, ExactSum()) + value
        if first is not None:
            self.first = first if self.first is None else min(self.first,
                                                              first)
        if last is not None:
            self.last = last if self.last is None else max(self.last, last)

    def add_measures(self, m: rm.Measures) -> None:
        self.add(m.count, m.tokens, m.money, m.first, m.last)

    def freeze(self) -> "Totals":
        return Totals(count=self.count, tokens=dict(self.tokens),
                      money=dict(self.money), first=self.first,
                      last=self.last)


@dataclass(frozen=True)
class Totals:
    """Exact measures of one node: entry count, integer token lanes, exact
    money lanes and the ``(ts_us, id)`` first/last witnesses."""

    count: int = 0
    tokens: "Mapping[str, int]" = field(default_factory=dict)
    money: "Mapping[str, ExactSum]" = field(default_factory=dict)
    first: "tuple[int, int] | None" = None
    last: "tuple[int, int] | None" = None

    def exact(self, lane: str = "auto") -> ExactSum:
        return self.money.get(lane, ExactSum())

    def cost(self, lane: str = "auto", semantics: str = "ieee") -> float:
        """The node's money rounded once (``semantics`` per §5.3)."""
        return self.exact(lane).value(semantics)

    def token(self, lane: str) -> int:
        return int(self.tokens.get(lane, 0))

    @property
    def total_tokens(self) -> int:
        """#104: input + output + cache create + cache read."""
        return (self.token("input") + self.token("output")
                + self.token("cache_create") + self.token("cache_read"))


@dataclass(frozen=True)
class WindowTotals:
    """A window's totals and, when requested, its per-model totals (in the
    models' first-seen ``(ts_us, id)`` order)."""

    totals: Totals
    models: "tuple[tuple[str, Totals], ...]" = ()

    def __getattr__(self, name):
        return getattr(self.totals, name)


def _row_totals(row: Sequence[Any], offset: int = 0) -> "tuple":
    n = int(row[offset])
    first = (int(row[offset + 1]), int(row[offset + 2]))
    last = (int(row[offset + 3]), int(row[offset + 4]))
    tokens = {lane: _load_token(row[offset + 5 + i])
              for i, lane in enumerate(CLAUDE_TOKEN_COLUMNS)}
    money = rm.decode_lanes(row[offset + 5 + len(CLAUDE_TOKEN_COLUMNS)])
    return n, tokens, money, first, last


class _Grouped:
    """Per-key accumulators that remember each key's first witness."""

    def __init__(self) -> None:
        self.total = _Acc()
        self.by_key: "dict[str, _Acc]" = {}

    def add(self, key: "str | None", n, tokens, money, first, last) -> None:
        self.total.add(n, tokens, money, first, last)
        if key is not None:
            self.by_key.setdefault(key, _Acc()).add(n, tokens, money, first,
                                                    last)

    def freeze(self, by_key: bool) -> WindowTotals:
        models: "tuple[tuple[str, Totals], ...]" = ()
        if by_key:
            ordered = sorted(
                self.by_key.items(),
                key=lambda kv: (kv[1].first or (0, 0), kv[0]))
            models = tuple((k, acc.freeze()) for k, acc in ordered)
        return WindowTotals(self.total.freeze(), models)

    def snapshot(self) -> "tuple[Totals, tuple[tuple[Any, Totals], ...]]":
        """An immutable copy of the accumulated state (the closed-window
        memo's value): exact, so ``absorb`` of disjoint parts' snapshots
        equals one pass over their union."""
        return (self.total.freeze(),
                tuple((k, acc.freeze()) for k, acc in self.by_key.items()))

    def absorb(self, snap) -> None:
        total, by_key = snap
        self.total.add(total.count, total.tokens, total.money, total.first,
                       total.last)
        for key, node in by_key:
            self.by_key.setdefault(key, _Acc()).add(
                node.count, node.tokens, node.money, node.first, node.last)


# ── the closed-window memo (§5.4 *Closed-window memo*, §5.11) ───────────────
#
# A window piece that ends before the current UTC day is closed: its bounds
# no longer move, and its value changes only when a projected event touches
# one of its UTC days. The projector records the feed sequence of every such
# event per ``account_day`` scope (``read_model_scope_revisions``), so the
# maximum ``last_seq`` over the piece's days, read at the reader's cut,
# certifies its value. A piece that reaches into the current day is split at
# that day's UTC midnight (a slot boundary, so the split creates no edge):
# the closed part is memoized, the open part is read as before. Exact sums
# are associative, so the parts' union equals one pass byte for byte.
#
# One LRU per process: 32 MiB, 512 entries, 256 KiB per result, admitted by
# an estimate of the result's encoded size plus container overhead before
# insertion (§5.11). A miss recomputes from the projections (bounded by the
# piece), so churn never becomes a whole-population rebuild (R15).

DAY_US = 86_400 * 1_000_000
CLOSED_WINDOW_MAX_BYTES = 32 * 1024 * 1024
CLOSED_WINDOW_MAX_ENTRIES = 512
CLOSED_WINDOW_MAX_RESULT_BYTES = 256 * 1024
#: Only days this recent are certified (the monthly panel reaches back to
#: the first retained month); an older closed piece is read, not memoized, so
#: the certificate read is at most one revision row per account and day of
#: this horizon, never a read of entries.
CLOSED_WINDOW_HORIZON_DAYS = 3650
#: Container overhead charged per node and per lane (Python objects around
#: the encoded bytes).
_NODE_OVERHEAD_BYTES = 256
_LANE_OVERHEAD_BYTES = 160


def _closed_before_day() -> int:
    """The first UTC day (days since the epoch) no memoized piece may cover:
    the current day by the wall clock. A hook for tests."""
    return int(time.time() // 86_400)


class _ClosedWindowLRU:
    """A bounded LRU of closed-window results, charged on admission."""

    def __init__(self, *, max_bytes: int = CLOSED_WINDOW_MAX_BYTES,
                 max_entries: int = CLOSED_WINDOW_MAX_ENTRIES,
                 max_result_bytes: int = CLOSED_WINDOW_MAX_RESULT_BYTES):
        import collections
        self.max_bytes = int(max_bytes)
        self.max_entries = int(max_entries)
        self.max_result_bytes = int(max_result_bytes)
        self._lock = threading.Lock()
        self._entries: "collections.OrderedDict[Any, tuple[Any, int]]" = (
            collections.OrderedDict())
        self._bytes = 0
        self._counters = {"hits": 0, "misses": 0, "admissions": 0,
                          "rejections": 0, "evictions": 0}

    def get(self, key: Any) -> Any:
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                self._counters["misses"] += 1
                return None
            self._entries.move_to_end(key)
            self._counters["hits"] += 1
            return item[0]

    def put(self, key: Any, value: Any, size: int) -> bool:
        """Admit ``value`` charged ``size`` bytes, evicting least recently
        used entries to stay within both bounds; a result over the per-result
        bound is never admitted."""
        size = int(size)
        with self._lock:
            if size > self.max_result_bytes or size > self.max_bytes:
                self._counters["rejections"] += 1
                return False
            old = self._entries.pop(key, None)
            if old is not None:
                self._bytes -= old[1]
            while self._entries and (
                    len(self._entries) >= self.max_entries
                    or self._bytes + size > self.max_bytes):
                _k, (_v, freed) = self._entries.popitem(last=False)
                self._bytes -= freed
                self._counters["evictions"] += 1
            self._entries[key] = (value, size)
            self._bytes += size
            self._counters["admissions"] += 1
            return True

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0

    def stats(self) -> "dict[str, int]":
        with self._lock:
            return {"entries": len(self._entries), "bytes": self._bytes,
                    "maxEntries": self.max_entries,
                    "maxBytes": self.max_bytes,
                    "maxResultBytes": self.max_result_bytes,
                    **self._counters}


_CLOSED_WINDOWS = _ClosedWindowLRU()
#: ``(cut identity, lo_day, hi_day) -> (days, suffix max)``: the day
#: revisions one cut certifies with, read once per cut.
_DAY_REVISIONS: "dict[tuple, tuple[list[int], list[int]] | None]" = {}
_DAY_REVISIONS_LOCK = threading.Lock()


def closed_window_stats() -> "dict[str, int]":
    """The memo's counters (debug)."""
    return _CLOSED_WINDOWS.stats()


def reset_closed_windows() -> None:
    """Drop every memoized closed window (tests; a store replacement)."""
    _CLOSED_WINDOWS.clear()
    with _DAY_REVISIONS_LOCK:
        _DAY_REVISIONS.clear()


def _snapshot_bytes(snap) -> int:
    total, by_key = snap
    size = 0
    for node in (total, *(n for _k, n in by_key)):
        size += _NODE_OVERHEAD_BYTES + 16 * len(node.tokens)
        size += len(rm.encode_lanes(node.money)) if node.money else 0
        size += _LANE_OVERHEAD_BYTES * len(node.money)
    for key, _n in by_key:
        size += len(str(key))
    return size


def _day_revisions(c, cut: Cut, pc: ProviderCut, lo_day: int, hi_day: int,
                   ) -> "tuple[list[int], list[int]] | None":
    """``(days, suffix)``: the UTC days in ``[lo_day, hi_day]`` with a
    projected event visible at the cut (any account) and, per position, the
    maximum ``last_seq`` from that day through ``hi_day``. ``None`` when the
    days cannot be ranged by their key text."""
    if len(str(lo_day)) != len(str(hi_day)) or lo_day < 0:
        return None
    ident = (cut.incarnation, pc.provider, pc.generation, pc.applied_seq,
             pc.feed_epoch, lo_day, hi_day)
    with _DAY_REVISIONS_LOCK:
        if ident in _DAY_REVISIONS:
            return _DAY_REVISIONS[ident]
    sep = "\x1f"
    prefix = f"{pc.provider}{sep}"
    by_day: "dict[int, int]" = {}
    after = prefix
    while True:
        # Every account with an account_day revision, one seek each (the
        # revision table, not the rollup: an account whose last entry was
        # deleted keeps its revision).
        row = c.execute(
            "SELECT MIN(scope_key) FROM read_model_scope_revisions"
            " WHERE generation = ? AND scope_kind = 'account_day'"
            " AND scope_key > ? AND scope_key < ?",
            (pc.generation, after, f"{pc.provider}\x20")).fetchone()
        if row is None or row[0] is None:
            break
        account = row[0][len(prefix):].rsplit(sep, 1)[0]
        base = f"{prefix}{account}{sep}"
        for key, seq in c.execute(
                "SELECT scope_key, last_seq FROM read_model_scope_revisions"
                " WHERE generation = ? AND scope_kind = 'account_day'"
                " AND scope_key >= ? AND scope_key <= ?" + _VISIBLE,
                (pc.generation, f"{base}{lo_day}", f"{base}{hi_day}",
                 pc.applied_seq, pc.applied_seq)):
            tail = key[len(base):]
            if not tail.isdigit():
                continue
            day = int(tail)
            if lo_day <= day <= hi_day:
                by_day[day] = max(by_day.get(day, 0), int(seq))
        # Past every key of this account (U+10FFFF sorts after any text).
        nxt = f"{base}\U0010ffff"
        if nxt <= after:
            return None
        after = nxt
    days = sorted(by_day)
    suffix = [0] * len(days)
    running = 0
    for i in range(len(days) - 1, -1, -1):
        running = max(running, by_day[days[i]])
        suffix[i] = running
    value = (days, suffix)
    with _DAY_REVISIONS_LOCK:
        if len(_DAY_REVISIONS) >= 8:
            _DAY_REVISIONS.clear()
        _DAY_REVISIONS[ident] = value
    return value


def _closed_parts(window: Window) -> "list[tuple[Window, bool]]":
    """``window`` as ``(part, closed)`` pieces: whole when it ends before
    the current UTC day, split at that day's midnight when it reaches into
    it, else open."""
    today_us = _closed_before_day() * DAY_US
    if window.end_us < today_us or (window.end_us == today_us
                                    and not window.end_incl):
        return [(window, True)]
    if window.start_us < today_us:
        return [(window._replace(end_us=today_us, end_incl=False), True),
                (window._replace(start_us=today_us, start_incl=True), False)]
    return [(window, False)]


def _closed_certificate(c, cut: Cut, pc: ProviderCut, part: Window,
                        ) -> "int | None":
    """The maximum projected sequence over ``part``'s UTC days (through the
    day before today), or ``None`` when ``part`` is not certifiable."""
    today = _closed_before_day()
    lo_day = today - CLOSED_WINDOW_HORIZON_DAYS
    first = part.start_us // DAY_US
    if first < lo_day:
        return None
    revisions = _day_revisions(c, cut, pc, lo_day, today - 1)
    if revisions is None:
        return None
    days, suffix = revisions
    i = bisect.bisect_left(days, first)
    return suffix[i] if i < len(days) else 0


#: A text bound farther than this from every edge of a part decides no row
#: of it: the text predicate is read only for edge rows (``_edge_entries``),
#: and a stored spelling's text differs from its UTC instant's by less than
#: a day (an offset of at most 14 hours), so a row two days from a bound
#: compares with it in instant order.
_TEXT_REACH_US = 2 * DAY_US


def _text_key(part: Window) -> "tuple | None":
    """The part of ``part``'s text predicate that can decide one of its
    rows: each bound, or ``None`` for a bound no edge reaches. The bounds
    are the caller's whole range (``hi`` is often ``now``), so keying the
    raw text would make every closed piece of a moving range a new key."""
    if part.text is None:
        return None
    lo_text, hi_text = part.text
    edges = part.plan().edges
    lo_us, hi_us = rm.try_parse_ts_us(lo_text), rm.try_parse_ts_us(hi_text)
    lo_key = lo_text
    if lo_us is not None and all(e.lo_us >= lo_us + _TEXT_REACH_US
                                 for e in edges):
        lo_key = None
    hi_key = hi_text
    if hi_us is not None and all(e.hi_us + _TEXT_REACH_US <= hi_us
                                 for e in edges):
        hi_key = None
    return (lo_key, hi_key, part.text_hi_open)


def _closed_key(cut: Cut, pc: ProviderCut, part: Window, certificate: int,
                spec: tuple) -> tuple:
    return (cut.incarnation, pc.provider, pc.generation, pc.feed_epoch,
            pc.pricing_digest, rm.KERNEL_VERSION, id(_pricing()),
            part.start_us, part.end_us, part.start_incl, part.end_incl,
            _text_key(part), spec, certificate)


# ── base-row edges ──────────────────────────────────────────────────────────

def _account_values(account: "str | None") -> "tuple[str, ...] | None":
    if account is None:
        return None
    import _lib_accounts
    if account == _lib_accounts.UNATTRIBUTED:
        return (rm.UNKNOWN, _lib_accounts.UNATTRIBUTED)
    return (str(account),)


def _account_sql(account: "str | None", column: str = "account_key",
                 ) -> "tuple[str, tuple]":
    if account is None:
        return "", ()
    import _lib_accounts
    if account == _lib_accounts.UNATTRIBUTED:
        return (f" AND ({column} IS NULL OR {column} = ?)",
                (_lib_accounts.UNATTRIBUTED,))
    return f" AND {column} = ?", (str(account),)


def _edge_entries(conn, window: Window, edge: rm.EdgeRange,
                  account: "str | None", *, path: "str | None" = None,
                  ) -> "Iterable[tuple[dict, rm.ClaudeContribKey, rm.Measures]]":
    """The base rows of one partial slot admitted by ``window``, each with
    its contribution (the projection's own per-entry kernel)."""
    lo, hi = edge.text_bounds()
    sql = (f"SELECT id, {', '.join(CLAUDE_OPERANDS)} FROM session_entries"
           " WHERE timestamp_utc >= ? AND timestamp_utc <= ?")
    params: "list[Any]" = [lo, hi]
    extra, extra_params = _account_sql(account)
    sql += extra
    params.extend(extra_params)
    if path is not None:
        sql += " AND source_path = ?"
        params.append(path)
    pricing = _pricing()
    for row in conn.execute(sql, params):
        image = dict(zip(("id", *CLAUDE_OPERANDS), row))
        ts_us = rm.try_parse_ts_us(image["timestamp_utc"])
        if ts_us is None or not edge.contains(ts_us):
            continue
        if not window.admits_text(image["timestamp_utc"]):
            continue
        key, measures = rm.claude_contrib(image, pricing)
        yield image, key, measures


def _rows_by_id(conn, ids: "Sequence[int]") -> "list[dict]":
    out: "list[dict]" = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ", ".join("?" for _ in chunk)
        for row in conn.execute(
                f"SELECT id, {', '.join(CLAUDE_OPERANDS)} FROM session_entries"
                f" WHERE id IN ({marks})", tuple(chunk)):
            out.append(dict(zip(("id", *CLAUDE_OPERANDS), row)))
    return out


# ── rollup reads ────────────────────────────────────────────────────────────

def _rollup_accounts(conn, pc: ProviderCut, account: "str | None",
                     ) -> "tuple[str, ...]":
    """The account keys to seek: the requested one(s), or every key the
    generation's rollup carries (one indexed MIN seek per account)."""
    values = _account_values(account)
    if values is not None:
        return values
    keys: "list[str]" = []
    previous = ""
    while True:
        row = conn.execute(
            "SELECT MIN(account_key) FROM accounting_rollup"
            " WHERE generation = ? AND provider = ? AND account_key > ?",
            (pc.generation, pc.provider, previous)).fetchone()
        if row is None or row[0] is None:
            break
        keys.append(row[0])
        previous = row[0]
    return tuple(keys)


def _window_accounts(conn, pc: ProviderCut, account: "str | None",
                     slots: range) -> "tuple[str, ...]":
    """The account keys a merged Claude read over ``slots`` seeks: the
    requested one(s), else the accounts present on the UTC days the slots
    cover (``CLAUDE_ACCOUNT_DAY_KIND``, kernel 6), never an account absent
    from the window. Other providers keep ``_rollup_accounts``."""
    values = _account_values(account)
    if values is not None:
        return values
    if pc.provider != "claude":
        return _rollup_accounts(conn, pc, account)
    if not slots:
        return ()
    first = slots.start // rm.SLOTS_PER_DAY
    last = (slots.stop - 1) // rm.SLOTS_PER_DAY
    return tuple(sorted({row[0] for row in conn.execute(
        "SELECT member_key FROM accounting_membership WHERE generation = ?"
        " AND kind = ? AND scope_key >= ? AND scope_key <= ? AND n > 0"
        + _VISIBLE,
        (pc.generation, rm.CLAUDE_ACCOUNT_DAY_KIND, rm.day_scope(first),
         rm.day_scope(last), pc.applied_seq, pc.applied_seq))}))


def _merged_spans(spans: "Sequence[tuple[int, int, int]]"
                  ) -> "list[tuple[int, int]]":
    """Sorted non-overlapping ``(start, stop, index)`` slot spans merged
    where they touch, so a read covers the pieces and never a gap between
    two of them."""
    out: "list[list[int]]" = []
    for start, stop, _i in spans:
        if out and out[-1][1] == start:
            out[-1][1] = stop
        else:
            out.append([start, stop])
    return [(start, stop) for start, stop in out]


def _rollup_rows(conn, pc: ProviderCut, account: str, slots: range,
                 ) -> "Iterable[tuple]":
    """``(slot, model, measures…)`` rollup rows of one account over
    ``slots``, visible at the cut."""
    if not slots:
        return ()
    return conn.execute(
        f"SELECT slot, model, {_MEASURES_SQL} FROM accounting_rollup"
        " WHERE generation = ? AND provider = ? AND account_key = ?"
        " AND slot >= ? AND slot < ?" + _VISIBLE,
        (pc.generation, pc.provider, account, slots.start, slots.stop,
         pc.applied_seq, pc.applied_seq))


def _claude_cut(cut: Cut) -> ProviderCut:
    pc = cut.of("claude")
    if pc is None:
        raise ValueError("the cut does not cover claude")
    return pc


def claude_window(cut: Cut, window: Window, *, account: "str | None" = None,
                  mode: str = "auto", by_model: bool = False,
                  conn=None) -> WindowTotals:
    """Claude totals over ``window`` (§5.4): complete slots from
    ``accounting_rollup``, partial slots from base rows. ``account`` scopes
    to one account exactly as ``iter_entries(account_key=…)`` does
    (``unattributed`` also matches a NULL stamp); ``None`` is merged.
    ``mode`` names the money lane the caller reads (every lane is
    returned)."""
    del mode  # every lane is carried; the caller picks one
    pc = _claude_cut(cut)
    grouped = _Grouped()
    spec = ("window", bool(by_model), account)
    with reading(cut, conn) as c:
        for part, closed in _closed_parts(window):
            certificate = (_closed_certificate(c, cut, pc, part)
                           if closed else None)
            key = (None if certificate is None
                   else _closed_key(cut, pc, part, certificate, spec))
            snap = None if key is None else _CLOSED_WINDOWS.get(key)
            if snap is None:
                one = _Grouped()
                _window_pass(c, pc, part, account, by_model, one)
                snap = one.snapshot()
                if key is not None:
                    _CLOSED_WINDOWS.put(key, snap, _snapshot_bytes(snap))
            grouped.absorb(snap)
    return grouped.freeze(by_model)


def _window_pass(c, pc: ProviderCut, window: Window, account, by_model,
                 grouped: _Grouped) -> None:
    plan = window.plan()
    for key in _window_accounts(c, pc, account, plan.complete_slots):
        for row in _rollup_rows(c, pc, key, plan.complete_slots):
            grouped.add(row[1] if by_model else None,
                        *_row_totals(row, 2))
    for edge in plan.edges:
        for _image, key, m in _edge_entries(c, window, edge, account):
            grouped.add(key.model if by_model else None, m.count,
                        m.tokens, m.money, m.first, m.last)


@dataclass(frozen=True)
class BudgetSpend:
    """Claude budget spend: ``[start, min(now, end))`` and, when asked, the
    trailing ``[max(start, now - 24h), min(now, end))`` (exact, ``fsum``
    nodes)."""

    spent: ExactSum
    recent_24h: "ExactSum | None" = None


def budget_spend(cut: Cut, start: dt.datetime, now: dt.datetime, *,
                 rolling_24h: bool = False,
                 end: "dt.datetime | None" = None,
                 conn=None) -> BudgetSpend:
    """The dashboard budget's spend (``_tui_build_claude_budget_domain``):
    entries in ``[start, end)`` on the parsed instant whose timestamp is
    before ``now``, priced ``auto``."""
    stop = now if end is None else min(now, end)
    with reading(cut, conn) as c:
        spent = claude_window(cut, Window.half_open(start, stop),
                              conn=c).exact("auto")
        recent = None
        if rolling_24h:
            recent_start = max(start, now - dt.timedelta(hours=24))
            recent = claude_window(cut, Window.half_open(recent_start, stop),
                                   conn=c).exact("auto")
    return BudgetSpend(spent, recent)


def budget_recent_spend(cut: Cut, start: dt.datetime, now: dt.datetime, *,
                        end: dt.datetime, conn=None) -> ExactSum:
    """The budget's rolling-24 h spend alone (``budget_spend``'s
    ``recent_24h`` node): entries in ``[max(start, now - 24h), min(now,
    end))`` on the parsed instant, priced ``auto`` — complete slots from the
    rollup, the two edge slots from base rows (§5.4). The idle clock's
    reclock reads this instead of retained per-entry events."""
    recent_start = max(start, now - dt.timedelta(hours=24))
    return claude_window(cut, Window.half_open(recent_start, min(now, end)),
                         conn=conn).exact("auto")


@dataclass(frozen=True)
class ForecastInputs:
    """The forecast's spend: the current week ``[week_start, now]`` and each
    requested trailing week ``[ws, we]`` (inclusive, ``iter_entries``
    text predicate), exact per node."""

    current: Totals
    weeks: "tuple[tuple[dt.datetime, dt.datetime, Totals], ...]" = ()


def forecast_inputs(cut: Cut, week_start: dt.datetime, now: dt.datetime, *,
                    trailing: "Sequence[tuple[dt.datetime, dt.datetime]]" = (),
                    account: "str | None" = None, conn=None) -> ForecastInputs:
    """Merged (``account=None``) as the dashboard calls the forecast."""
    with reading(cut, conn) as c:
        current = claude_window(cut, Window.closed_text(week_start, now),
                                account=account, conn=c).totals
        weeks = tuple(
            (ws, we, claude_window(cut, Window.closed_text(ws, we),
                                   account=account, conn=c).totals)
            for ws, we in trailing)
    return ForecastInputs(current, weeks)


def calibration_lanes(cut: Cut, era_id: str, window: Window, *,
                      account: "str | None" = None, conn=None,
                      ) -> "tuple[Any, ...]":
    """The calibration's population over ``window`` (kernel 2 lanes): per
    model, the entries its per-entry split filter keeps, their exact raw
    token-class quantities and their exact weighted units under ``era_id``,
    as ``_lib_quota_calibration.LanePopulation`` rows in first-seen order.
    Complete slots come from the rollup and the edge slots from base rows,
    exactly as ``claude_window``. A model with no kept entry is omitted."""
    import _lib_quota_calibration as qc
    import _lib_quota_model as qm
    units_lane = rm.calibration_units_lane(era_id)
    out = []
    for model, totals in claude_window(cut, window, account=account,
                                       by_model=True, conn=conn).models:
        money = totals.money
        kept = money.get(rm.CALIBRATION_COUNT_LANE, ExactSum())
        if kept.value("ieee") <= 0:
            continue
        out.append(qc.LanePopulation(
            model=model, entries=int(kept.value("ieee")),
            quantities={name: money.get(rm.calibration_class_lane(name),
                                        ExactSum())
                        for name in qm.TOKEN_CLASSES},
            units=money.get(units_lane, ExactSum())))
    return tuple(out)


# ── intervals (periods, cache report, blocks) ───────────────────────────────

def display_model(model: str, speed: Any) -> str:
    """``_fold_entry``'s per-model key: a fast-tier entry is ``<model>-fast``."""
    return f"{model}-fast" if speed == "fast" else model


class Interval(NamedTuple):
    """One piece of a keyed bucket: an instant interval with explicit endpoint
    inclusion and the cold reader's inclusive text predicate ``(lo, hi)`` on
    ``timestamp_utc`` (``None``: the instant alone). Several pieces may share
    a ``key`` (an owned week or block split by an earlier owner); pieces never
    overlap."""

    key: Any
    start_us: int
    end_us: int
    start_incl: bool = True
    end_incl: bool = False
    text: "tuple[str, str] | None" = None

    def window(self) -> Window:
        return Window(self.start_us, self.end_us, self.start_incl,
                      self.end_incl, self.text)


def _rollup_rows_speed(conn, pc: ProviderCut, account: str, slots: range,
                       ) -> "Iterable[tuple]":
    """``(slot, model, speed, measures…)`` rollup rows of one account over
    ``slots``, visible at the cut."""
    if not slots:
        return ()
    return conn.execute(
        f"SELECT slot, model, speed, {_MEASURES_SQL} FROM accounting_rollup"
        " WHERE generation = ? AND provider = ? AND account_key = ?"
        " AND slot >= ? AND slot < ?" + _VISIBLE,
        (pc.generation, pc.provider, account, slots.start, slots.stop,
         pc.applied_seq, pc.applied_seq))


def _contrib_rows_speed(conn, pc: ProviderCut, account: str, slots: range,
                       ) -> "Iterable[tuple]":
    """``(slot, model, speed, source_path, measures…)`` contribution rows of
    one account over ``slots``, visible at the cut (the rollup's rows split
    by source path)."""
    if not slots:
        return ()
    return conn.execute(
        f"SELECT slot, model, speed, source_path, {_MEASURES_SQL}"
        " FROM accounting_contrib"
        " WHERE generation = ? AND provider = ? AND account_key = ?"
        " AND slot >= ? AND slot < ?" + _VISIBLE,
        (pc.generation, pc.provider, account, slots.start, slots.stop,
         pc.applied_seq, pc.applied_seq))


def _group_key(group, model: str, speed: Any, source_path: Any) -> Any:
    if group is None:
        return None
    if group == "model":
        return model
    if group == "display_model":
        return display_model(model, speed)
    if callable(group):
        return group(model, speed, source_path)
    raise ValueError(f"unknown grouping {group!r}")


def claude_intervals(cut: Cut, intervals: "Sequence[Interval]", *,
                     group: Any = "display_model",
                     skip_synthetic: bool = True,
                     account: "str | None" = None, conn=None,
                     ) -> "dict[Any, WindowTotals]":
    """Per-key totals (and per-group totals) over disjoint ``intervals``.

    Complete slots come from one ``accounting_rollup`` pass per run of
    touching pieces (never the gap between two runs), over the accounts
    present in that run; each partial slot is read from base
    rows by the shared range contract (outward text bounds, then the exact
    parsed instant and the piece's text predicate). ``group`` names the
    per-model key: ``"display_model"`` (``_fold_entry``'s ``-fast``
    suffix), ``"model"`` (the raw model) or ``None``. ``skip_synthetic``
    drops ``<synthetic>`` entries before keying, as the period aggregators
    do. ``group`` may also be a callable ``(model, speed, source_path) ->
    key``; the complete slots are then read from ``accounting_contrib`` (the
    rollup carries no source path). Per-group nodes are ordered by their
    first ``(ts_us, id)`` witness, then by key. A key with no admitted entry
    is absent from the result."""
    pc = _claude_cut(cut)
    if callable(group):
        # A callable grouping keys by source path through state the cut does
        # not certify; it is never memoized.
        return _intervals_pass(cut, pc, intervals, group=group,
                               skip_synthetic=skip_synthetic,
                               account=account, conn=conn)
    spec = ("intervals", group, bool(skip_synthetic), account)
    results: "dict[Any, _Grouped]" = {}
    with reading(cut, conn) as c:
        parts: "list[tuple[Any, Any, tuple | None]]" = []
        todo: "list[Interval]" = []
        for piece in intervals:
            for part, closed in _closed_parts(piece.window()):
                certificate = (_closed_certificate(c, cut, pc, part)
                               if closed else None)
                key = (None if certificate is None
                       else _closed_key(cut, pc, part, certificate, spec))
                snap = None if key is None else _CLOSED_WINDOWS.get(key)
                ident = len(parts)
                parts.append((piece.key, snap, key))
                if snap is None:
                    todo.append(Interval(ident, part.start_us, part.end_us,
                                         part.start_incl, part.end_incl,
                                         part.text))
        computed = (_intervals_pass(cut, pc, todo, group=group,
                                    skip_synthetic=skip_synthetic,
                                    account=account, frozen=False)
                    if todo else {})
        for ident, (piece_key, snap, key) in enumerate(parts):
            if snap is None:
                one = computed.get(ident)
                snap = None if one is None else one.snapshot()
                if key is not None:
                    value = () if snap is None else snap
                    _CLOSED_WINDOWS.put(key, value, _snapshot_bytes(snap)
                                        if snap is not None else
                                        _NODE_OVERHEAD_BYTES)
            if snap:
                grouped = results.get(piece_key)
                if grouped is None:
                    grouped = results[piece_key] = _Grouped()
                grouped.absorb(snap)
    return {key: grouped.freeze(group is not None)
            for key, grouped in results.items()}


def _intervals_pass(cut: Cut, pc: ProviderCut,
                    intervals: "Sequence[Interval]", *, group: Any,
                    skip_synthetic: bool, account: "str | None", conn=None,
                    frozen: bool = True):
    """``claude_intervals``' read over ``intervals`` (unmemoized): per piece
    key its ``_Grouped`` (``frozen``: its ``WindowTotals``)."""
    by_path = callable(group)
    complete_rows = _contrib_rows_speed if by_path else _rollup_rows_speed
    offset = 4 if by_path else 3
    items = [(piece, piece.window().plan()) for piece in intervals]
    spans = sorted((plan.complete_slots.start, plan.complete_slots.stop, i)
                   for i, (_piece, plan) in enumerate(items)
                   if plan.complete_slots)
    for left, right in zip(spans, spans[1:]):
        if right[0] < left[1]:
            raise ValueError("interval pieces overlap")
    starts = [span[0] for span in spans]
    results: "dict[Any, _Grouped]" = {}

    def sink(key: Any) -> _Grouped:
        grouped = results.get(key)
        if grouped is None:
            grouped = results[key] = _Grouped()
        return grouped

    with reading(cut, conn) as c:
        for lo, hi in _merged_spans(spans):
            for acct in _window_accounts(c, pc, account, range(lo, hi)):
                for row in complete_rows(c, pc, acct, range(lo, hi)):
                    model = row[1]
                    if skip_synthetic and model == SYNTHETIC_MODEL:
                        continue
                    slot = int(row[0])
                    j = bisect.bisect_right(starts, slot) - 1
                    if j < 0 or slot >= spans[j][1]:
                        continue
                    piece = items[spans[j][2]][0]
                    sink(piece.key).add(
                        _group_key(group, model, row[2],
                                   row[3] if by_path else None),
                        *_row_totals(row, offset))
        for piece, plan in items:
            window = piece.window()
            for edge in plan.edges:
                for image, key, m in _edge_entries(c, window, edge, account):
                    if skip_synthetic and key.model == SYNTHETIC_MODEL:
                        continue
                    sink(piece.key).add(
                        _group_key(group, key.model, image["speed"],
                                   image["source_path"]),
                        m.count, m.tokens, m.money, m.first, m.last)
    if not frozen:
        return results
    return {key: grouped.freeze(group is not None)
            for key, grouped in results.items()}


def merge_totals(nodes: "Iterable[Totals]") -> Totals:
    """One node holding the exact union of ``nodes`` (disjoint entry sets):
    counts and token lanes add, money lanes add exactly, witnesses widen."""
    acc = _Acc()
    for node in nodes:
        acc.add(node.count, node.tokens, node.money, node.first, node.last)
    return acc.freeze()


@dataclass(frozen=True)
class ProjectIntervals:
    """Per piece key, the non-synthetic totals of each raw project (``None``
    for an entry whose path has no project) and, when requested, the
    distinct session identities the Projects walk counts there (the session
    id, else the full path)."""

    totals: "Mapping[Any, Mapping[str | None, Totals]]"
    members: "Mapping[Any, Mapping[str | None, frozenset]]"


def _project_value(key: str) -> "str | None":
    return None if key == rm.UNKNOWN else key


def _attribution_revision(c, pc: ProviderCut) -> int:
    """The last feed sequence that moved a path's project or session
    attribution (``claude_attribution``), visible at the cut."""
    row = c.execute(
        "SELECT last_seq FROM read_model_scope_revisions WHERE generation = ?"
        " AND scope_kind = 'claude_attribution' AND scope_key = ''"
        + _VISIBLE, (pc.generation, pc.applied_seq, pc.applied_seq)
    ).fetchone()
    return 0 if row is None else int(row[0])


def claude_project_intervals(cut: Cut, intervals: "Sequence[Interval]", *,
                             members: bool = False, conn=None,
                             ) -> ProjectIntervals:
    """Per raw project totals (and session identities) over disjoint
    ``intervals``, ``<synthetic>`` skipped, bounded by the published inputs
    (#862 F3, Amendment R5a). Closed parts are memoized (§5.4) under the
    day-revision certificate and the attribution revision (a path moved
    between projects or sessions rewrites past slots without an entry
    change)."""
    pc = _claude_cut(cut)
    spec = ("projects", bool(members))
    accs: "dict[Any, dict[str | None, _Acc]]" = {}
    seen: "dict[Any, dict[str | None, set]]" = {}
    with reading(cut, conn) as c:
        moves = None
        parts: "list[tuple[Any, Any, tuple | None]]" = []
        todo: "list[Interval]" = []
        for piece in intervals:
            for part, closed in _closed_parts(piece.window()):
                certificate = (_closed_certificate(c, cut, pc, part)
                               if closed else None)
                key = None
                if certificate is not None:
                    if moves is None:
                        moves = _attribution_revision(c, pc)
                    key = _closed_key(cut, pc, part, (certificate, moves),
                                      spec)
                snap = None if key is None else _CLOSED_WINDOWS.get(key)
                ident = len(parts)
                parts.append((piece.key, snap, key))
                if snap is None:
                    todo.append(Interval(ident, part.start_us, part.end_us,
                                         part.start_incl, part.end_incl,
                                         part.text))
        computed = (_project_intervals_pass(cut, pc, todo, members=members)
                    if todo else ProjectIntervals({}, {}))
        for ident, (piece_key, snap, key) in enumerate(parts):
            if snap is None:
                snap = (tuple(computed.totals.get(ident, {}).items()),
                        tuple(computed.members.get(ident, {}).items()))
                if key is not None:
                    _CLOSED_WINDOWS.put(key, snap, sum(
                        _NODE_OVERHEAD_BYTES + len(str(project))
                        + _snapshot_bytes((node, ()))
                        for project, node in snap[0]) + sum(
                        sum(len(str(m)) + 64 for m in found)
                        for _project, found in snap[1]))
            for project, node in snap[0]:
                accs.setdefault(piece_key, {}).setdefault(
                    project, _Acc()).add(node.count, node.tokens, node.money,
                                         node.first, node.last)
            for project, found in snap[1]:
                seen.setdefault(piece_key, {}).setdefault(
                    project, set()).update(found)
    return ProjectIntervals(
        {key: {project: a.freeze() for project, a in by_project.items()}
         for key, by_project in accs.items()},
        {key: {project: frozenset(found) for project, found in by.items()}
         for key, by in seen.items()})


def _project_intervals_pass(cut: Cut, pc: ProviderCut,
                            intervals: "Sequence[Interval]", *,
                            members: bool = False, conn=None,
                            ) -> ProjectIntervals:
    """``claude_project_intervals`` over ``intervals``, unmemoized.

    Complete slots come from the ``CLAUDE_PROJECT_ROLLUP`` rows of one pass
    per run of touching pieces over the accounts present there: one row per
    (account, slot, model, speed, raw project), never a source path. With
    ``members`` each raw project found in a run reads its
    ``CLAUDE_PROJECT_SESSION_KIND`` incidences over the run's slots. Each
    partial slot is read from base rows by the shared range contract, each
    distinct path's project and session identity sought once in
    ``claude_path_state``."""
    items = [(piece, piece.window().plan()) for piece in intervals]
    spans = sorted((plan.complete_slots.start, plan.complete_slots.stop, i)
                   for i, (_piece, plan) in enumerate(items)
                   if plan.complete_slots)
    for left, right in zip(spans, spans[1:]):
        if right[0] < left[1]:
            raise ValueError("interval pieces overlap")
    starts = [span[0] for span in spans]
    accs: "dict[Any, dict[str | None, _Acc]]" = {}
    seen: "dict[Any, dict[str | None, set]]" = {}

    def piece_of(slot: int) -> Any:
        j = bisect.bisect_right(starts, slot) - 1
        if j < 0 or slot >= spans[j][1]:
            return MISS
        return items[spans[j][2]][0].key

    def acc(key: Any, project: "str | None") -> _Acc:
        return accs.setdefault(key, {}).setdefault(project, _Acc())

    with reading(cut, conn) as c:
        for lo, hi in _merged_spans(spans):
            projects: "set[str]" = set()
            for acct in _window_accounts(c, pc, None, range(lo, hi)):
                for row in c.execute(
                        f"SELECT slot, root_key, {_MEASURES_SQL}"
                        " FROM accounting_rollup WHERE generation = ?"
                        " AND provider = ? AND account_key = ?"
                        " AND slot >= ? AND slot < ?" + _VISIBLE,
                        (pc.generation, rm.CLAUDE_PROJECT_ROLLUP, acct, lo, hi,
                         pc.applied_seq, pc.applied_seq)):
                    key = piece_of(int(row[0]))
                    if key is MISS:
                        continue
                    projects.add(row[1])
                    acc(key, _project_value(row[1])).add(*_row_totals(row, 2))
            if not members:
                continue
            for project in sorted(projects):
                for scope, member in c.execute(
                        "SELECT scope_key, member_key FROM accounting_membership"
                        " WHERE generation = ? AND kind = ? AND scope_key >= ?"
                        " AND scope_key < ? AND n > 0" + _VISIBLE,
                        (pc.generation, rm.CLAUDE_PROJECT_SESSION_KIND,
                         f"{project}\x1f{rm.slot_scope(lo)}",
                         f"{project}\x1f{rm.slot_scope(hi)}",
                         pc.applied_seq, pc.applied_seq)):
                    key = piece_of(rm.scope_slot(scope.rsplit("\x1f", 1)[1]))
                    if key is not MISS:
                        seen.setdefault(key, {}).setdefault(
                            _project_value(project), set()).add(member)
        states: "dict[str, PathState | None]" = {}
        for piece, plan in items:
            window = piece.window()
            for edge in plan.edges:
                for image, key, m in _edge_entries(c, window, edge, None):
                    if key.model == SYNTHETIC_MODEL:
                        continue
                    path = image["source_path"]
                    if path not in states:
                        states.update(claude_path_states(cut, [path], conn=c))
                    state = states[path]
                    project = None if state is None else state.project_path
                    acc(piece.key, project).add(m.count, m.tokens, m.money,
                                                m.first, m.last)
                    if members:
                        seen.setdefault(piece.key, {}).setdefault(
                            project, set()).add(
                                state.session_key if state is not None
                                and state.session_known else path)
    return ProjectIntervals(
        {key: {project: a.freeze() for project, a in by_project.items()}
         for key, by_project in accs.items()},
        {key: {project: frozenset(found) for project, found in by.items()}
         for key, by in seen.items()})


class PathState(NamedTuple):
    """One Claude source path's attribution at a cut (``claude_path_state``):
    ``session_key`` is ``session_files.session_id`` or the filename stem,
    ``project_path`` the file's raw project (None without one), ``has_file``
    whether a ``session_files`` row exists, ``session_known`` whether that
    row carries a session id (the Projects walk's session identity; a path
    without one is counted by its path, #862 F8)."""

    session_key: str
    project_path: "str | None"
    has_file: bool
    session_known: bool = False


def claude_path_states(cut: Cut, paths: "Iterable[str]", *, conn=None,
                       ) -> "dict[str, PathState | None]":
    """Each source path's ``PathState`` at the cut (None for a path the
    generation does not carry). One primary-key seek per path."""
    pc = _claude_cut(cut)
    out: "dict[str, PathState | None]" = {}
    with reading(cut, conn) as c:
        for path in dict.fromkeys(paths):
            row = c.execute(
                "SELECT session_key, project_path, has_file"
                " FROM claude_path_state"
                " WHERE generation = ? AND source_path = ?" + _VISIBLE,
                (pc.generation, path, pc.applied_seq,
                 pc.applied_seq)).fetchone()
            out[path] = None if row is None else PathState(
                str(row[0]), row[1], bool(row[2]), int(row[2]) == 1)
    return out


def _span_slots(spans: "Sequence[tuple[int, int]]") -> "list[range]":
    """The slot runs covering half-open ``(lo_us, hi_us)`` spans, merged."""
    runs = sorted((lo // _SLOT_US, (hi - 1) // _SLOT_US + 1)
                  for lo, hi in spans if hi > lo)
    merged: "list[list[int]]" = []
    for lo, hi in runs:
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return [range(lo, hi) for lo, hi in merged]


def claude_window_projects(cut: Cut, spans: "Sequence[tuple[int, int]]", *,
                           conn=None) -> "frozenset[str | None]":
    """The raw projects (``None``: no project) with non-synthetic entries in
    the slots covering the half-open ``(lo_us, hi_us)`` spans: the windowed
    identity enumeration of a project detail (§5.8). One pass over the
    ``CLAUDE_PROJECT_ROLLUP`` rows of those slots, per account present
    there; a partial slot at a span edge may name a project whose entries
    lie outside the span (the caller's exact seeks find none of them), and
    nothing outside the slots is read."""
    pc = _claude_cut(cut)
    found: "set[str | None]" = set()
    with reading(cut, conn) as c:
        for slots in _span_slots(spans):
            for acct in _window_accounts(c, pc, None, slots):
                for (project,) in c.execute(
                        "SELECT root_key FROM accounting_rollup"
                        " WHERE generation = ? AND provider = ?"
                        " AND account_key = ? AND slot >= ? AND slot < ?"
                        + _VISIBLE,
                        (pc.generation, rm.CLAUDE_PROJECT_ROLLUP, acct,
                         slots.start, slots.stop, pc.applied_seq,
                         pc.applied_seq)):
                    found.add(_project_value(project))
    return frozenset(found)


def claude_path_projects(cut: Cut, *, conn=None) -> "list[str | None]":
    """The distinct raw projects (``None``: no project, an orphan path or a
    file with none) of the paths holding entries at the cut: whether a
    project detail's bucket has any path at all when its window names none
    (§5.8, the empty drill). One seek of ``claude_path_state``'s project
    index per distinct project, never one per path or entry."""
    pc = _claude_cut(cut)
    found: "list[str | None]" = []
    index = " INDEXED BY idx_claude_path_state_project_first"
    with reading(cut, conn) as c:
        def present(where: str, params: tuple) -> bool:
            return c.execute(
                f"SELECT 1 FROM claude_path_state{index}"
                f" WHERE generation = ? AND {where}" + _VISIBLE + " LIMIT 1",
                (pc.generation, *params, pc.applied_seq,
                 pc.applied_seq)).fetchone() is not None

        if present("project_path IS NULL", ()):
            found.append(None)
        project: "str | None" = None
        while True:
            row = c.execute(
                f"SELECT project_path FROM claude_path_state{index}"
                " WHERE generation = ? AND project_path "
                + ("IS NOT NULL" if project is None else "> ?")
                + " ORDER BY project_path LIMIT 1",
                (pc.generation,) if project is None
                else (pc.generation, project)).fetchone()
            if row is None:
                break
            project = str(row[0])
            if present("project_path = ?", (project,)):
                found.append(project)
    return found


#: The columns of a project detail's entry rows, in the cold walk's order
#: (`_project_detail_for_window`).
PROJECT_DETAIL_COLUMNS = (
    "e.id, e.timestamp_utc, e.model, e.input_tokens, e.output_tokens,"
    " e.cache_create_tokens, e.cache_read_tokens, e.cost_usd_raw,"
    " e.source_path, sf.session_id, sf.project_path,"
    " e.cache_create_1h_tokens, e.speed")


def claude_project_detail_rows(cut: Cut, projects: "Iterable[str | None]",
                               spans: "Sequence[tuple[int, int]]", *,
                               conn=None) -> "list[tuple]":
    """The non-synthetic entry rows (``PROJECT_DETAIL_COLUMNS``) of the paths
    attributed to ``projects`` whose instant lies in one of the half-open
    ``(lo_us, hi_us)`` spans, unordered (§5.8, project detail).

    Each raw project's paths come from ``claude_path_state``'s project index,
    restricted to paths whose non-synthetic activity overlaps the window
    (an expired path is never read); each path's contribution groups over
    the window's slots from ``accounting_contrib``; each group's entries by a
    time-range seek in ``claude_entry_order``; and only those entries' base
    rows by primary key, so no row outside the requested window is read."""
    pc = _claude_cut(cut)
    spans = [(int(lo), int(hi)) for lo, hi in spans if hi > lo]
    if not spans:
        return []
    lo_all = min(lo for lo, _hi in spans)
    hi_all = max(hi for _lo, hi in spans)
    slot_runs = _span_slots(spans)
    ids: "set[int]" = set()
    with reading(cut, conn) as c:
        for project in dict.fromkeys(projects):
            where = ("project_path IS NULL" if project is None
                     else "project_path = ?")
            params: "list[Any]" = [pc.generation]
            if project is not None:
                params.append(project)
            paths = c.execute(
                "SELECT source_path, first_ts FROM claude_path_state"
                f" WHERE generation = ? AND {where} AND last_ts >= ?"
                " AND n > 0" + _VISIBLE,
                (*params, lo_all, pc.applied_seq, pc.applied_seq)).fetchall()
            for path, first_ts in paths:
                if int(first_ts) >= hi_all:
                    continue
                groups: "dict[tuple, None]" = {}
                for slots in slot_runs:
                    for row in _path_groups(c, pc, path, slots):
                        if row[2] != SYNTHETIC_MODEL:
                            groups[(row[1], row[2], row[3])] = None
                for account, model, speed in groups:
                    for lo, hi in spans:
                        for (entry_id,) in c.execute(
                                "SELECT id FROM claude_entry_order"
                                " WHERE generation = ? AND source_path = ?"
                                " AND account_key = ? AND model = ?"
                                " AND speed = ? AND ts_us >= ? AND ts_us < ?"
                                + _VISIBLE,
                                (pc.generation, path, account, model, speed,
                                 lo, hi, pc.applied_seq, pc.applied_seq)):
                            ids.add(int(entry_id))
        ordered = sorted(ids)
        rows: "list[tuple]" = []
        for i in range(0, len(ordered), 500):
            chunk = ordered[i:i + 500]
            marks = ", ".join("?" for _ in chunk)
            rows.extend(c.execute(
                f"SELECT {PROJECT_DETAIL_COLUMNS} FROM session_entries e"
                " LEFT JOIN session_files sf ON sf.path = e.source_path"
                f" WHERE e.id IN ({marks})", tuple(chunk)).fetchall())
    return rows


def local_midnight(day: dt.date, tz) -> dt.datetime:
    """The first UTC instant of ``day`` in ``tz`` (``None``: host-local, as
    the aggregators' bare ``astimezone()`` reads it)."""
    naive = dt.datetime(day.year, day.month, day.day)
    local = naive if tz is None else naive.replace(tzinfo=tz)
    return local.astimezone(dt.timezone.utc)


def local_date(instant: dt.datetime, tz) -> dt.date:
    """``instant``'s calendar date in ``tz`` (``None``: host-local)."""
    return (instant.astimezone() if tz is None
            else instant.astimezone(tz)).date()


def _iso(instant: dt.datetime) -> str:
    return instant.astimezone(dt.timezone.utc).isoformat()


def clipped(key: Any, start: dt.datetime, end: dt.datetime, *,
            lo: dt.datetime, hi: dt.datetime) -> "Interval | None":
    """The piece ``[start, end)`` of a bucket inside ``iter_entries``' range
    ``[lo, hi]`` (inclusive, by text and instant), or None when empty."""
    s_us, e_us = max(to_us(start), to_us(lo)), to_us(end)
    end_incl = False
    if to_us(hi) < e_us:
        e_us, end_incl = to_us(hi), True
    if (e_us < s_us) or (e_us == s_us and not end_incl):
        return None
    return Interval(key, s_us, e_us, True, end_incl, (_iso(lo), _iso(hi)))


def day_intervals(days: "Sequence[dt.date]", tz, *, lo: dt.datetime,
                  hi: dt.datetime) -> "tuple[Interval, ...]":
    """Display-zone days (keys ``YYYY-MM-DD``) clipped to ``[lo, hi]``."""
    out = []
    for day in days:
        piece = clipped(day.isoformat(), local_midnight(day, tz),
                        local_midnight(day + dt.timedelta(days=1), tz),
                        lo=lo, hi=hi)
        if piece is not None:
            out.append(piece)
    return tuple(out)


def month_intervals(months: "Sequence[tuple[int, int]]", tz, *,
                    lo: dt.datetime, hi: dt.datetime,
                    ) -> "tuple[Interval, ...]":
    """Display-zone calendar months (keys ``YYYY-MM``) clipped to
    ``[lo, hi]``."""
    out = []
    for year, month in months:
        nxt = (year + 1, 1) if month == 12 else (year, month + 1)
        piece = clipped(
            f"{year:04d}-{month:02d}",
            local_midnight(dt.date(year, month, 1), tz),
            local_midnight(dt.date(nxt[0], nxt[1], 1), tz), lo=lo, hi=hi)
        if piece is not None:
            out.append(piece)
    return tuple(out)


def owned_intervals(spans: "Sequence[tuple[Any, dt.datetime, dt.datetime]]",
                    owner, *, lo: dt.datetime, hi: dt.datetime,
                    text: "Mapping[Any, tuple[str, str]] | None" = None,
                    ) -> "tuple[Interval, ...]":
    """The disjoint pieces each candidate owns inside ``[lo, hi]``.

    ``spans`` are half-open candidate intervals ``(key, start, end)`` that may
    overlap; ``owner(instant)`` is the product's own ownership rule (the key
    owning an entry at ``instant``, or None). Containment changes only at a
    span bound, so the rule is evaluated once per elementary interval between
    consecutive bounds, and adjacent elementary intervals with one owner are
    merged. ``text`` gives a key's own inclusive text predicate (the cold
    per-key fetch); the default is ``[lo, hi]``'s."""
    lo_us, hi_us = to_us(lo), to_us(hi)
    if hi_us < lo_us:
        return ()
    bounds = sorted({lo_us, hi_us + 1, *(
        min(max(to_us(t), lo_us), hi_us + 1)
        for _k, s, e in spans for t in (s, e))})
    default_text = (_iso(lo), _iso(hi))
    pieces: "list[list]" = []
    for left, right in zip(bounds, bounds[1:]):
        if left >= right:
            continue
        key = owner(rm.ts_from_us(left))
        if key is None:
            continue
        if pieces and pieces[-1][0] == key and pieces[-1][2] == left:
            pieces[-1][2] = right
        else:
            pieces.append([key, left, right])
    out = []
    for key, s_us, e_us in pieces:
        piece_text = (text or {}).get(key, default_text)
        out.append(Interval(key, s_us, e_us, True, False, piece_text))
    return tuple(out)


# ── per-path reads (sessions, projects) ─────────────────────────────────────

def _path_groups(conn, pc: ProviderCut, path: str,
                 slots: "range | None" = None) -> "list[tuple]":
    """``(slot, account, model, speed, measures…)`` contribution groups of one
    Claude path visible at the cut, optionally restricted to ``slots``."""
    sql = (f"SELECT slot, account_key, model, speed, {_MEASURES_SQL}"
           " FROM accounting_contrib WHERE generation = ? AND provider = ?"
           " AND root_key = ? AND path_absolute = ? AND source_path = ?"
           " AND conversation_key = ?")
    params: "list[Any]" = [pc.generation, "claude", rm.NOT_APPLICABLE,
                           rm.path_absolute(path), path, rm.NOT_APPLICABLE]
    if slots is not None:
        sql += " AND slot >= ? AND slot < ?"
        params.extend((slots.start, slots.stop))
    sql += _VISIBLE
    params.extend((pc.applied_seq, pc.applied_seq))
    return conn.execute(sql, params).fetchall()


def _group_edge_ids(conn, pc: ProviderCut, path: str, account: str,
                    model: str, speed: str, edge: rm.EdgeRange,
                    ) -> "list[int]":
    """Ids of one contribution group's entries inside ``edge``, sought
    through ``claude_entry_order`` (never a walk of the path)."""
    rows = conn.execute(
        "SELECT ts_us, id FROM claude_entry_order WHERE generation = ?"
        " AND source_path = ? AND account_key = ? AND model = ?"
        " AND speed = ? AND ts_us >= ? AND ts_us <= ?" + _VISIBLE,
        (pc.generation, path, account, model, speed, edge.lo_us, edge.hi_us,
         pc.applied_seq, pc.applied_seq)).fetchall()
    return [int(i) for ts, i in rows if edge.contains(int(ts))]


def _edge_slot(edge: rm.EdgeRange) -> int:
    return rm.slot_of(edge.lo_us if edge.lo_incl else edge.lo_us + 1)


def _path_window(conn, pc: ProviderCut, path: str, window: Window,
                 plan: rm.WindowPlan, sink, *, skip_synthetic: bool) -> None:
    """Feed ``sink(model, n, tokens, money, first, last)`` with one path's
    measures inside ``window``: whole groups of complete slots, and the
    entries of edge slots through the entry order."""
    edges = {_edge_slot(edge): edge for edge in plan.edges}
    bounds = [slot for slot in edges] + [slot + 1 for slot in edges]
    if plan.complete_slots:
        bounds += [plan.complete_slots.start, plan.complete_slots.stop]
    if not bounds:
        return
    lo, hi = min(bounds), max(bounds)
    pricing = _pricing()
    for row in _path_groups(conn, pc, path, range(lo, hi)):
        slot, account, model, speed = row[0], row[1], row[2], row[3]
        if skip_synthetic and model == SYNTHETIC_MODEL:
            continue
        if slot in plan.complete_slots:
            sink(model, *_row_totals(row, 4))
            continue
        edge = edges.get(slot)
        if edge is None:
            continue
        ids = _group_edge_ids(conn, pc, path, account, model, speed, edge)
        for image in sorted(_rows_by_id(conn, ids), key=lambda r: r["id"]):
            if not window.admits_text(image["timestamp_utc"]):
                continue
            _key, m = rm.claude_contrib(image, pricing)
            sink(model, m.count, m.tokens, m.money, m.first, m.last)


def _session_paths(conn, pc: ProviderCut, session: str,
                   window: Window) -> "list[str]":
    """The session's paths whose non-synthetic activity overlaps ``window``
    (the relevant paths, #862 F3): a range seek of the session's last
    witness index, so an expired resume is never read; sorted in Python, so
    the plan never walks the generation's paths in path order."""
    return [row[0] for row in _session_path_states(conn, pc, session,
                                                    window)]


def _session_path_states(conn, pc: ProviderCut, session: str,
                         window: Window) -> "list[tuple]":
    """``_session_paths`` with each path's visible state: its non-synthetic
    count and ``(ts_us, id)`` first and last witnesses, in path order."""
    return sorted(tuple(row) for row in conn.execute(
        "SELECT source_path, n, first_ts, first_id, last_ts, last_id"
        " FROM claude_path_state"
        " WHERE generation = ?"
        " AND session_key = ? AND last_ts >= ? AND first_ts <= ?"
        " AND n > 0" + _VISIBLE,
        (pc.generation, session, window.start_us, window.end_us,
         pc.applied_seq, pc.applied_seq)))


def _closed_path(state: tuple, plan: rm.WindowPlan, today: int) -> bool:
    """Every non-synthetic entry of the path (its state's first and last
    witnesses) lies in ``plan``'s complete slots, on a closed UTC day inside
    the certificate horizon: then the path's value over the window is all
    its contribution groups, independent of the window."""
    complete = plan.complete_slots
    first_ts, last_ts = int(state[2]), int(state[4])
    return bool(complete) and (
        complete.start <= rm.slot_of(first_ts)
        and rm.slot_of(last_ts) < complete.stop
        and last_ts // DAY_US < today
        and first_ts // DAY_US >= today - CLOSED_WINDOW_HORIZON_DAYS)


def _closed_session_paths(conn, cut: Cut, pc: ProviderCut, session: str,
                          states: "list[tuple]", window: Window,
                          plan: rm.WindowPlan, today: int,
                          ) -> "tuple | None":
    """``(paths, snapshot)``: the closed paths of one session
    (``_closed_path``) that hold an entry, and their per-model measures
    merged, memoized as one entry per session. Certified by the paths'
    states (count and first/last witnesses: an entry added, removed or moved
    out of a path's days) and by the day revisions from their first day
    through yesterday (any change inside those days). ``None`` when not
    certifiable."""
    revisions = _day_revisions(conn, cut, pc,
                               today - CLOSED_WINDOW_HORIZON_DAYS, today - 1)
    if revisions is None:
        return None
    days, suffix = revisions
    first_day = min(int(state[2]) for state in states) // DAY_US
    i = bisect.bisect_left(days, first_day)
    certificate = suffix[i] if i < len(days) else 0
    key = (cut.incarnation, "claude-session", pc.generation, pc.feed_epoch,
           pc.pricing_digest, rm.KERNEL_VERSION, id(_pricing()), session,
           tuple(tuple(int(v) if j else v for j, v in enumerate(state))
                 for state in states), certificate)
    held = _CLOSED_WINDOWS.get(key)
    if held is not None:
        return held
    grouped = _Grouped()
    found: "set[str]" = set()
    for state in states:
        def record(model, n, tokens, money, first, last, _path=state[0]):
            if n:
                found.add(_path)
                grouped.add(model, n, tokens, money, first, last)

        _path_window(conn, pc, state[0], window, plan, record,
                     skip_synthetic=True)
    value = (tuple(sorted(found)), grouped.snapshot())
    _CLOSED_WINDOWS.put(key, value, _snapshot_bytes(value[1]) + sum(
        len(path) + 64 for path in value[0]) + sum(
        len(state[0]) + 64 for state in states))
    return value


def _session_usage(conn, pc: ProviderCut, session: str, project: str,
                   window: Window, plan: rm.WindowPlan,
                   cut: "Cut | None" = None):
    """One session's ``ClaudeSessionUsage`` over ``window``, or None when it
    has no non-synthetic entry there (``_aggregate_claude_sessions``)."""
    import _lib_aggregators
    total = _Acc()
    by_model: "dict[str, _Acc]" = {}
    paths: "set[str]" = set()

    states = _session_path_states(conn, pc, session, window)
    if cut is not None:
        today = _closed_before_day()
        certifiable = [st for st in states if _closed_path(st, plan, today)]
        held = (_closed_session_paths(conn, cut, pc, session, certifiable,
                                      window, plan, today)
                if certifiable else None)
        if held is not None:
            paths.update(held[0])
            for model, node in held[1][1]:
                total.add(node.count, node.tokens, node.money, node.first,
                          node.last)
                by_model.setdefault(model, _Acc()).add(
                    node.count, node.tokens, node.money, node.first,
                    node.last)
            served = {st[0] for st in certifiable}
            states = [st for st in states if st[0] not in served]
    for state in states:
        path = state[0]

        def sink(model, n, tokens, money, first, last, _path=path):
            if not n:
                return
            paths.add(_path)
            total.add(n, tokens, money, first, last)
            by_model.setdefault(model, _Acc()).add(n, tokens, money, first,
                                                   last)
        _path_window(conn, pc, path, window, plan, sink, skip_synthetic=True)
    if not total.count:
        return None
    order = sorted(by_model, key=lambda m: (by_model[m].first, m))
    breakdowns = []
    for model in order:
        acc = by_model[model]
        breakdowns.append({
            "model": model,
            "input": acc.tokens.get("input", 0),
            "cache_create": acc.tokens.get("cache_create", 0),
            "cache_read": acc.tokens.get("cache_read", 0),
            "output": acc.tokens.get("output", 0),
            "cost": acc.money.get("auto", ExactSum()).value("ieee"),
        })
    breakdowns.sort(key=lambda mb: -mb["cost"])
    tokens = total.tokens
    total_tokens = (tokens.get("input", 0) + tokens.get("output", 0)
                    + tokens.get("cache_create", 0)
                    + tokens.get("cache_read", 0))
    return _lib_aggregators.ClaudeSessionUsage(
        session_id=session,
        project_path=project,
        source_paths=sorted(paths),
        first_activity=rm.ts_from_us(total.first[0]),
        last_activity=rm.ts_from_us(total.last[0]),
        input_tokens=tokens.get("input", 0),
        cache_creation_tokens=tokens.get("cache_create", 0),
        cache_read_tokens=tokens.get("cache_read", 0),
        output_tokens=tokens.get("output", 0),
        total_tokens=total_tokens,
        cost_usd=total.money.get("auto", ExactSum()).value("ieee"),
        models=order,
        model_breakdowns=breakdowns,
    ), (total.last, total.first)


def claude_sessions(cut: Cut, *, now: dt.datetime, horizon_days: int = 365,
                    limit: int = 100, conn=None) -> "tuple":
    """The Claude sessions list (``_tui_build_sessions``): sessions with a
    non-synthetic entry in ``[now - horizon, now]`` (the session reader's
    text predicate), resumed files merged by session key, newest last
    activity first, at most ``limit``. Rows are
    ``_lib_aggregators.ClaudeSessionUsage``.

    Candidates are sought newest-first through
    ``idx_claude_session_proj_last``, bounded on both sides (a session whose
    first activity is after ``now`` has no entry in the window), and each
    reads only its in-window paths; a candidate's in-window last activity
    never exceeds its stored one, so the seek stops once ``limit`` rows are
    at or above the next candidate. The seek orders by ``last_ts`` alone
    (the index's own order, no partial sorter): every candidate tied with
    the limit-th row is still read before the strict ``<`` stops it, and the
    result is ordered by ``_session_order``, so the order within a tie run
    cannot change the rows returned."""
    pc = _claude_cut(cut)
    window = Window.closed_text(now - dt.timedelta(days=horizon_days), now)
    plan = window.plan()
    found: "list[tuple]" = []
    if limit <= 0:
        return ()
    with reading(cut, conn) as c:
        cursor = c.execute(
            "SELECT session_key, project_path, last_ts, last_id"
            " FROM claude_session_proj WHERE generation = ?"
            " AND last_ts >= ? AND first_ts <= ?" + _VISIBLE
            + " ORDER BY last_ts DESC",
            (pc.generation, window.start_us, window.end_us, pc.applied_seq,
             pc.applied_seq))
        for session, project, last_ts, last_id in iter(cursor.fetchone,
                                                       None):
            if len(found) >= limit:
                found.sort(key=_session_order)
                # Equal last activity is ordered by first activity, so a
                # candidate tied with the limit-th row may still displace it.
                if int(last_ts) < found[limit - 1][0][0]:
                    break
            item = _session_usage(c, pc, session, project, window, plan,
                                  cut)
            if item is not None:
                usage, (last, first) = item
                found.append((last, first, usage))
    found.sort(key=_session_order)
    return tuple(item[2] for item in found[:limit])


def _session_order(item: tuple) -> tuple:
    """``_aggregate_claude_sessions``' order: newest in-window last activity
    first (the instant alone), equal ones in the order the aggregator first
    met them — its entries arrive by ``(timestamp, id)``, so that is the
    ``(ts_us, id)`` of each session's first in-window entry, under its
    stable sort."""
    (last_ts, _last_id), first, _usage = item
    return (-last_ts, first)


# ── Codex windows and periods (§5.4, §6 W5/T3) ──────────────────────────────

CODEX_TOKEN_COLUMNS = {
    "input": "input_tokens", "cached_input": "cached_input_tokens",
    "output": "output_tokens", "reasoning_output": "reasoning_output_tokens",
    "reported_total": "reported_total_tokens",
    "cached_clamped": "cached_clamped_tokens", "uncached": "uncached_tokens",
}
CODEX_OPERANDS = (
    "source_root_key", "source_path", "line_offset", "conversation_key",
    "session_id", "account_key", "timestamp_utc", "model", "input_tokens",
    "cached_input_tokens", "output_tokens", "reasoning_output_tokens",
    "total_tokens", "service_tier")
_CODEX_MEASURES_SQL = ("n, first_ts, first_id, last_ts, last_id, "
                       + ", ".join(CODEX_TOKEN_COLUMNS.values())
                       + ", fallback_priced, money")


def _codex_cut(cut: Cut) -> ProviderCut:
    pc = cut.of("codex")
    if pc is None:
        raise ValueError("the cut does not cover codex")
    return pc


def _codex_row_totals(row: Sequence[Any], offset: int = 0) -> "tuple":
    n = int(row[offset])
    first = (int(row[offset + 1]), int(row[offset + 2]))
    last = (int(row[offset + 3]), int(row[offset + 4]))
    tokens = {lane: _load_token(row[offset + 5 + i])
              for i, lane in enumerate(CODEX_TOKEN_COLUMNS)}
    money = rm.decode_lanes(row[offset + 6 + len(CODEX_TOKEN_COLUMNS)])
    return n, tokens, money, first, last


def _codex_day_accounts(conn, generation: int, first_slot: int,
                        last_slot: int, visible: str = _VISIBLE,
                        vargs: "Sequence[Any]" = ()) -> "tuple[str, ...]":
    """The Codex account keys with counted entries on the UTC days holding
    slots ``first_slot..last_slot`` (``CODEX_ACCOUNT_DAY_KIND``, kernel 8):
    what a merged read over those slots seeks, never an account absent from
    them (#862 FR-D2 F5). ``visible`` and ``vargs`` select the rows (the
    cut's ``_VISIBLE`` with its sequence twice, or the owner's open rows)."""
    if last_slot < first_slot:
        return ()
    return tuple(sorted({row[0] for row in conn.execute(
        "SELECT member_key FROM accounting_membership WHERE generation = ?"
        " AND kind = ? AND scope_key >= ? AND scope_key <= ? AND n > 0"
        + visible,
        (generation, rm.CODEX_ACCOUNT_DAY_KIND,
         rm.day_scope(first_slot // rm.SLOTS_PER_DAY),
         rm.day_scope(last_slot // rm.SLOTS_PER_DAY), *vargs))}))


def _codex_accounts(conn, pc: ProviderCut, account: "str | None",
                    slots: range) -> "tuple[str, ...]":
    """The requested account(s), else the accounts present on the days
    ``slots`` cover, visible at the cut."""
    values = _account_values(account)
    if values is not None:
        return values
    if not slots:
        return ()
    return _codex_day_accounts(conn, pc.generation, slots.start,
                               slots.stop - 1, _VISIBLE,
                               (pc.applied_seq, pc.applied_seq))


def codex_admitted(root_scope, root_key: Any, path_absolute: Any) -> bool:
    """The complement of ``codex_row_withheld`` on projection keys (§5.4):
    a row is withheld only under a recognized scope, when its root is known,
    outside the configured roots, and its path is absolute (the projection's
    unknown-root sentinel is SQL ``NULL``)."""
    if root_scope is None or not root_scope.recognized_root_keys:
        return True
    return (root_key is None or root_key == rm.UNKNOWN
            or root_key in root_scope.configured_root_keys
            or not int(path_absolute))


def _codex_edge_entries(conn, window: Window, edge: rm.EdgeRange,
                        account: "str | None", root_scope,
                        ) -> "Iterable[tuple[dict, Any, rm.Measures]]":
    """The Codex base rows of one partial slot admitted by ``window`` and
    the root scope, each with its contribution (the projector's kernel);
    a row the cold parsers refuse (``rm.codex_row_usable``) contributes
    nothing, as in the projections."""
    lo, hi = edge.text_bounds()
    sql = (f"SELECT id, {', '.join(CODEX_OPERANDS)}"
           " FROM codex_session_entries"
           " WHERE timestamp_utc >= ? AND timestamp_utc <= ?")
    params: "list[Any]" = [lo, hi]
    extra, extra_params = _account_sql(account)
    sql += extra
    params.extend(extra_params)
    # #862 F3 finding 1: an excluded root's rows are never fetched.
    extra, extra_params = _codex_base_admission_sql(root_scope)
    sql += extra
    params.extend(extra_params)
    pricing = _pricing()
    for row in conn.execute(sql, params):
        image = dict(zip(("id", *CODEX_OPERANDS), row))
        if not rm.codex_row_usable(image):
            continue
        ts_us = rm.try_parse_ts_us(image["timestamp_utc"])
        if ts_us is None or not edge.contains(ts_us):
            continue
        if not window.admits_text(image["timestamp_utc"]):
            continue
        if not codex_admitted(root_scope, image["source_root_key"],
                              rm.path_absolute(image["source_path"])):
            continue
        key, measures = rm.codex_contrib(image, pricing)
        yield image, key, measures


def _codex_rollup_rows(conn, pc: ProviderCut, account: str, slots: range,
                       root_scope=None) -> "Iterable[tuple]":
    """``(slot, model, root_key, path_absolute, measures…)`` Codex rollup
    rows of one account over ``slots`` admitted by ``root_scope``, visible
    at the cut."""
    if not slots:
        return ()
    admit_sql, admit_params = codex_admission_sql(root_scope)
    return conn.execute(
        f"SELECT slot, model, root_key, path_absolute, {_CODEX_MEASURES_SQL}"
        " FROM accounting_rollup"
        " WHERE generation = ? AND provider = 'codex' AND account_key = ?"
        " AND slot >= ? AND slot < ?" + admit_sql + _VISIBLE,
        (pc.generation, account, slots.start, slots.stop, *admit_params,
         pc.applied_seq, pc.applied_seq))


def codex_intervals(cut: Cut, intervals: "Sequence[Interval]", *,
                    by_model: bool = True, account: "str | None" = None,
                    root_scope=None, text_hi_open: bool = False, conn=None,
                    speed: str = "auto") -> "dict[Any, WindowTotals]":
    """Per-key Codex totals (and per-model totals) over disjoint
    ``intervals``, under the root scope ``root_scope`` (§5.4).

    Complete slots come from one ``accounting_rollup`` pass (the rollup key
    carries the root and the path's absoluteness, so the scope test applies
    per row and the read never enumerates rollout paths); each partial slot
    from base rows by the shared range contract. ``text_hi_open`` makes every
    piece's text predicate half-open (``timestamp_utc >= lo AND < hi``, the
    qualified accounting read). Per-model nodes are ordered by their first
    ``(ts_us, id)`` witness, then by model. A key with no admitted entry is
    absent."""
    pc = _codex_cut(cut)
    items = []
    for piece in intervals:
        window = Window(piece.start_us, piece.end_us, piece.start_incl,
                        piece.end_incl, piece.text, text_hi_open)
        items.append((piece, window, window.plan()))
    spans = sorted((plan.complete_slots.start, plan.complete_slots.stop, i)
                   for i, (_p, _w, plan) in enumerate(items)
                   if plan.complete_slots)
    for left, right in zip(spans, spans[1:]):
        if right[0] < left[1]:
            raise ValueError("interval pieces overlap")
    starts = [span[0] for span in spans]
    results: "dict[Any, _Grouped]" = {}

    def sink(key: Any) -> _Grouped:
        grouped = results.get(key)
        if grouped is None:
            grouped = results[key] = _Grouped()
        return grouped

    with reading(cut, conn) as c:
        from _cctally_cache import _require_codex_service_tier
        _require_codex_service_tier(c, speed=speed)
        if spans:
            lo, hi = spans[0][0], spans[-1][1]
            for acct in _codex_accounts(c, pc, account, range(lo, hi)):
                for row in _codex_rollup_rows(c, pc, acct, range(lo, hi),
                                              root_scope):
                    if not codex_admitted(root_scope, row[2], row[3]):
                        continue
                    slot = int(row[0])
                    j = bisect.bisect_right(starts, slot) - 1
                    if j < 0 or slot >= spans[j][1]:
                        continue
                    piece = items[spans[j][2]][0]
                    sink(piece.key).add(row[1] if by_model else None,
                                        *_codex_row_totals(row, 4))
        for piece, window, plan in items:
            for edge in plan.edges:
                for _image, key, m in _codex_edge_entries(
                        c, window, edge, account, root_scope):
                    sink(piece.key).add(key.model if by_model else None,
                                        m.count, m.tokens, m.money, m.first,
                                        m.last)
    return {key: grouped.freeze(by_model)
            for key, grouped in results.items()}


def codex_window(cut: Cut, window: Window, *, account: "str | None" = None,
                 root_scope=None, by_model: bool = False, conn=None,
                 speed: str = "auto") -> WindowTotals:
    """Codex totals over one window (``codex_intervals`` with one piece)."""
    piece = Interval(None, window.start_us, window.end_us, window.start_incl,
                     window.end_incl, window.text)
    found = codex_intervals(
        cut, (piece,), by_model=by_model, account=account,
        root_scope=root_scope, text_hi_open=window.text_hi_open, conn=conn,
        speed=speed)
    return found.get(None, WindowTotals(Totals()))


@dataclass(frozen=True)
class CodexPeriodRow:
    """One Codex period bucket as ``_aggregate_codex_buckets`` publishes it,
    with exact money per node (``cost``: the bucket; ``models``: per model,
    in first-seen order)."""

    bucket: str
    totals: Totals
    models: "tuple[tuple[str, Totals], ...]"


def codex_periods(cut: Cut, granularity: str, tz, *, start: dt.datetime,
                  end_exclusive: dt.datetime, account: "str | None" = None,
                  root_scope=None, conn=None) -> "tuple[CodexPeriodRow, ...]":
    """Codex daily or monthly buckets (§6 T3) over the qualified
    accounting window ``[start, end_exclusive)`` exactly as the cold read
    selects it (``timestamp_utc >= start.isoformat() AND < end...``, UTC
    bounds), keyed in ``tz`` (``None``: host-local) as
    ``_aggregate_codex_daily``/``_monthly`` key them, ascending."""
    if granularity not in ("day", "month"):
        raise ValueError(f"unknown granularity {granularity!r}")
    first, last = local_date(start, tz), local_date(end_exclusive, tz)
    days = [first + dt.timedelta(days=i)
            for i in range((last - first).days + 1)]
    lo_text, hi_text = _iso(start), _iso(end_exclusive)
    pieces = []
    if granularity == "day":
        bounds = [(d.isoformat(), local_midnight(d, tz),
                   local_midnight(d + dt.timedelta(days=1), tz))
                  for d in days]
    else:
        months = sorted({(d.year, d.month) for d in days})
        bounds = []
        for year, month in months:
            nxt = (year + 1, 1) if month == 12 else (year, month + 1)
            bounds.append((f"{year:04d}-{month:02d}",
                           local_midnight(dt.date(year, month, 1), tz),
                           local_midnight(dt.date(*nxt, 1), tz)))
    s_us, e_us = to_us(start), to_us(end_exclusive)
    for key, lo, hi in bounds:
        piece_lo, piece_hi = max(to_us(lo), s_us), min(to_us(hi), e_us)
        if piece_hi <= piece_lo:
            continue
        pieces.append(Interval(key, piece_lo, piece_hi, True, False,
                               (lo_text, hi_text)))
    found = codex_intervals(cut, pieces, by_model=True, account=account,
                            root_scope=root_scope, text_hi_open=True,
                            conn=conn)
    return tuple(CodexPeriodRow(key, found[key].totals, found[key].models)
                 for key in sorted(found))

# ── Codex accounting population (§5.4, §5.9) ───────────────────────────────

@dataclass(frozen=True)
class CodexUnit:
    """One element of a projected Codex accounting population: a whole
    contribution group of a complete slot (``n`` entries sharing root, path,
    conversation, 15-minute slot, account and model), or a single base row
    of a boundary slot (``n == 1``, ``session_id`` its own).

    Key fields carry the cold reader's values (``None`` for a NULL root or
    conversation, the stored account text, ``str(model)``); ``first`` and
    ``last`` are the ``(ts_us, id)`` witnesses; money lanes are exact."""

    root_key: "str | None"
    source_path: str
    path_absolute: bool
    conversation_key: "str | None"
    account_key: "str | None"
    model: str
    n: int
    first: "tuple[int, int]"
    last: "tuple[int, int]"
    tokens: "Mapping[str, int]"
    money: "Mapping[str, ExactSum]"
    fallback_priced: int
    session_id: "str | None" = None
    #: A compact rollup unit's cold encounter tie-break ``(conversation key
    #: text, entry id)``: those of the cold reader's first member at the
    #: unit's first instant, set when another unit of the population shares
    #: that instant and root (#862 FR-D2 F9). None: the unit's own
    #: conversation and first id.
    order: "tuple[str, int] | None" = None


def codex_unit_order(unit: CodexUnit) -> tuple:
    """A unit's cold encounter key ``(first ts, root, conversation, id)``."""
    tie = unit.order or (str(unit.conversation_key or ""), unit.first[1])
    return (unit.first[0], str(unit.root_key or ""), *tie)


_CODEX_UNIT_KEY_SQL = ("root_key, path_absolute, source_path,"
                       " conversation_key, account_key, model")


def _codex_key_value(text: Any) -> "str | None":
    return None if text is None or text == rm.UNKNOWN else str(text)


def _codex_model_value(text: Any) -> str:
    # The cold reader's ``str(row["model"])`` of a NULL model.
    return "None" if text is None or text == rm.UNKNOWN else str(text)


def codex_admission_sql(root_scope, root_column: str = "root_key",
                        absolute_column: str = "path_absolute",
                        ) -> "tuple[str, tuple]":
    """``codex_admitted`` as a SQL predicate over projection key columns
    (#862 F3 finding 1): under a recognized scope a row is admitted when its
    root is the unknown sentinel or a configured root, or its path is not
    absolute; without one, everything is. A reader appends it so an
    excluded root's rows are never fetched."""
    if root_scope is None or not root_scope.recognized_root_keys:
        return "", ()
    configured = tuple(sorted(str(k) for k in root_scope.configured_root_keys))
    marks = ", ".join("?" for _ in configured)
    clause = (f" AND ({root_column} = ? OR {absolute_column} = 0"
              + (f" OR {root_column} IN ({marks})" if configured else "")
              + ")")
    return clause, (rm.UNKNOWN, *configured)


def _codex_base_admission_sql(root_scope, root: str = "source_root_key",
                              path: str = "source_path",
                              ) -> "tuple[str, tuple]":
    """``codex_admitted`` over stored root and path values (a NULL root is
    the unknown root; a NULL or relative path is not absolute): the
    ``codex_session_entries`` columns by default, or any expressions
    yielding them (a refused-row bucket member's JSON fields)."""
    if root_scope is None or not root_scope.recognized_root_keys:
        return "", ()
    configured = tuple(sorted(str(k) for k in root_scope.configured_root_keys))
    marks = ", ".join("?" for _ in configured)
    return (f" AND ({root} IS NULL OR {root} = ?"
            f" OR {path} IS NULL"
            f" OR substr(CAST({path} AS TEXT), 1, 1) != '/'"
            + (f" OR {root} IN ({marks})" if configured else "")
            + ")"), (rm.UNKNOWN, *configured)


def _codex_straddles(first_us: int, last_us: int,
                     instants: "Sequence[int]") -> bool:
    """Whether some consumer splitting at an instant ``b`` splits members
    witnessed from ``first_us`` to ``last_us``. A half-open consumer
    (``[.., b)`` and ``[b, ..)``) splits them when ``first < b <= last``,
    an inclusive one (``ts <= b``, the quota milestones) when ``first <= b
    < last``; so a unit spanning more than one instant splits whenever a
    boundary lies in ``[first, last]`` (#862 FR-D2 F1), and one whose
    members share a single instant never does."""
    if first_us >= last_us:
        return False
    i = bisect.bisect_left(instants, first_us)
    return i < len(instants) and instants[i] <= last_us


def _codex_unit_from_row(row: Sequence[Any], *, root: Any, absolute: Any,
                         path: Any, conversation: Any, account: Any,
                         model: Any, offset: int) -> CodexUnit:
    n, tokens, money, first, last = _codex_row_totals(row, offset)
    return CodexUnit(
        root_key=_codex_key_value(root), source_path=str(path),
        path_absolute=bool(int(absolute)),
        conversation_key=_codex_key_value(conversation),
        account_key=_codex_key_value(account),
        model=_codex_model_value(model), n=n, first=first, last=last,
        tokens=tokens, money=money, fallback_priced=int(row[-2]))


def _codex_group_rows(c, pc: ProviderCut, key: Sequence[Any],
                      ) -> "Iterable[CodexUnit]":
    """The base rows of one contribution group ``(root, path, conversation,
    account, model, speed)`` between its witnesses ``key[6:8]``, as single
    units: its ``codex_entry_order`` members (one index range of the group's
    own key), each read by primary key and contributed by the projector's
    kernel. The rows of a group a consumer splits (#862 F3 finding 2)."""
    root, path, conversation, account, model, speed, lo, hi = key
    ids = [int(i) for (i,) in c.execute(
        "SELECT id FROM codex_entry_order WHERE generation = ?"
        " AND root_key = ? AND source_path = ? AND conversation_key = ?"
        " AND account_key = ? AND model = ? AND speed = ?"
        " AND ts_us >= ? AND ts_us <= ?" + _VISIBLE,
        (pc.generation, root, path, conversation, account, model, speed,
         lo, hi, pc.applied_seq, pc.applied_seq))]
    pricing = _pricing()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ", ".join("?" for _ in chunk)
        for row in c.execute(
                f"SELECT id, {', '.join(CODEX_OPERANDS)}"
                f" FROM codex_session_entries WHERE id IN ({marks})",
                tuple(chunk)):
            image = dict(zip(("id", *CODEX_OPERANDS), row))
            if not rm.codex_row_usable(image):
                continue
            ckey, m = rm.codex_contrib(image, pricing)
            yield CodexUnit(
                root_key=image["source_root_key"],
                source_path=str(image["source_path"]),
                path_absolute=bool(ckey.path_absolute),
                conversation_key=image["conversation_key"],
                account_key=image["account_key"], model=str(image["model"]),
                n=1, first=m.first, last=m.last, tokens=m.tokens,
                money=m.money, fallback_priced=m.fallback_priced,
                session_id=image["session_id"])


def codex_population(cut: Cut, window: Window, *,
                     boundaries: "Iterable[dt.datetime]" = (),
                     root_scope=None, rollup: bool = False, conn=None,
                     selector: str = "auto") -> "tuple[CodexUnit, ...]":
    """The Codex accounting population of ``window`` under ``root_scope``
    (§5.4), in the cold reader's encounter order ``(first ts, root,
    conversation, first id)``, as indivisible units wherever no consumer
    splits one and as base rows everywhere else.

    ``boundaries`` are the instants some consumer splits the population at
    (a cycle start, a budget period, the trailing day); every other split
    falls on a slot boundary (display-zone days and months, all whole
    quarter hours).

    #862 F3 (Amendment R5a): each reader is bounded by its own inputs.

    * ``rollup=True`` returns the aggregate views' population: one unit per
      admitted compact rollup key ``(account, slot, model, root, path
      absoluteness)`` of the window's complete slots (``source_path`` and
      conversation empty), read from ``accounting_rollup``; sessions behind an
      existing key add nothing.
    * ``rollup=False`` returns the membership views' population: one unit per
      contribution group, each sought by the index prefix of an admitted
      rollup key, so an excluded root's groups are never visited.

    Root admission is in the SQL of every read (finding 1). A unit a
    boundary splits (``_codex_straddles``: a boundary in ``[first, last]`` of
    a unit spanning more than one instant, so half-open and inclusive
    consumers alike see whole units, FR-D2 F1) descends: a rollup key to its
    groups, a group to its member rows through ``codex_entry_order``; every
    other unit of a boundary slot stays whole (finding 2). The window's
    partial edges are base rows by its own text and instant contract."""
    pc = _codex_cut(cut)
    plan = window.plan()
    complete = plan.complete_slots
    instants = sorted({to_us(b) for b in boundaries
                       if isinstance(b, dt.datetime)})
    admit_sql, admit_params = codex_admission_sql(root_scope)
    units: "list[CodexUnit]" = []
    #: index in ``units`` -> the stored rollup key of a whole rollup unit.
    whole: "dict[int, tuple]" = {}

    def groups_of(c, acct: str, slot: int, model: Any, speed: Any,
                  root: Any, absolute: Any) -> None:
        for row in c.execute(
                f"SELECT {_CODEX_UNIT_KEY_SQL}, {_CODEX_MEASURES_SQL}"
                " FROM accounting_contrib INDEXED BY"
                " idx_accounting_contrib_first"
                " WHERE generation = ? AND provider = 'codex'"
                " AND account_key = ? AND slot = ? AND model = ?"
                " AND speed = ? AND root_key = ? AND path_absolute = ?"
                + _VISIBLE,
                (pc.generation, acct, slot, model, speed, root, absolute,
                 pc.applied_seq, pc.applied_seq)):
            first_us, last_us = int(row[7]), int(row[9])
            if instants and _codex_straddles(first_us, last_us, instants):
                units.extend(_codex_group_rows(
                    c, pc, (row[0], row[2], row[3], row[4], row[5], speed,
                            first_us, last_us)))
                continue
            units.append(_codex_unit_from_row(
                row, root=row[0], absolute=row[1], path=row[2],
                conversation=row[3], account=row[4], model=row[5],
                offset=6))

    with reading(cut, conn) as c:
        from _cctally_cache import _require_codex_service_tier
        _require_codex_service_tier(c, speed=selector)
        if complete:
            for acct in _codex_accounts(c, pc, None, complete):
                for row in c.execute(
                        "SELECT slot, model, speed, root_key, path_absolute,"
                        f" {_CODEX_MEASURES_SQL} FROM accounting_rollup"
                        " WHERE generation = ? AND provider = 'codex'"
                        " AND account_key = ? AND slot >= ? AND slot < ?"
                        + admit_sql + _VISIBLE,
                        (pc.generation, acct, complete.start, complete.stop,
                         *admit_params, pc.applied_seq, pc.applied_seq)):
                    slot, model, speed, root, absolute = row[:5]
                    if not rollup:
                        groups_of(c, acct, slot, model, speed, root, absolute)
                        continue
                    first_us, last_us = int(row[6]), int(row[8])
                    if instants and _codex_straddles(first_us, last_us,
                                                     instants):
                        groups_of(c, acct, slot, model, speed, root, absolute)
                        continue
                    whole[len(units)] = (acct, slot, model, speed, root,
                                         absolute)
                    units.append(_codex_unit_from_row(
                        row, root=root, absolute=absolute, path="",
                        conversation=rm.UNKNOWN, account=acct, model=model,
                        offset=5))
        for edge in plan.edges:
            for image, key, m in _codex_edge_entries(
                    c, window, edge, None, root_scope):
                units.append(CodexUnit(
                    root_key=image["source_root_key"],
                    source_path=str(image["source_path"]),
                    path_absolute=bool(key.path_absolute),
                    conversation_key=image["conversation_key"],
                    account_key=image["account_key"],
                    model=str(image["model"]), n=1, first=m.first,
                    last=m.last, tokens=m.tokens, money=m.money,
                    fallback_priced=m.fallback_priced,
                    session_id=image["session_id"]))
        # #862 FR-D2 F9: a whole rollup unit carries no conversation, so where
        # another unit shares its first instant and root, the cold order's
        # tie-break is read: the least ``(conversation, first id)`` of the
        # key's contribution groups first witnessed at that instant (one
        # seek of ``idx_accounting_contrib_first`` per tied unit).
        instants: "dict[tuple, int]" = {}
        for unit in units:
            tie = (unit.first[0], str(unit.root_key or ""))
            instants[tie] = instants.get(tie, 0) + 1
        for index, key in sorted(whole.items()):
            unit = units[index]
            if instants[(unit.first[0], str(unit.root_key or ""))] < 2:
                continue
            acct, slot, model, speed, root, absolute = key
            found = [(str(_codex_key_value(conversation) or ""), int(first))
                     for conversation, first in c.execute(
                "SELECT conversation_key, first_id FROM accounting_contrib"
                " INDEXED BY idx_accounting_contrib_first"
                " WHERE generation = ? AND provider = 'codex'"
                " AND account_key = ? AND slot = ? AND model = ?"
                " AND speed = ? AND root_key = ? AND path_absolute = ?"
                " AND first_ts = ?" + _VISIBLE,
                (pc.generation, acct, slot, model, speed, root, absolute,
                 unit.first[0], pc.applied_seq, pc.applied_seq))]
            if found:
                units[index] = _replace(unit, order=min(found))
    units.sort(key=codex_unit_order)
    return tuple(units)


def codex_entry_session_ids(cut: Cut, ids: "Iterable[int]", *, conn=None,
                            ) -> "dict[int, str | None]":
    """``session_id`` of each given ``codex_session_entries`` id (a group's
    first witness), one primary-key seek per id."""
    wanted = sorted({int(i) for i in ids})
    found: "dict[int, str | None]" = {}
    with reading(cut, conn) as c:
        for i in range(0, len(wanted), 500):
            chunk = wanted[i:i + 500]
            marks = ", ".join("?" for _ in chunk)
            for entry_id, session_id in c.execute(
                    "SELECT id, session_id FROM codex_session_entries"
                    f" WHERE id IN ({marks})", tuple(chunk)):
                found[int(entry_id)] = session_id
    return found


def codex_lacks_session_identity(cut: Cut, window: Window, *,
                                 conn=None) -> bool:
    """Whether some Codex row whose stored timestamp text may lie in
    ``window`` (whole-second bounds widened outward, a superset of every
    spelling) has an empty ``session_id`` or ``source_path``: a row the cold
    accounting adapter refuses (``SourceCapabilityUnavailable``) wherever
    the build converts it, while a projected unit names a whole rollout
    segment by its first id (#862 FR-D2 F8). One seek of each column's
    index on the empty value (the ``+`` keeps the planner off the timestamp
    index), visiting only such rows."""
    lo, hi = rm.outward_text_bounds(window.start_us, window.end_us)
    with reading(cut, conn) as c:
        for column in ("session_id", "source_path"):
            if c.execute(
                    "SELECT 1 FROM codex_session_entries"
                    f" WHERE {column} = '' AND +timestamp_utc >= ?"
                    " AND +timestamp_utc <= ? LIMIT 1",
                    (lo, hi)).fetchone() is not None:
                return True
    return False


@dataclass(frozen=True)
class CodexIdentityClass:
    """One accounting identity's metadata class (``codex_metadata_class``):
    the qualified reader's health decision, the projector's project
    attribution, and the merged ``cwd``/``git_json`` it attributed from (a
    reader resolves those again when the attribution must follow a
    filesystem regroup the feed cannot see, #1059)."""

    health_class: str
    project_key: "str | None"
    project_label: "str | None"
    cwd: "str | None" = None
    git_json: "str | None" = None


def codex_identity_classes(cut: Cut,
                           identities: "Iterable[tuple[Any, Any, str]]", *,
                           conn=None,
                           ) -> "dict[tuple[Any, Any, str], CodexIdentityClass]":
    """The metadata class of each ``(root, conversation, path)`` identity
    (cold values, ``None`` for NULL) visible at the cut; an identity with no
    class row is absent."""
    import json
    pc = _codex_cut(cut)
    found: "dict[tuple[Any, Any, str], CodexIdentityClass]" = {}
    with reading(cut, conn) as c:
        for identity in sorted(set(identities), key=lambda k: (
                str(k[0] or ""), str(k[1] or ""), str(k[2]))):
            root, conversation, path = identity
            row = c.execute(
                "SELECT health_class, project_key, label_inputs"
                " FROM codex_metadata_class WHERE generation = ?"
                " AND root_key = ? AND conversation_key = ?"
                " AND source_path = ?" + _VISIBLE,
                (pc.generation, rm.UNKNOWN if root is None else str(root),
                 rm.UNKNOWN if conversation is None else str(conversation),
                 str(path), pc.applied_seq, pc.applied_seq)).fetchone()
            if row is None:
                continue
            inputs: "dict[str, Any]" = {}
            if row[2] is not None:
                try:
                    decoded = json.loads(bytes(row[2]).decode("utf-8"))
                except (ValueError, AttributeError):
                    decoded = None
                if isinstance(decoded, dict):
                    inputs = decoded
            found[identity] = CodexIdentityClass(
                str(row[0]), _codex_key_value(row[1]), inputs.get("label"),
                inputs.get("cwd"), inputs.get("git_json"))
    return found


#: The metadata classes whose entries the qualified reader refuses or cannot
#: attribute: ``missing`` (no conversation key, or neither a thread nor an
#: inherited alias) and ``malformed`` (an undecodable field the resolver
#: consults). Both carry the unknown project key.
CODEX_UNQUALIFIED_CLASSES = ("missing", "malformed")


def codex_unqualified_entries(cut: Cut, window: Window, *, root_scope=None,
                              conn=None) -> int:
    """How many entries of ``window`` belong to an accounting identity of an
    unqualified class (``CODEX_UNQUALIFIED_CLASSES``), under ``root_scope``:
    the detail-horizon probe's verdict count (#862 T10 item 3), read from the
    projections. The identities come from ``codex_metadata_class``'s
    project-and-activity index (unqualified identities only, so a healthy
    store reads one empty range); each identity's complete slots are one
    ``accounting_contrib`` seek and the window's partial edges one base-row
    read shared by all of them. Work scales with the unqualified identities
    and their groups, never with the window's entries."""
    pc = _codex_cut(cut)
    plan = window.plan()
    complete = plan.complete_slots
    total = 0
    # #862 FR-D2 F6: root admission in the SQL, so an excluded root's
    # unqualified identities are never fetched (the stored path's
    # absoluteness is ``rm.path_absolute``'s test).
    admit_sql, admit_params = codex_admission_sql(
        root_scope, absolute_column="(substr(source_path, 1, 1) = '/')")
    with reading(cut, conn) as c:
        identities = [
            (str(root), str(conversation), str(path))
            for root, conversation, path in c.execute(
                "SELECT root_key, conversation_key, source_path"
                " FROM codex_metadata_class WHERE generation = ?"
                " AND project_key = ? AND last_ts_us >= ?"
                " AND first_ts_us <= ?"
                " AND health_class IN ('missing', 'malformed')" + admit_sql
                + _VISIBLE,
                (pc.generation, rm.UNKNOWN, window.start_us, window.end_us,
                 *admit_params, pc.applied_seq, pc.applied_seq))]
        if not identities:
            return 0
        if complete:
            for root, conversation, path in identities:
                (n,) = c.execute(
                    "SELECT COALESCE(SUM(n), 0) FROM accounting_contrib"
                    " WHERE generation = ? AND provider = 'codex'"
                    " AND root_key = ? AND path_absolute = ?"
                    " AND source_path = ? AND conversation_key = ?"
                    " AND slot >= ? AND slot < ?" + _VISIBLE,
                    (pc.generation, root, rm.path_absolute(path), path,
                     conversation, complete.start, complete.stop,
                     pc.applied_seq, pc.applied_seq)).fetchone()
                total += int(n)
        wanted = set(identities)
        for edge in plan.edges:
            for _image, key, _m in _codex_edge_entries(
                    c, window, edge, None, root_scope):
                if (key.root_key, key.conversation_key,
                        key.source_path) in wanted:
                    total += 1
    return total


def codex_refused_entries(cut: Cut, window: Window, *, root_scope=None,
                          conn=None) -> "dict[str, int]":
    """The Codex rows of ``window``'s text range that the cold parsers
    refuse (``rm.codex_row_usable``), under ``root_scope``, counted by the
    reason the cold health partitions file each under (#862 T10 I5e):
    ``missing_key`` (no conversation key), ``missing_join`` (neither a thread
    nor an inherited alias) or ``malformed`` (a refused operand of a joined
    row). A refused row never reaches a contribution, so these are exactly
    the rows a projected partition would otherwise miss.

    The window's text range ``[lo, hi)`` (the cold ``timestamp_utc >= lo AND
    < hi`` predicate) is read as the ``CODEX_REFUSED_BUCKET_KIND`` counts of
    every hour bucket it holds whole, plus the ``CODEX_REFUSED_KIND`` rows of
    the at most two buckets it holds in part (the hours of ``lo`` and
    ``hi``), each of those rows' identity read from its base row. The reason
    depends only on a row's identity ``(root, conversation, path)``, so it is
    decided once per identity by the cold partitions' own join predicate.
    Work scales with the window's hours and refused identities and with the
    refused rows of its two partial hours, never with the refused rows of
    the hours it holds whole (FR-B, review Q2(d))."""
    from _cctally_source_analytics import (
        _CODEX_DETAIL_PROBE_JOIN_LEGACY_SQL, _CODEX_DETAIL_PROBE_JOIN_SQL,
        _supports_native_file_aliases)
    counts = {"missing_key": 0, "missing_join": 0, "malformed": 0}
    identities = codex_refused_identities(cut, window, root_scope=root_scope,
                                          conn=conn)
    if not identities:
        return counts
    with reading(cut, conn) as c:
        join = (_CODEX_DETAIL_PROBE_JOIN_SQL if _supports_native_file_aliases(c)
                else _CODEX_DETAIL_PROBE_JOIN_LEGACY_SQL)
        for (root, conversation, path), n in sorted(
                identities.items(), key=lambda item: repr(item[0])):
            # The cold partitions' classification of one entry of this
            # identity: the identity as a one-row ``entries`` relation under
            # the same thread join and predicate.
            for (reason,) in c.execute(
                    "WITH entries (source_root_key, source_path,"
                    " conversation_key) AS (VALUES (?, ?, ?))"
                    " SELECT CASE WHEN entries.conversation_key IS NULL"
                    " OR entries.conversation_key = '' THEN 'missing_key'"
                    f" WHEN ({join}) THEN 'missing_join'"
                    " ELSE 'malformed' END"
                    " FROM entries"
                    " LEFT JOIN codex_conversation_threads AS threads"
                    " ON threads.conversation_key = entries.conversation_key"
                    " AND threads.source_root_key = entries.source_root_key",
                    (root, path, conversation)):
                counts[str(reason)] += n
    return counts


def codex_refused_identities(cut: Cut, window: Window, *, root_scope=None,
                             conn=None,
                             ) -> "dict[tuple[Any, Any, Any], int]":
    """The base-row identities ``(root, conversation, path)`` (stored values,
    ``None`` for NULL) of the refused Codex rows in ``window``'s text range
    under ``root_scope``, with their row counts: the reads
    ``codex_refused_entries`` classifies, by the same bucket rule (whole
    hour buckets from their counts, the at most two partial hours row by
    row). A request route that cannot serve a refused row a cold read
    would select reads that scope cold (§5.8)."""
    if window.text is None or not window.text_hi_open:
        raise ValueError("codex_refused_entries needs a half-open text window")
    pc = _codex_cut(cut)
    lo, hi = window.text
    if not lo < hi:
        return {}
    width = rm.REFUSED_BUCKET_CHARS
    identities: "dict[tuple[Any, Any, Any], int]" = {}

    def add(identity: "tuple[Any, Any, Any]", n: int) -> None:
        identities[identity] = identities.get(identity, 0) + n

    # #862 FR-D2 F6: root admission in the SQL of both reads, over the
    # bucket member's identity fields and the base row's columns, so an
    # excluded root's refused identities are never fetched.
    member_sql, member_params = _codex_base_admission_sql(
        root_scope, root="json_extract(member_key, '$[0]')",
        path="json_extract(member_key, '$[2]')")
    base_sql, base_params = _codex_base_admission_sql(root_scope)
    with reading(cut, conn) as c:
        # Buckets held whole: a full-width bucket ``b >= lo`` whose texts all
        # sort below ``hi`` (``hi`` does not start with it), or a shorter
        # text (its own bucket) inside ``[lo, hi)``.
        for bucket, member, n in c.execute(
                "SELECT scope_key, member_key, n FROM accounting_membership"
                " WHERE generation = ? AND kind = ? AND scope_key >= ?"
                " AND scope_key < ? AND n > 0" + member_sql + _VISIBLE,
                (pc.generation, rm.CODEX_REFUSED_BUCKET_KIND, lo, hi,
                 *member_params, pc.applied_seq, pc.applied_seq)):
            if len(bucket) == width and hi.startswith(bucket):
                continue  # the hour of ``hi``: held in part, below
            add(rm.refused_identity_parts(member), int(n))
        # Buckets held in part: the hour of ``lo`` when ``lo`` falls inside
        # it, and the hour of ``hi``; each read row by row over its piece of
        # ``[lo, hi)``.
        partial: "dict[str, tuple[str, str]]" = {}
        for bound in (lo, hi):
            bucket = rm.refused_bucket(bound)
            if len(bucket) == width and bucket < bound:
                upper = rm.refused_bucket_upper(bucket)
                piece_lo = max(lo, bucket)
                piece_hi = hi if upper is None else min(hi, upper)
                if piece_lo < piece_hi:
                    partial[bucket] = (piece_lo, piece_hi)
        ids: "set[int]" = set()
        for piece_lo, piece_hi in partial.values():
            ids.update(int(member) for (member,) in c.execute(
                "SELECT member_key FROM accounting_membership"
                " WHERE generation = ? AND kind = ? AND scope_key >= ?"
                " AND scope_key < ? AND n > 0" + _VISIBLE,
                (pc.generation, rm.CODEX_REFUSED_KIND, piece_lo, piece_hi,
                 pc.applied_seq, pc.applied_seq)))
        ordered = sorted(ids)
        for i in range(0, len(ordered), 500):
            chunk = ordered[i:i + 500]
            marks = ", ".join("?" for _ in chunk)
            for root, path, conversation in c.execute(
                    "SELECT source_root_key, source_path, conversation_key"
                    " FROM codex_session_entries"
                    f" WHERE id IN ({marks})"
                    " AND timestamp_utc >= ? AND timestamp_utc < ?"
                    + base_sql, (*chunk, lo, hi, *base_params)):
                add((root, conversation, path), 1)
    return identities


def codex_window_identities(cut: Cut, lo_us: int, hi_us: int, *,
                            conn=None,
                            ) -> "list[tuple[str | None, str | None, str]]":
    """The accounting identities ``(root, conversation, path)`` (cold values,
    ``None`` for NULL) whose activity ``[first_ts_us, last_ts_us]`` overlaps
    ``[lo_us, hi_us]``: the windowed identity enumeration of a Codex project
    detail (§5.8).

    The stored ``project_key`` is not a filter: it was decided at event
    time, and a #1059 filesystem regroup moves the live resolution with no
    cache event, so the caller resolves every identity again. It is only
    the index's leading key, skipped one value at a time (one seek per
    distinct stored key), so that within each key the activity range is an
    index range: an identity whose activity ended before the window is
    never visited."""
    pc = _codex_cut(cut)
    found: "list[tuple[str | None, str | None, str]]" = []
    with reading(cut, conn) as c:
        project: "str | None" = None
        while True:
            row = c.execute(
                "SELECT project_key FROM codex_metadata_class"
                " INDEXED BY idx_codex_metadata_class_project"
                " WHERE generation = ?"
                + ("" if project is None else " AND project_key > ?")
                + " ORDER BY project_key LIMIT 1",
                (pc.generation,) if project is None
                else (pc.generation, project)).fetchone()
            if row is None:
                break
            project = str(row[0])
            for root, conversation, path in c.execute(
                    "SELECT root_key, conversation_key, source_path"
                    " FROM codex_metadata_class"
                    " INDEXED BY idx_codex_metadata_class_project"
                    " WHERE generation = ? AND project_key = ?"
                    " AND last_ts_us >= ? AND first_ts_us <= ?" + _VISIBLE,
                    (pc.generation, project, int(lo_us), int(hi_us),
                     pc.applied_seq, pc.applied_seq)):
                found.append((_codex_key_value(root),
                              _codex_key_value(conversation), str(path)))
    return found


def codex_identity_entry_ids(cut: Cut,
                             identity: "tuple[Any, Any, str]",
                             lo_us: int, hi_us: int, *,
                             conn=None) -> "list[int]":
    """The ids of the entries of one accounting identity ``(root,
    conversation, path)`` (cold values) with ``lo_us <= ts_us <= hi_us``:
    its contribution groups over the slots covering the range (one
    ``accounting_contrib`` prefix seek), then each group's members by a
    time-range seek in ``codex_entry_order``, so no entry of the identity
    outside the range is visited (§5.8)."""
    pc = _codex_cut(cut)
    root, conversation, path = identity
    root_s = rm.UNKNOWN if root is None else str(root)
    conversation_s = rm.UNKNOWN if conversation is None else str(conversation)
    ids: "list[int]" = []
    with reading(cut, conn) as c:
        groups = c.execute(
            "SELECT DISTINCT account_key, model, speed FROM accounting_contrib"
            " WHERE generation = ? AND provider = 'codex' AND root_key = ?"
            " AND path_absolute = ? AND source_path = ?"
            " AND conversation_key = ? AND slot >= ? AND slot < ?" + _VISIBLE,
            (pc.generation, root_s, rm.path_absolute(path), str(path),
             conversation_s, rm.slot_of(int(lo_us)),
             rm.slot_of(int(hi_us)) + 1, pc.applied_seq,
             pc.applied_seq)).fetchall()
        for account, model, speed in groups:
            ids.extend(int(i) for (i,) in c.execute(
                "SELECT id FROM codex_entry_order WHERE generation = ?"
                " AND root_key = ? AND source_path = ? AND conversation_key = ?"
                " AND account_key = ? AND model = ? AND speed = ?"
                " AND ts_us >= ? AND ts_us <= ?" + _VISIBLE,
                (pc.generation, root_s, str(path), conversation_s, account,
                 model, speed, int(lo_us), int(hi_us), pc.applied_seq,
                 pc.applied_seq)))
    return ids


def codex_alias_threads(cut: Cut, root: str, native: str, *, conn=None,
                        ) -> "list[tuple[Any, Any, Any, Any]]":
    """The threads sharing ``(root, native thread id)``: ``(last_seen_utc,
    conversation_key, cwd blob, git_json blob)`` of each, from the
    ``codex_thread_alias`` membership at the cut (the base threads table
    has no ``(root, native)`` index), each read by its primary key."""
    pc = _codex_cut(cut)
    found = []
    with reading(cut, conn) as c:
        for (conversation,) in c.execute(
                "SELECT member_key FROM accounting_membership"
                " WHERE generation = ? AND kind = 'codex_thread_alias'"
                " AND scope_key = ? AND n > 0" + _VISIBLE,
                (pc.generation, f"{root}\x1f{native}", pc.applied_seq,
                 pc.applied_seq)).fetchall():
            row = c.execute(
                "SELECT last_seen_utc, conversation_key, CAST(cwd AS BLOB),"
                " CAST(git_json AS BLOB) FROM codex_conversation_threads"
                " WHERE conversation_key = ? AND source_root_key = ?"
                " AND native_thread_id = ?",
                (conversation, root, native)).fetchone()
            if row is not None:
                found.append(tuple(row))
    return found


def codex_metadata_scope(cut: Cut, paths: "Iterable[tuple[Any, str]]", *,
                         sessions: "Iterable[tuple[str, str]]" = (),
                         spellings: "Iterable[str]" = (), conn=None,
                         ) -> "tuple[tuple[str, ...], tuple[str, ...]]":
    """The thread rows (conversation keys) and file-alias rows (paths) from
    which the conversation-metadata path map of ``paths`` is decided exactly
    as the whole-table read decides it (#862 T10 item 2).

    ``paths`` are the published population's ``(root, path)`` identities;
    ``sessions`` the ``(root, session id)`` pairs whose session rows look an
    item up by native thread id or accounting session (the
    ``codex_session_path`` membership: each path holding an entry of the
    session or a file alias whose last session it is), and ``spellings``
    the path spellings they
    look an item up by (the session-row fallback). The closure: every thread
    and file alias at a wanted path; every thread and file alias whose native
    id is a wanted session; then every thread of each wanted file alias's
    native id together with every thread at that thread's own path, because
    the path map inherits from the first thread at each path. Native-id
    lookups read the ``codex_thread_alias`` membership at the cut (the base
    threads table has no ``(root, native)`` index) and the files table's
    ``(root, last native id)`` index; nothing enumerates either table."""
    pc = _codex_cut(cut)
    wanted: "set[tuple[str, str]]" = {
        (str(root), str(path)) for root, path in paths if root and path}
    with reading(cut, conn) as c:
        def native_threads(root: str, native: str) -> "list[tuple[str, str]]":
            found = []
            for (conversation,) in c.execute(
                    "SELECT member_key FROM accounting_membership"
                    " WHERE generation = ? AND kind = 'codex_thread_alias'"
                    " AND scope_key = ? AND n > 0" + _VISIBLE,
                    (pc.generation, f"{root}\x1f{native}", pc.applied_seq,
                     pc.applied_seq)):
                row = c.execute(
                    "SELECT source_path FROM codex_conversation_threads"
                    " WHERE conversation_key = ? AND source_root_key = ?",
                    (conversation, root)).fetchone()
                if row is not None:
                    found.append((root, str(row[0])))
            return found

        for root, session in sorted(set(sessions)):
            if not root or not session:
                continue
            wanted.update(native_threads(str(root), str(session)))
            # The accounting-session matches (I5e): every path holding an
            # entry of the session (a thread there whose earliest entry
            # carries it) or a file alias whose last session it is.
            wanted.update(
                (str(root), str(path)) for (path,) in c.execute(
                    "SELECT member_key FROM accounting_membership"
                    " WHERE generation = ? AND kind = ? AND scope_key = ?"
                    " AND n > 0" + _VISIBLE,
                    (pc.generation, rm.CODEX_SESSION_PATH_KIND,
                     f"{root}\x1f{session}", pc.applied_seq,
                     pc.applied_seq)))
            wanted.update(
                (str(root), str(path)) for (path,) in c.execute(
                    "SELECT path FROM codex_session_files"
                    " WHERE source_root_key = ? AND last_native_thread_id = ?",
                    (str(root), str(session))))
        for spelling in sorted(set(spellings)):
            wanted.update(
                (str(root), str(spelling)) for (root,) in c.execute(
                    "SELECT source_root_key FROM codex_conversation_threads"
                    " WHERE source_path = ?", (spelling,)) if root)
            wanted.update(
                (str(root), str(spelling)) for (root,) in c.execute(
                    "SELECT source_root_key FROM codex_session_files"
                    " WHERE path = ?", (spelling,)) if root)
        files: "dict[str, tuple]" = {}
        for root, path in sorted(wanted):
            row = c.execute(
                "SELECT source_root_key, last_native_thread_id"
                " FROM codex_session_files WHERE path = ?", (path,)
            ).fetchone()
            if row is not None:
                files[path] = row
        inherited: "set[tuple[str, str]]" = set()
        for path, (root, native) in sorted(files.items(),
                                            key=lambda item: item[0]):
            if (isinstance(root, str) and root and isinstance(native, str)
                    and native and (root, path) in wanted):
                inherited.update(native_threads(root, native))
        wanted |= inherited
        threads: "set[str]" = set()
        for root, path in sorted(wanted):
            threads.update(str(conversation) for (conversation,) in c.execute(
                "SELECT conversation_key FROM codex_conversation_threads"
                " WHERE source_path = ? AND source_root_key = ?",
                (path, root)))
            if path not in files:
                row = c.execute(
                    "SELECT source_root_key, last_native_thread_id"
                    " FROM codex_session_files WHERE path = ?", (path,)
                ).fetchone()
                if row is not None:
                    files[path] = row
    return tuple(sorted(threads)), tuple(sorted(files))


def codex_budget_spend(cut: Cut, start: dt.datetime, end: dt.datetime, *,
                       speed: str, account: "str | None" = None,
                       root_scope=None, conn=None) -> ExactSum:
    """The exact Codex spend at ``speed`` over ``[start, end)`` on the
    parsed instant (the budget's frozen cost events, §5.4 *Rolling budgets
    without retained events*), under ``root_scope``."""
    if end <= start:
        return ExactSum()
    totals = codex_window(cut, Window.half_open(start, end), account=account,
                          root_scope=root_scope, conn=conn, speed=speed).totals
    return totals.money.get(speed, ExactSum())

# ── Codex quota crossings (§5.4 H9) ─────────────────────────────────────────

#: The token lanes a crossing marginal carries.
#: Money lanes no crossing publishes (the cache-report saving, kernel 3).
_CROSSING_SKIPPED_LANES = frozenset(rm.CODEX_CACHE_SAVED_LANES.values())
CROSSING_TOKEN_LANES = ("input", "cached_input", "output", "reasoning_output",
                        "reported_total")


def _codex_row_by_id(conn, entry_id: int) -> "dict[str, Any] | None":
    row = conn.execute(
        f"SELECT id, {', '.join(CODEX_OPERANDS)} FROM codex_session_entries"
        " WHERE id = ?", (entry_id,)).fetchone()
    return None if row is None else dict(zip(("id", *CODEX_OPERANDS), row))


def crossing_interval(conn, generation: int, root_key: str, partition: str,
                      lo, hi, *, at: "int | None" = None,
                      pricing: "rm.PricingKernels | None" = None,
                      ) -> "tuple[dict[str, int], dict[str, ExactSum]]":
    """Tokens and exact money of ``root_key``'s Codex entries in
    ``partition`` (``rm.crossing_partition_accounts``) whose physical tuple
    ``(ts_us, source_path, line_offset)`` lies in ``(lo, hi]`` (``lo=None``:
    unbounded below), from the projection rows visible at ``at`` (None: the
    open rows, the owner's view): complete slots from ``accounting_rollup``
    and each partial slot from ``codex_entry_order``'s root-wide or
    account-qualified time index, decided by the exact tuple comparison and
    priced by the projector's own kernel. Read-only."""
    pricing = pricing or _pricing()
    if at is None:
        visible, vargs = " AND v_to IS NULL", ()
    else:
        visible, vargs = _VISIBLE, (at, at)
    tokens: "dict[str, int]" = {}
    money: "dict[str, ExactSum]" = {}

    def add(found_tokens, found_money):
        for lane, value in found_tokens.items():
            tokens[lane] = tokens.get(lane, 0) + int(value)
        for lane, value in found_money.items():
            if lane in _CROSSING_SKIPPED_LANES:
                continue
            money[lane] = money.get(lane, ExactSum()) + value

    accounts = rm.crossing_partition_accounts(partition)
    lo_ts = None if lo is None else int(lo[0])
    hi_ts = int(hi[0])
    first_slot = None if lo_ts is None else rm.slot_of(lo_ts) + 1
    last_slot = rm.slot_of(hi_ts) - 1
    if accounts is not None:
        rollup_accounts = accounts
    elif first_slot is not None:
        # #862 FR-D2 F5: only the accounts present on the interval's days.
        rollup_accounts = _codex_day_accounts(conn, generation, first_slot,
                                              last_slot, visible, vargs)
    else:
        # Unbounded below: every account the rollup carries.
        found, previous = [], ""
        while True:
            row = conn.execute(
                "SELECT MIN(account_key) FROM accounting_rollup"
                " WHERE generation = ? AND provider = 'codex'"
                " AND account_key > ?" + visible,
                (generation, previous, *vargs)).fetchone()
            if row is None or row[0] is None:
                break
            found.append(row[0])
            previous = row[0]
        rollup_accounts = tuple(found)
    for account in rollup_accounts:
        for row in conn.execute(
                f"SELECT {_CODEX_MEASURES_SQL} FROM accounting_rollup"
                " WHERE generation = ? AND provider = 'codex'"
                " AND account_key = ? AND slot <= ?"
                + ("" if first_slot is None else " AND slot >= ?")
                + " AND root_key = ?" + visible,
                (generation, account, last_slot,
                 *(() if first_slot is None else (first_slot,)), root_key,
                 *vargs)):
            _n, found_tokens, found_money, _f, _l = _codex_row_totals(row)
            add(found_tokens, found_money)
    if lo_ts is not None and rm.slot_of(lo_ts) == rm.slot_of(hi_ts):
        edges = [(lo_ts, hi_ts)]
    else:
        edges = []
        if lo_ts is not None:
            edges.append((lo_ts, (rm.slot_of(lo_ts) + 1) * _SLOT_US - 1))
        edges.append((rm.slot_of(hi_ts) * _SLOT_US, hi_ts))
    seen: "set[int]" = set()
    for edge_lo, edge_hi in edges:
        if accounts is None:
            reads = [conn.execute(
                "SELECT ts_us, source_path, line_offset, id"
                " FROM codex_entry_order WHERE generation = ? AND root_key = ?"
                " AND ts_us >= ? AND ts_us <= ?" + visible,
                (generation, root_key, edge_lo, edge_hi, *vargs))]
        else:
            reads = [conn.execute(
                "SELECT ts_us, source_path, line_offset, id"
                " FROM codex_entry_order WHERE generation = ? AND root_key = ?"
                " AND account_key = ? AND ts_us >= ? AND ts_us <= ?"
                + visible,
                (generation, root_key, account, edge_lo, edge_hi, *vargs))
                for account in accounts]
        for cursor in reads:
            for ts_us, path, offset, entry_id in cursor.fetchall():
                physical = (int(ts_us), str(path), int(offset))
                if entry_id in seen:
                    continue
                if lo is not None and not physical > tuple(lo):
                    continue
                if not physical <= tuple(hi):
                    continue
                seen.add(int(entry_id))
                base = _codex_row_by_id(conn, int(entry_id))
                if base is None:
                    continue
                _key, measures = rm.codex_contrib(base, pricing)
                add(measures.tokens, measures.money)
    return tokens, money


@dataclass(frozen=True)
class CrossingRow:
    """One crossing's marginal: integer token lanes and exact money lanes
    over ``(previous end, end]``; ``stored`` when it was the maintained
    marginal (else computed from slots and edges at the cut)."""

    key: str
    end: "tuple[int, str, int]"
    stored: bool
    tokens: "Mapping[str, int]"
    money: "Mapping[str, ExactSum]"


def codex_crossings(cut: Cut, block: "rm.CrossingBlock", partition: str, *,
                    conn=None, speed: str = "auto") -> "tuple[CrossingRow, ...] | None":
    """The marginals of ``block``'s crossings in ``partition`` at the cut
    (§5.4 H9), in the block's percent order, or None when the stored model
    cannot represent the ladder (``rm.crossing_representable``).

    A crossing is served from its maintained marginal when the stored
    ladder, visible at the cut, holds it with the same end and with the
    same end before it (its stored interval is then exactly the requested
    one); otherwise its interval is computed from complete slots and edges,
    read-only. So a ladder the owner has not yet stored (or a crossing just
    inserted before a stored one) is still exact; the caller hands the
    owner the ladders that were not fully stored. Never reads base rows
    beyond the partial-slot edges of the computed intervals."""
    if not rm.crossing_representable(block):
        return None
    pc = _codex_cut(cut)
    with reading(cut, conn) as c:
        from _cctally_cache import _require_codex_service_tier
        _require_codex_service_tier(c, speed=speed)
        stored_end: "dict[str, tuple]" = {}
        stored_pred: "dict[str, tuple | None]" = {}
        stored_values: "dict[str, tuple]" = {}
        previous = None
        for row in c.execute(
                "SELECT crossing_key, end_ts_us, end_source_path,"
                " end_line_offset, input_tokens, cached_input_tokens,"
                " output_tokens, reasoning_output_tokens,"
                " reported_total_tokens, money"
                " FROM codex_crossing_marginals WHERE generation = ?"
                " AND block_key = ? AND partition_key = ?" + _VISIBLE
                + " ORDER BY end_ts_us, end_source_path, end_line_offset,"
                " crossing_key",
                (pc.generation, block.block_key, partition, pc.applied_seq,
                 pc.applied_seq)):
            end = (int(row[1]), str(row[2]), int(row[3]))
            stored_end[row[0]] = end
            stored_pred[row[0]] = previous
            stored_values[row[0]] = (
                {lane: _load_token(row[4 + i])
                 for i, lane in enumerate(CROSSING_TOKEN_LANES)},
                rm.decode_lanes(row[9]))
            previous = end
        out = []
        previous = tuple(block.opening)
        for key, end in block.crossings:
            end = tuple(end)
            if stored_end.get(key) == end and stored_pred.get(key) == previous:
                tokens, money = stored_values[key]
                out.append(CrossingRow(key, end, True, tokens, money))
            else:
                tokens, money = crossing_interval(
                    c, pc.generation, block.root_key, partition, previous,
                    end, at=pc.applied_seq)
                money = {lane: money.get(lane, ExactSum())
                         for lane in rm.CODEX_MONEY_LANES}
                out.append(CrossingRow(key, end, False, {
                    lane: int(tokens.get(lane, 0))
                    for lane in CROSSING_TOKEN_LANES}, money))
            previous = end
    return tuple(out)

# ── Codex read-scope verdicts (§5.4 Codex root eligibility) ─────────────────

#: The no-lag gate's verdicts (``_cctally_cache._codex_read_scope_verdict``).
WITHHOLD, LAG, STALE = "withhold", "lag", "stale"


@dataclass(frozen=True)
class Verdicts:
    """One reader's no-lag gate verdict over its own pinned witness."""

    verdict: str

    @property
    def lags(self) -> bool:
        """``codex_read_scope_lags``: the reader reads under no scope."""
        return self.verdict != WITHHOLD


def read_scope_verdicts(cut: Cut, witness, *, conn=None) -> Verdicts:
    """The no-lag gate of ``_codex_read_scope_verdict`` for one reader.

    ``witness`` is the reader's ``CodexReadScopeEvidence`` (its scope, its
    pinned discovery and its retired-cursor witness); candidates are re-read
    on the cut's snapshot as ``codex_read_scope_lags`` does. Verdicts are
    per reader and never stored: two readers at one head with different
    witnesses get their own answers (§5.4).

    The rules are the cold gate's, read differently: the retired roots'
    cursors are read once (bounded by the retired copies, fixed per root
    configuration), and each pending rollout's own current cursor is one
    primary-key lookup by its logical path, so the configured roots'
    cursors (the history the cold gate reads whenever any rollout is
    pending) are never enumerated."""
    import _cctally_cache as cache
    with reading(cut, conn) as c:
        candidates = cache.codex_withholding_candidates(
            c, witness.configured_root_keys)
        scope = witness.scope
        if not scope.recognized_root_keys or not candidates:
            return Verdicts(WITHHOLD)
        keys = sorted(candidates)
        retired: "dict[str, int]" = {}
        retired_paths: "list[str]" = []
        for path, offset in c.execute(
                "SELECT path, last_byte_offset FROM codex_session_files"
                f" WHERE source_root_key IN ({','.join('?' for _ in keys)})",
                keys):
            identity = os.path.basename(str(path))
            progress = int(offset or 0)
            if progress > retired.get(identity, -1):
                retired[identity] = progress
            retired_paths.append(str(path))
        if not retired:
            return Verdicts(WITHHOLD)
        current = [(str(logical), root) for logical, root in witness.discovered
                   if root in scope.configured_root_keys]
        held = {os.path.basename(logical) for logical, _root in current}
        pinned = witness.retired_witness
        for path in retired_paths:
            if os.path.basename(path) in held:
                continue
            if pinned is None or path not in pinned:
                return Verdicts(STALE)
        for logical, root in current:
            base = os.path.basename(logical)
            if base not in retired:
                continue
            row = c.execute(
                "SELECT source_root_key, last_byte_offset"
                " FROM codex_session_files WHERE path = ?",
                (logical,)).fetchone()
            own = (int(row[1] or 0) if row is not None and row[0] == root
                   else None)
            if own is None or own < retired[base]:
                return Verdicts(LAG)
        return Verdicts(WITHHOLD)

__all__ = [
    "BudgetSpend", "Cut", "CutHandle", "CutHandleExpired", "CutMoved",
    "GenerationLeaseLost", "HandoffRefused", "PIN_CEILING_SECONDS",
    "UncoveredReadMoved",
    "ForecastInputs", "HeldSnapshotViolation", "Interval",
    "PathState", "ProviderCut", "Totals", "Window",
    "WindowTotals",
    "budget_recent_spend", "budget_spend", "build_cut", "calibration_lanes",
    "capture_cut", "claude_intervals",
    "claude_path_states", "claude_sessions", "claude_window", "clipped",
    "build_handle", "day_intervals", "display_model", "forbid_owner_step",
    "forecast_inputs", "held_build", "held_connection", "holding_cut",
    "install_build_cut", "open_cut_handle", "opened_handle",
    "release_build_handle",
    "require_handle",
    "local_date", "local_midnight", "MISS", "merge_totals",
    "month_intervals",
    "owned_intervals", "read_through", "reading", "set_pricing", "to_us",
    "uninstall_build_cut", "using_cut", "verify_cut",
    "Verdicts", "read_scope_verdicts",
    "CodexPeriodRow", "codex_admitted", "codex_intervals", "codex_periods",
    "codex_window",
    "CROSSING_TOKEN_LANES", "CrossingRow", "codex_crossings",
    "crossing_interval",
]


# ── Antigravity projected totals (#1144 S1 §6.12) ───────────────────────────

ANTIGRAVITY_TOKEN_COLUMNS = {
    "input": "input_tokens", "output": "output_tokens",
    "cache_create": "cache_create_tokens", "cache_read": "cache_read_tokens",
    "thinking": "reasoning_output_tokens",
}
_AG_MEASURES_SQL = ("n, first_ts, first_id, last_ts, last_id, "
                    + ", ".join(ANTIGRAVITY_TOKEN_COLUMNS.values()) + ", money")
_AG_CONTRIB_KEYS = ("root_key", "conversation_key", "slot", "account_key",
                    "model", "speed")
_AG_ROLLUP_KEYS = ("root_key", "slot", "account_key", "model", "speed")


def _antigravity_cut(conn, cut: "Cut") -> "ProviderCut":
    """The cut's Antigravity provider, verified in ``conn``'s snapshot and
    priced by this binary's digest (a mismatch is a stale cut)."""
    item = cut.of(ANTIGRAVITY) if cut is not None else None
    if item is None:
        raise CutMoved("the cut does not cover antigravity")
    verify_cut(conn, cut.only(ANTIGRAVITY))
    if item.pricing_digest != _owner().pricing_digest(ANTIGRAVITY):
        raise CutMoved("antigravity pricing identity changed")
    return item


def _ag_totals(row: Sequence[Any], offset: int) -> Totals:
    n = int(row[offset])
    first = (int(row[offset + 1]), int(row[offset + 2]))
    last = (int(row[offset + 3]), int(row[offset + 4]))
    tokens = {lane: _load_token(row[offset + 5 + i])
              for i, lane in enumerate(ANTIGRAVITY_TOKEN_COLUMNS)}
    money = rm.decode_lanes(row[offset + 5 + len(ANTIGRAVITY_TOKEN_COLUMNS)])
    return Totals(count=n, tokens=tokens, money=money, first=first,
                  last=last)


def _ag_projected(conn, table: str, keys: Sequence[str], cut: "Cut",
                  root_keys: Sequence[str], slots: "range | None",
                  ) -> "list[tuple[dict[str, Any], Totals]]":
    item = _antigravity_cut(conn, cut)
    out = []
    roots = sorted(set(root_keys))
    for start in range(0, len(roots), 400):
        chunk = roots[start:start + 400]
        marks = ", ".join("?" for _ in chunk)
        sql = (f"SELECT {', '.join(keys)}, {_AG_MEASURES_SQL} FROM {table}"
               " WHERE generation = ? AND provider = ?"
               f" AND root_key IN ({marks})")
        params: "list[Any]" = [item.generation, ANTIGRAVITY, *chunk]
        if slots is not None:
            sql += " AND slot >= ? AND slot < ?"
            params += [slots.start, slots.stop]
        sql += _VISIBLE
        params += [item.applied_seq, item.applied_seq]
        for row in conn.execute(sql, params):
            out.append((dict(zip(keys, row)), _ag_totals(row, len(keys))))
    return out


def antigravity_contributions(conn, cut: "Cut", root_keys: Sequence[str], *,
                              slots: "range | None" = None,
                              ) -> "list[tuple[dict[str, Any], Totals]]":
    """The projected Antigravity contribution rows of ``root_keys`` (the
    selection's lineages) at ``cut``: one per conversation, slot and model,
    with their exact measures (§6.12 project- and conversation-scoped
    reads)."""
    return _ag_projected(conn, "accounting_contrib", _AG_CONTRIB_KEYS, cut,
                         root_keys, slots)


def antigravity_rollups(conn, cut: "Cut", root_keys: Sequence[str], *,
                        slots: "range | None" = None,
                        ) -> "list[tuple[dict[str, Any], Totals]]":
    """The projected Antigravity rollup rows of ``root_keys`` at ``cut``: one
    per lineage, slot and model (§6.12 unscoped totals)."""
    return _ag_projected(conn, "accounting_rollup", _AG_ROLLUP_KEYS, cut,
                         root_keys, slots)


def antigravity_edge_measures(conn, root_keys: Sequence[str],
                              edge: rm.EdgeRange,
                              ) -> "list[tuple[Any, rm.Measures]]":
    """``(key, measures)`` of the ``antigravity_attempts`` rows of
    ``root_keys`` whose instant lies in ``edge``, through the projector's own
    contribution kernel (§6.12 edge slots)."""
    import _cctally_read_model_apply as apply
    operands = apply.ANTIGRAVITY_OPERANDS
    lo, hi = edge.text_bounds()
    pricing = apply._pricing()
    out = []
    roots = sorted(set(root_keys))
    for start in range(0, len(roots), 400):
        chunk = roots[start:start + 400]
        marks = ", ".join("?" for _ in chunk)
        for row in conn.execute(
                f"SELECT id, {', '.join(operands)} FROM antigravity_attempts"
                f" WHERE lineage_root_key IN ({marks})"
                " AND timestamp_utc >= ? AND timestamp_utc <= ? ORDER BY id",
                (*chunk, lo, hi)):
            image = dict(zip(("id", *operands), row))
            ts_us = rm.try_parse_ts_us(image["timestamp_utc"])
            if ts_us is None or not edge.contains(ts_us):
                continue
            out.append(rm.antigravity_contrib(image, pricing))
    return out


def antigravity_window_totals(conn, cut: "Cut", root_keys: Sequence[str],
                              start_us: int, end_us: int, *,
                              start_incl: bool = True,
                              end_incl: bool = False) -> WindowTotals:
    """Antigravity totals of ``root_keys`` over ``[start_us, end_us]`` at
    ``cut``, per model in first-seen order: complete slots from the rollup,
    the partial edges from base rows (§6.12)."""
    plan = rm.decompose_window(start_us, end_us, start_incl=start_incl,
                               end_incl=end_incl)
    grouped = _Grouped()
    if len(plan.complete_slots):
        for key, node in antigravity_rollups(conn, cut, root_keys,
                                             slots=plan.complete_slots):
            grouped.add(key["model"], node.count, node.tokens, node.money,
                        node.first, node.last)
    else:
        _antigravity_cut(conn, cut)
    for edge in plan.edges:
        for key, m in antigravity_edge_measures(conn, root_keys, edge):
            grouped.add(key.model, m.count, m.tokens, m.money, m.first,
                        m.last)
    return grouped.freeze(True)
