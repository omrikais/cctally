"""Always-on record of what a dashboard tick cost (issue #583, S1 spec §1).

Stdlib-only leaf module. It imports nothing from cctally, so
``bin/_cctally_tui.py``, ``bin/_cctally_dashboard.py``,
``bin/cctally-snapshot-measure`` and the ``dashboard-perf`` reader can all
reach it without a back-import into the dashboard module and without putting
ownership of the record inside ``bin/_lib_snapshot_cache.py``.

This is deliberately NOT an extension of ``bin/_lib_perf.py``. That module is
an opt-in diagnostic with a thread-local phase stack, unstable names and a
lifecycle that begins and ends inside one build. This one is always on, keeps
cross-thread counters, and survives across builds.

Concurrency (spec §1.1). Every update takes the single module-level lock,
constructs the COMPLETE replacement ``StatsSnapshot`` under it, and rebinds
``_STATE`` once. Readers return the current ``_STATE`` and take no lock. The
bare-rebind discipline of ``_lib_perf._LAST_BACKEND_PERF`` is not reused here:
that slot is written by whole replacement, so GIL atomicity is enough, while a
counter update is read-modify-write and would lose increments under the same
pattern.

Bounds: at most ``RING_CAPACITY`` retained records and at most
``MEMORY_BUDGET_BYTES`` of owned state. Both are asserted by
``tests/test_tick_stats.py``.
"""
from __future__ import annotations

import array
import dataclasses
import sys
import threading
import time
import types

import _lib_write_io

RING_CAPACITY = 64
#: Raised from 65,536 for the v1.117.1 cut: the #939 D5 admission-hold
#: state put the full rings plus the write state at 65,032 bytes on
#: Python 3.12 and 3.13 but 66,000 on 3.11, whose objects are larger.
#: The bound stays structural (ring capacities, PUBLISHED_AT_MAX_CHARS);
#: this figure only checks it on every supported interpreter.
MEMORY_BUDGET_BYTES = 73728

#: `published_at` is the only variable-length field in a record, so it is the
#: only one that can put the whole state over `MEMORY_BUDGET_BYTES`. Measured:
#: the stored field set is 27,189 bytes over a full ring, and 64 distinct 4 KiB
#: strings would be 283,039 — 3.8x over budget. All three production callers
#: pass a UTC ISO-8601 instant (32 characters), so this is not reachable today;
#: the cap makes the budget hold by CONSTRUCTION rather than by convention.
PUBLISHED_AT_MAX_CHARS = 64

#: The three mutually exclusive dispatch outcomes of one outer refresh (§1.4).
DISPATCH_KINDS = ("idle", "full", "degraded")
#: The three Group A bucket builders whose cache opens can fail silently (§1.6).
CACHE_OPEN_FAILURE_KINDS = ("daily", "weekly", "monthly")
#: The realised Codex source-leg regime, aggregated over the refresh (§1.5).
CODEX_REGIMES = ("active", "idle", "not_observed")
#: What the tick published. Metadata, never a dispatch category (§1.4).
PUBLICATIONS = ("final", "partial", "seed", "degraded")

#: The conversation sync loop's three outcomes (#583 S4 §6). A CLOSED set: the
#: recorder normalizes to these, so no error text, path, or other
#: caller-supplied string can reach module state or the debug endpoint. The
#: validation lives in the recorder rather than in the dataclass because a
#: frozen field typed `str` enforces nothing on its own.
CONVERSATION_STATUSES = ("ok", "store_unavailable", "error")
CONVERSATION_MODES = ("caught_up", "targeted", "full", "not_observed")
#: The write status of an interval (#901 §5.5): `ok`, a typed unavailable
#: reason, or `not_sampled` when the recorder was given no observation. A
#: number is published only with `ok`; it is never fabricated as zero.
WRITE_STATUSES = _lib_write_io.WRITE_STATUSES

_INGEST = "ingest"
_BUILD = "build"


@dataclasses.dataclass(frozen=True, slots=True)
class TickRecord:
    """One completed tick. Fixed-size scalars and enum strings only — these
    field names are also the wire names on ``/api/debug/backend`` (§3.1)."""

    seq: int
    started_ns: int
    ended_ns: int
    duration_ns: int
    ingest_ran: bool
    ingest_ns: int
    builder_ns: int
    dispatch: str
    codex_regime: str
    publication: str
    cold: bool
    published_ns: int
    published_at: str
    period_ns: "int | None"
    cache_pin_ns: int
    cut_handle_ns: int
    cut_handle_wal_peak_bytes: "int | None"
    cut_handle_catchup_bytes: "int | None"
    cpu_ns: int
    process_write_bytes: "int | None"
    write_status: str
    write_overlap: bool
    #: #862 §1 F1.4: the thread CPU the dashboard's read-model catch-up steps
    #: spent since the previous record, so inside this record's backward
    #: ``period_ns``. Kept apart from ``cpu_ns`` (the tick's own thread CPU,
    #: which dashboard-perf reads as the build's cost); the main-duty
    #: numerator is ``cpu_ns + catch_up_cpu_ns``. Charged by
    #: ``charge_catch_up_cpu`` and taken by exactly one record.
    catch_up_cpu_ns: int = 0

    def as_wire(self) -> dict:
        return {f.name: getattr(self, f.name) for f in dataclasses.fields(self)}


@dataclasses.dataclass(frozen=True, slots=True)
class ConversationSyncRecord:
    """One completed conversation sync pass (#583 S4).

    Fixed-size scalars and one validated enum string; these field names are
    also the wire names on ``/api/debug/backend``. A SECOND ring rather than a
    mixed record kind: mixing conversation passes into ``records`` would evict
    main-tick samples and corrupt every aggregate computed over them.

    ``period_ns`` is the FORWARD interval, ``start[i+1] - start[i]``: the gap
    from this pass's own start to the next pass's start. It is therefore
    ``None`` on the newest record until the following pass records, which
    stamps it. Pairing a pass's CPU with the interval that PRECEDED it instead
    shifts the denominator by one pass, and that ratio has no upper bound — a
    long pass following short ones is charged against a short interval and the
    published share exceeds 100%, and exceeds the 50% ceiling the loop's duty
    bound guarantees.

    ``TickRecord.period_ns`` is the same name for the OPPOSITE convention: it
    is the BACKWARD publish interval, so the FIRST tick record carries ``None``
    while here the NEWEST conversation record does. Both ride one
    ``/api/debug/backend`` response, so do not transplant a summarizer between
    the two rings without re-deriving which end is null.
    """

    seq: int
    started_ns: int
    ended_ns: int
    duration_ns: int
    cpu_ns: int
    period_ns: "int | None"
    status: str
    claude_mode: str
    codex_mode: str
    claude_files: int
    codex_files: int
    process_write_bytes: "int | None"
    write_status: str
    write_overlap: bool

    def as_wire(self) -> dict:
        return {f.name: getattr(self, f.name) for f in dataclasses.fields(self)}


#: The maintenance phases recorded independently of the sync body (#780).
#: A long reclaim used to run INSIDE the measured conversation-sync body, so it
#: was published as `conversation_sync status="ok"` with a large duration and
#: nothing said which part of the pass had been slow.
#: The three real phases, plus the coercion sink. `other` is deliberately NOT
#: one of the three: an unrecognised caller name has to become something, and
#: making it `reclaim` publishes a reclaim record that no reclaim produced —
#: a fabricated maintenance history rather than a visible coercion.
MAINTENANCE_PHASES = ("delete", "reclaim", "checkpoint", "other")

#: The maintenance ring is deliberately SHORTER than the two tick rings. The
#: whole published state is capped at a frozen 73,728 bytes, and a third
#: full-length ring would spend that budget on a phase that runs about once a
#: day rather than about once a second. Sixteen records is several weeks of
#: maintenance history at the throttled cadence, and many continuation passes
#: at the escalated one.
MAINTENANCE_RING_CAPACITY = 16
#: #901: one record per maintenance OPERATION (a deletion group or a reclaim
#: chunk) carries its own outcome. `gated` means the allowance was in debt,
#: `skipped` that reclaim could not run without checkpointing.
MAINTENANCE_OUTCOMES = ("ok", "deadline", "no_progress", "busy", "gated",
                        "skipped")
MAINTENANCE_MODES = ("", "spill_free", "fallback", "reclaim")
STARTED_AT_MAX_CHARS = 32
#: #901 Q9: the closed set of reclaim skip reasons and reader statuses a
#: record may carry (`_lib_conversation_retention.RECLAIM_SKIP_REASONS`,
#: pinned equal by `tests/test_tick_stats_write_io.py`); anything else is
#: published as "unknown".
MAINTENANCE_SKIP_REASONS = (
    "no_checkpoint_on_close_unavailable", "connection_settings_unavailable",
    "sqlite_error", "state_record_unnormalized", "state_record_oversize",
    "helper_failed", "helper_timeout", "wal_index_unreadable",
    "wal_checksum_mismatch", "wal_endpoint_mismatch", "read_budget_exhausted",
    "unsupported_geometry", "malformed_page", "cyclic_freelist",
    "identity_changed", "sqlite_unaudited")
#: #1136: a deletion's settlement, from closed sets (pinned equal to
#: `_lib_conversation_retention.CHARGE_BASES`, `.SETTLEMENTS` and
#: `.SETTLEMENT_REASONS` by `tests/test_tick_stats_write_io.py`); anything
#: else is published as "unknown", None stays None.
MAINTENANCE_CHARGE_BASES = ("measured", "bounded", "reserved")
MAINTENANCE_SETTLEMENTS = ("settled", "unchanged", "record_changed",
                           "settle_failed", "unresolved")
MAINTENANCE_SETTLEMENT_REASONS = (
    "fallback", "unaudited_sqlite", "counter_unavailable", "counter_owned",
    "unaudited_vfs", "sync_mode", "attached", "temp_not_memory",
    "counter_range")
SQLITE_SOURCE_ID_MAX_CHARS = 96
PLAN_DIGEST_MAX_CHARS = 16
#: One shared object per distinct SQLite source id, so sixteen records of
#: one runtime hold one string (the 73,728-byte budget).
_SOURCE_IDS: "dict[str, str]" = {}


@dataclasses.dataclass(frozen=True, slots=True)
class MaintenancePhaseRecord:
    """One timed maintenance phase or operation (#780, #901).

    `phase`, `outcome`, `mode` and `write_status` are normalized against
    closed sets in the recorder, for the same reason
    `ConversationSyncRecord.status` is: a frozen field typed `str` would
    accept `str(exc)` or a filesystem path and publish it through the debug
    endpoint. The operation fields default so a legacy phase record stays
    constructible. `charged_bytes` is the operation's durable charge (None
    when a deletion's settlement left it unknown, #1136), `reserved_bytes`
    its reservation R, and `process_write_bytes` is telemetry only.
    """

    seq: int
    phase: str
    started_ns: int
    duration_ns: int
    outcome: str
    pages_reclaimed: int = 0
    bytes_returned: int = 0
    pending: bool = False
    op_id: int = 0
    started_at: str = ""
    rows: int = 0
    write_status: str = "not_sampled"
    write_overlap: bool = False
    mode: str = ""
    # #901 Q9: a reclaim chunk's skip, its plan's identity and its reader.
    skip_reason: "str | None" = None
    sqlite_source_id: "str | None" = None
    plan_digest: "str | None" = None
    reader_status: "str | None" = None
    # #901 Q8 (a deletion's reservation inputs) and Q9 (a reclaim chunk's
    # plan and outcome, §5.5): `OPERATION_INT_FIELDS` packed into ONE
    # array, -1 for "not recorded", because sixteen records of twenty
    # separate int objects do not fit the frozen 73,728-byte budget. Read
    # them by name (`record.page_count`); `as_wire` publishes them by name.
    numbers: "array.array | None" = None   # typecode "i"
    # #1136 §13.7: `OPERATION_BYTE_FIELDS`, lossless signed 64-bit in ONE
    # array (`_BYTES_NONE` for None), read by name like `numbers`.
    byte_numbers: "array.array | None" = None   # typecode "q"
    # #1136: the settlement's closed sets, and T1's duration stored like
    # `duration_ns` (None when not recorded).
    charge_basis: "str | None" = None
    settlement: "str | None" = None
    settlement_reason: "str | None" = None
    t1_ns: "int | None" = None

    def as_wire(self) -> dict:
        wire = {f.name: getattr(self, f.name)
                for f in dataclasses.fields(self)
                if f.name not in ("numbers", "byte_numbers")}
        for name in OPERATION_BYTE_FIELDS + OPERATION_INT_FIELDS:
            wire[name] = getattr(self, name)
        return wire


#: Every packed value is a page count, a byte count bounded by the
#: planner's read budget, or a small count: a C int holds each (a larger
#: value is clamped rather than wrapped).
_PACKED_MAX = 2 ** 31 - 1
#: The packed numeric operation fields, in their fixed array order.
OPERATION_INT_FIELDS = (
    "page_count", "usable_size", "page_size", "pointer_map_cap",
    "reservation_version", "planner_version", "freelist_count", "steps",
    "kind_free", "kind_overflow", "kind_leaf", "kind_interior",
    "identified_pages", "unidentified_pages", "fixed_bytes",
    "inspected_bytes", "inspection_ms", "freelist_reduction",
    "page_count_reduction", "frames_written")
#: #1136 §13.7, §14.5: the byte-valued operation fields, packed losslessly
#: as signed 64-bit integers (a fallback reservation above 3 GB, a deep
#: negative balance), in their fixed array order.
OPERATION_BYTE_FIELDS = (
    "charged_bytes", "reserved_bytes", "interval_write_bytes",
    "process_write_bytes", "balance_before_bytes", "balance_after_bytes",
    "excluded_bytes")
#: The int64 slot that means None; real values are clamped above it.
_BYTES_NONE = -(2 ** 63)
_BYTES_MIN, _BYTES_MAX = -(2 ** 63) + 1, 2 ** 63 - 1


def _packed_field(index: int):
    def read(record):
        numbers = record.numbers
        if numbers is None:
            return None
        value = numbers[index]
        return None if value < 0 else value
    return property(read)


for _index, _name in enumerate(OPERATION_INT_FIELDS):
    setattr(MaintenancePhaseRecord, _name, _packed_field(_index))


def _byte_field(index: int, default):
    def read(record):
        numbers = record.byte_numbers
        if numbers is None:
            return default   # a legacy phase record: no operation fields
        value = numbers[index]
        return None if value == _BYTES_NONE else value
    return property(read)


for _index, _name in enumerate(OPERATION_BYTE_FIELDS):
    # A phase record that is not an operation keeps its old `charged_bytes`
    # of 0; an operation's unknown charge is None.
    setattr(MaintenancePhaseRecord, _name,
            _byte_field(_index, 0 if _name == "charged_bytes" else None))
del _index, _name


@dataclasses.dataclass(frozen=True, slots=True)
class StatsSnapshot:
    """An immutable whole-state read. Rebound as one object, never mutated."""

    dispatch_counts: "types.MappingProxyType[str, int]"
    cache_open_failures: "types.MappingProxyType[str, int]"
    tick_seq: int
    records: "tuple[TickRecord, ...]"
    standalone: "TickRecord | None"
    conversation_records: "tuple[ConversationSyncRecord, ...]" = ()
    maintenance_records: "tuple[MaintenancePhaseRecord, ...]" = ()
    #: #862 §1 F1.4: catch-up thread CPU charged since the last ring record;
    #: the next ring record takes it as ``catch_up_cpu_ns`` and zeroes it.
    pending_catch_up_cpu_ns: int = 0


def _frozen_counts(kinds, source=None) -> "types.MappingProxyType[str, int]":
    base = {k: (source[k] if source else 0) for k in kinds}
    return types.MappingProxyType(base)


_EMPTY = StatsSnapshot(
    dispatch_counts=_frozen_counts(DISPATCH_KINDS),
    cache_open_failures=_frozen_counts(CACHE_OPEN_FAILURE_KINDS),
    tick_seq=0,
    records=(),
    standalone=None,
    conversation_records=(),
    maintenance_records=(),
)

_LOCK = threading.Lock()
_STATE = _EMPTY
_tls = threading.local()


def snapshot() -> StatsSnapshot:
    """The current whole state. Lock-free: ``_STATE`` is only ever rebound."""
    return _STATE


def reset_for_tests() -> None:
    global _STATE
    with _LOCK:
        _STATE = _EMPTY
    _tls.tick = None


def current() -> "TickContext | None":
    """The tick context open on THIS thread, or None.

    ``_tui_build_snapshot`` consults this to decide whether to open a
    standalone context: inside a dashboard refresh it must not, or an A2
    partial build would be recorded as a second tick (§1.2).
    """
    return getattr(_tls, "tick", None)


def note_cache_open_failure(kind: str) -> None:
    """Count one silent Group A cache-open failure (§1.6)."""
    if kind not in CACHE_OPEN_FAILURE_KINDS:
        raise ValueError(f"unknown cache-open failure kind: {kind!r}")
    global _STATE
    with _LOCK:
        prior = _STATE
        counts = dict(prior.cache_open_failures)
        counts[kind] += 1
        _STATE = dataclasses.replace(
            prior,
            cache_open_failures=types.MappingProxyType(counts),
        )


class _Span:
    """One measured region inside a tick. Nesting-aware in both directions."""

    __slots__ = ("_tick", "_kind", "_start", "child_ingest", "child_build")

    def __init__(self, tick: "TickContext", kind: str):
        self._tick = tick
        self._kind = kind
        self._start = 0
        self.child_ingest = 0
        self.child_build = 0

    def __enter__(self):
        self._start = self._tick._now()
        self._tick._spans.append(self)
        return self

    def __exit__(self, *exc):
        elapsed = self._tick._now() - self._start
        spans = self._tick._spans
        # Identity-aware unwind, so a span whose __exit__ was skipped cannot
        # strand this one on the stack.
        if self in spans:
            while spans and spans[-1] is not self:
                spans.pop()
            spans.pop()
        own = elapsed - self.child_ingest - self.child_build
        if own < 0:
            own = 0
        self._tick._add(self._kind, own)
        up_ingest = self.child_ingest + (own if self._kind == _INGEST else 0)
        up_build = self.child_build + (own if self._kind == _BUILD else 0)
        if spans:
            spans[-1].child_ingest += up_ingest
            spans[-1].child_build += up_build
        return False


class TickContext:
    """A tick in progress. Thread-confined; only ``finish`` touches the lock."""

    __slots__ = ("_now", "_cpu_now", "_standalone", "_started_ns",
                 "_started_cpu_ns", "_spans", "_finished",
                 "_ingest_ns", "_builder_ns", "_ingest_ran", "_dispatch",
                 "_codex_regime", "_publication", "_cold", "_cache_pin_ns",
                 "_cut_handle_ns", "_cut_handle_wal_peak",
                 "_cut_handle_catchup", "_write")

    def __init__(self, *, monotonic_ns, thread_time_ns, standalone: bool):
        self._now = monotonic_ns
        self._cpu_now = thread_time_ns
        self._standalone = standalone
        self._started_ns = monotonic_ns()
        self._started_cpu_ns = thread_time_ns()
        self._spans: list[_Span] = []
        self._finished = False
        self._ingest_ns = 0
        self._builder_ns = 0
        self._ingest_ran = False
        # An unset dispatch is the degraded case by construction: a crash or a
        # deferral publishes without ever reaching a dispatch decision, and
        # leaving it unclassified would break `idle + full + degraded ==
        # tick_seq`, which is what the operator reads as "how many ticks ran".
        self._dispatch = "degraded"
        self._codex_regime = "not_observed"
        self._publication = "final"
        self._cold = False
        self._cache_pin_ns = 0
        self._cut_handle_ns = 0
        self._cut_handle_wal_peak: "int | None" = None
        self._cut_handle_catchup: "int | None" = None
        self._write = _lib_write_io.begin_interval("tick")

    # ── measurement ──────────────────────────────────────────────────────

    def ingest_span(self) -> _Span:
        """Measure an ingest region. Also stamps ``ingest_ran``."""
        self._ingest_ran = True
        return _Span(self, _INGEST)

    def build_span(self) -> _Span:
        """Measure a builder region."""
        return _Span(self, _BUILD)

    def mark_ingest(self, ns: int) -> None:
        """Attribute already-measured time to ingest. Stamps ``ingest_ran``.

        For a caller that measured the region itself rather than opening one
        of the two built-in spans — no production seam does today, and both
        are kept because the record must be writable from outside them.

        A caller that reports ingest time is reporting that ingest ran, and
        `finish` zeroes `ingest_ns` when the flag is false — so leaving the
        flag to the span form alone would silently discard the figure.
        """
        self._ingest_ran = True
        self._add(_INGEST, int(ns))

    def mark_build(self, ns: int) -> None:
        """Attribute already-measured time to the builder.

        The `mark_ingest` note applies: this exists for a caller outside the
        two built-in spans, not because a production seam uses it.
        """
        self._add(_BUILD, int(ns))

    def mark_cache_pin(self, ns: int) -> None:
        """Attribute a held cache.db read transaction to this tick (#583 S5).

        Measured at the `BEGIN` and `ROLLBACK` boundaries in
        `_tui_build_source_bundle`, so it is the HOLD itself rather than that
        function's cumulative duration. The two differ: the duration also
        counts the work before `BEGIN` and after `ROLLBACK`, which makes it an
        upper bound on the hold and not the hold. Spec §2.4 forbids quoting a
        hold figure sourced from the duration.

        ACCUMULATED, not last-write, for the reason `set_codex_regime`
        documents: A2 can run several builds inside one refresh, each opening
        its own pin, and reporting only the last one would understate a
        refresh that pinned twice. It is therefore a sum of holds within the
        tick and not the longest single hold; a tick that pinned once, which
        is every non-A2 tick, reports that one hold exactly.

        Negative and non-integer inputs are clamped to zero rather than
        raising, because this runs on the publish path and a diagnostic must
        never take down the tick it is describing.
        """
        try:
            value = int(ns)
        except (TypeError, ValueError):
            return
        self._cache_pin_ns += max(0, value)

    def mark_cut_handle(self, ns: int, *, wal_peak_bytes=None,
                        catchup_bytes=None) -> None:
        """Attribute a build's read-model cut handle to this tick (#862 §5.5
        amendment 5a): the one held cache.db snapshot a build reads its cut,
        projection and stamp inputs in, from its open after the owner phase
        to its release before installation; with the peak WAL size seen
        across the hold and the checkpoint catch-up since the previous
        handle (how far the WAL shrank between that handle's release and
        this one's open).

        The hold accumulates and clamps exactly as `mark_cache_pin` does,
        for the same reasons (several builds in one refresh; a diagnostic
        never raises); the WAL peak is the largest seen in the tick and the
        catch-up a sum. The source bundle's cache pin lies inside this hold
        when both are recorded, so the two are not added together."""
        try:
            value = int(ns)
        except (TypeError, ValueError):
            return
        self._cut_handle_ns += max(0, value)
        try:
            peak = None if wal_peak_bytes is None else int(wal_peak_bytes)
        except (TypeError, ValueError):
            peak = None
        if peak is not None and peak >= 0 and (
                self._cut_handle_wal_peak is None
                or peak > self._cut_handle_wal_peak):
            self._cut_handle_wal_peak = peak
        try:
            catchup = None if catchup_bytes is None else int(catchup_bytes)
        except (TypeError, ValueError):
            catchup = None
        if catchup is not None and catchup >= 0:
            self._cut_handle_catchup = (self._cut_handle_catchup or 0) \
                + catchup

    def _add(self, kind: str, ns: int) -> None:
        if kind == _INGEST:
            self._ingest_ns += ns
        else:
            self._builder_ns += ns

    # ── classification, aggregated over the whole refresh ────────────────

    def set_dispatch(self, value: str) -> None:
        """`full` wins over `idle`, which wins over `degraded` (§1.4).

        Aggregated, not last-write: A2 can run several builds inside one
        refresh and they may disagree, and an expensive full build followed by
        an idle one is a full tick.
        """
        if value not in DISPATCH_KINDS:
            raise ValueError(f"unknown dispatch: {value!r}")
        rank = {"degraded": 0, "idle": 1, "full": 2}
        if rank[value] > rank[self._dispatch]:
            self._dispatch = value

    def mark_degraded(self) -> None:
        """Force the degraded classification, overriding a completed build.

        Precedence cannot express this: a refresh whose A2 partial built fine
        and whose FINAL build then crashed produced no usable final build, so
        it is degraded even though a build completed (§1.4).
        """
        self._dispatch = "degraded"
        self._publication = "degraded"

    def set_codex_regime(self, value: str) -> None:
        """`active` wins over `idle`, which wins over `not_observed` (§1.5).

        Last-write classification would move an expensive tick into the idle
        population once a partial build has populated the reuse memo, which is
        the F40 distortion this classifier exists to prevent.
        """
        if value not in CODEX_REGIMES:
            raise ValueError(f"unknown codex regime: {value!r}")
        rank = {"not_observed": 0, "idle": 1, "active": 2}
        if rank[value] > rank[self._codex_regime]:
            self._codex_regime = value

    def set_publication(self, value: str) -> None:
        if value not in PUBLICATIONS:
            raise ValueError(f"unknown publication: {value!r}")
        self._publication = value

    def set_cold(self, value: bool) -> None:
        """Sticky: a refresh containing one cold build is a cold tick."""
        self._cold = self._cold or bool(value)

    @property
    def finished(self) -> bool:
        return self._finished

    # ── close ────────────────────────────────────────────────────────────

    def finish(self, *, published_ns: int, published_at: str) -> None:
        """Freeze this tick into the ring. Idempotent; a second call is a
        no-op, so a crash handler may close a tick the happy path already
        closed."""
        if self._finished:
            return
        self._finished = True
        # Truncate rather than reject: this runs on the publish path, and a
        # diagnostic must never take down the tick it is describing.
        published_at = str(published_at)[:PUBLISHED_AT_MAX_CHARS]
        while self._spans:
            self._spans.pop().__exit__(None, None, None)
        ended_ns = self._now()
        ended_cpu_ns = self._cpu_now()
        if getattr(_tls, "tick", None) is self:
            _tls.tick = None
        # #901: the interval's process write delta. It includes concurrent
        # work (`write_overlap` says so) and is never summed across loops.
        written = _lib_write_io.end_interval(self._write)

        global _STATE
        with _LOCK:
            prior = _STATE
            if self._standalone:
                seq = prior.tick_seq
                period = None
            else:
                seq = prior.tick_seq + 1
                period = (
                    published_ns - prior.records[-1].published_ns
                    if prior.records else None
                )
            record = TickRecord(
                seq=seq,
                started_ns=self._started_ns,
                ended_ns=ended_ns,
                duration_ns=max(0, ended_ns - self._started_ns),
                ingest_ran=self._ingest_ran,
                ingest_ns=self._ingest_ns if self._ingest_ran else 0,
                builder_ns=self._builder_ns,
                dispatch=self._dispatch,
                codex_regime=self._codex_regime,
                publication=self._publication,
                cold=self._cold,
                published_ns=int(published_ns),
                published_at=published_at,
                period_ns=period,
                cache_pin_ns=self._cache_pin_ns,
                cut_handle_ns=self._cut_handle_ns,
                cut_handle_wal_peak_bytes=self._cut_handle_wal_peak,
                cut_handle_catchup_bytes=self._cut_handle_catchup,
                cpu_ns=max(0, ended_cpu_ns - self._started_cpu_ns),
                process_write_bytes=written.process_write_bytes,
                write_status=written.status,
                write_overlap=written.overlap,
                # #862 F1.4: a standalone build is outside the ring's
                # periods, so it leaves the pending charge for the next one.
                catch_up_cpu_ns=(0 if self._standalone
                                 else prior.pending_catch_up_cpu_ns),
            )
            if self._standalone:
                _STATE = dataclasses.replace(prior, standalone=record)
                return
            counts = dict(prior.dispatch_counts)
            counts[self._dispatch] += 1
            _STATE = StatsSnapshot(
                dispatch_counts=types.MappingProxyType(counts),
                cache_open_failures=prior.cache_open_failures,
                tick_seq=seq,
                records=(prior.records + (record,))[-RING_CAPACITY:],
                standalone=prior.standalone,
                # Carried forward BY HAND: this is the one mutator that rebuilds
                # the snapshot field by field instead of using
                # `dataclasses.replace`, so dropping this line would let every
                # refresh tick wipe the conversation ring in production while
                # the whole suite stayed green. Regression:
                # `tests/test_tick_stats.py`.
                conversation_records=prior.conversation_records,
                # #780's maintenance ring fell into exactly the hazard the
                # comment above describes, on the run that added it: 128 ticks
                # wiped it 128 times and the suite reported one record.
                maintenance_records=prior.maintenance_records,
                # #862 F1.4: taken by this record, exactly once.
                pending_catch_up_cpu_ns=0,
            )
        # A completed main publication: the per-publication denominator,
        # warm admission and the hysteresis step (outside this module's lock).
        _lib_write_io.note_publication(cold=self._cold)


def _safe_write(process_write_bytes, write_status) -> "tuple[int | None, str]":
    """Coerce an interval's write fields: a number only with `ok`."""
    status = write_status if write_status in WRITE_STATUSES else "not_sampled"
    if status != "ok":
        return None, status
    try:
        value = int(process_write_bytes)
    except (TypeError, ValueError):
        return None, "not_sampled"
    if value < 0:
        return None, "not_sampled"
    return value, "ok"


def charge_catch_up_cpu(cpu_ns: int) -> None:
    """Charge one read-model catch-up step's thread CPU to main duty (#862
    §1 F1.4).

    The step runs on the refresh thread between ticks, after one record's
    publication and before the next, so its CPU falls inside the NEXT
    record's backward ``period_ns``; that record takes the pending sum as
    ``catch_up_cpu_ns`` when it finishes. A tick record closes only after the
    final publication, so before this charge the step's CPU was in no
    record and invisible to the combined-duty gate."""
    value = max(0, int(cpu_ns))
    if not value:
        return
    global _STATE
    with _LOCK:
        prior = _STATE
        _STATE = dataclasses.replace(
            prior,
            pending_catch_up_cpu_ns=prior.pending_catch_up_cpu_ns + value,
        )


def conversation_duty() -> float:
    """The conversation loop's recent CPU duty, as a fraction of one core
    (#862 §1 F1.4): ``sum(cpu_ns) / sum(period_ns)`` over the retained passes
    whose forward period has closed, or 0.0 before any has. The dashboard
    loop subtracts it from the combined-duty allowance before it funds a
    catch-up step."""
    rows = [(r.cpu_ns, r.period_ns) for r in _STATE.conversation_records
            if r.period_ns is not None and r.period_ns > 0]
    if not rows:
        return 0.0
    return sum(cpu for cpu, _ in rows) / sum(period for _, period in rows)


def record_conversation_pass(
    *, seq, started_ns, ended_ns, duration_ns, cpu_ns, status,
    claude_mode="not_observed", codex_mode="not_observed",
    claude_files=0, codex_files=0,
    process_write_bytes=None, write_status="not_sampled", write_overlap=False,
) -> None:
    """Append one conversation sync pass to its ring, under the SHARED lock.

    No second lock and no second state object: the module keeps one `_LOCK` and
    one immutable whole-state replacement (#583 S4 §6).

    `status` is normalized against `CONVERSATION_STATUSES` HERE. That is what
    makes the no-leak constraint true — validating in the recorder rather than
    trusting the dataclass is the point, because a frozen field typed `str`
    would accept `str(exc)` or a filesystem path and publish it through the
    debug endpoint.

    This call also FINALIZES the previous record's `period_ns`, because that
    field is the FORWARD interval `start[i+1] - start[i]` and this pass's start
    is what closes it. The previous entry is replaced in place with
    `dataclasses.replace` under the same lock; the record appended here carries
    `period_ns=None` until its own successor arrives.

    Storing the BACKWARD interval instead — the gap that preceded the pass —
    would pair each pass's CPU with someone else's interval, and
    `cpu[i] / (start[i] - start[i-1])` has no upper bound: a long pass after
    short ones renders above 100%, well past the 50% ceiling the loop's duty
    bound guarantees.
    """
    global _STATE
    safe_status = status if status in CONVERSATION_STATUSES else "error"
    safe_claude_mode = (
        claude_mode if claude_mode in CONVERSATION_MODES else "not_observed")
    safe_codex_mode = (
        codex_mode if codex_mode in CONVERSATION_MODES else "not_observed")
    safe_bytes, safe_write_status = _safe_write(
        process_write_bytes, write_status)
    start = int(started_ns)
    record = ConversationSyncRecord(
        seq=int(seq),
        started_ns=start,
        ended_ns=int(ended_ns),
        duration_ns=max(0, int(duration_ns)),
        cpu_ns=max(0, int(cpu_ns)),
        period_ns=None,
        status=safe_status,
        claude_mode=safe_claude_mode,
        codex_mode=safe_codex_mode,
        claude_files=max(0, int(claude_files)),
        codex_files=max(0, int(codex_files)),
        process_write_bytes=safe_bytes,
        write_status=safe_write_status,
        write_overlap=bool(write_overlap),
    )
    with _LOCK:
        prior = _STATE
        retained = prior.conversation_records
        if retained:
            previous = retained[-1]
            retained = retained[:-1] + (
                dataclasses.replace(
                    previous, period_ns=start - previous.started_ns,
                ),
            )
        _STATE = dataclasses.replace(
            prior,
            conversation_records=(retained + (record,))[-RING_CAPACITY:],
        )


def record_maintenance_phase(phase: str, payload: "dict | None" = None) -> None:
    """Append one maintenance phase or operation to its own bounded ring
    (#780, #901).

    Separate from the conversation-sync ring on purpose, so a two-second
    reclaim and a slow checkpoint each appear as their own timed phase with
    their own outcome instead of being visible only as one inflated
    `conversation_sync` duration that reports `ok`.

    Retention still runs INSIDE the measured sync body. §4c asked for it to be
    moved out; the tranche deliberately did not move it, because the sync
    thread is the only owner that holds the right locks in the right order,
    and that deviation is recorded where the decision was taken. This ring is
    what delivers §4c's actual requirement — that a long reclaim can no longer
    hide inside `conversation_sync status="ok"` — and it does so by reporting
    the phase separately, not by relocating it.

    Every field is coerced here. The caller passes a phase record built from
    SQLite pragma results, and this is the boundary that keeps an unexpected
    value out of the published state.
    """
    global _STATE
    data = payload or {}
    safe_phase = phase if phase in MAINTENANCE_PHASES else "other"
    duration_s = data.get("duration_s") or 0.0
    try:
        duration_ns = max(0, int(float(duration_s) * 1_000_000_000))
    except (TypeError, ValueError):
        duration_ns = 0

    def _as_int(value):
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    def _signed_or_none(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _count_or_none(value):
        value = _signed_or_none(value)
        return None if value is None or value < 0 else value

    def _reason_or_none(value):
        if value is None:
            return None
        return value if value in MAINTENANCE_SKIP_REASONS else "unknown"

    def _status_or_none(value):
        return "ok" if value == "ok" else _reason_or_none(value)

    def _source_id(value):
        if not isinstance(value, str) or not value:
            return None
        value = value[:SQLITE_SOURCE_ID_MAX_CHARS]
        shared = _SOURCE_IDS.get(value)
        if shared is None:
            if len(_SOURCE_IDS) >= 4:
                _SOURCE_IDS.clear()
            shared = _SOURCE_IDS.setdefault(value, value)
        return shared

    def _packed(data):
        values = [_count_or_none(data.get(name))
                  for name in OPERATION_INT_FIELDS]
        if all(v is None for v in values):
            return None
        return array.array("i", [
            -1 if v is None else min(v, _PACKED_MAX) for v in values])

    def _packed_bytes(values):
        return array.array("q", [
            _BYTES_NONE if v is None else max(_BYTES_MIN, min(v, _BYTES_MAX))
            for v in values])

    def _closed(value, allowed):
        """The canonical member of a closed set (one shared object per
        value), "unknown" for anything else, None for None."""
        if value is None:
            return None
        for member in allowed:
            if value == member and isinstance(value, str):
                return member
        return "unknown"

    def _seconds_ns(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            return max(0, int(float(value) * 1_000_000_000))
        except (TypeError, ValueError, OverflowError):
            return None

    def _digest(value):
        if not isinstance(value, str):
            return None
        value = value[:PLAN_DIGEST_MAX_CHARS]
        return value if all(c in "0123456789abcdef" for c in value) else None

    extra = {}
    if "op_id" in data:
        outcome = data.get("outcome")
        outcome = outcome if outcome in MAINTENANCE_OUTCOMES else "ok"
        mode = data.get("mode")
        written, written_status = _safe_write(
            data.get("process_write_bytes"), data.get("write_status"))
        pending = (safe_phase == "reclaim" and outcome == "ok") or outcome in (
            "gated", "skipped")
        extra = dict(
            op_id=_as_int(data.get("op_id")),
            started_at=str(data.get("started_at") or "")[:STARTED_AT_MAX_CHARS],
            rows=_as_int(data.get("rows")),
            write_status=written_status,
            write_overlap=bool(data.get("write_overlap")),
            mode=mode if mode in MAINTENANCE_MODES else "",
            skip_reason=_reason_or_none(data.get("skip_reason")),
            sqlite_source_id=_source_id(data.get("sqlite_source_id")),
            plan_digest=_digest(data.get("plan_digest")),
            reader_status=_status_or_none(data.get("reader_status")),
            numbers=_packed(data),
            # #1136 §13.7: None stays None (an unknown charge is never 0).
            byte_numbers=_packed_bytes((
                _signed_or_none(data.get("charged_bytes")),
                _count_or_none(data.get("reserved_bytes")),
                _count_or_none(data.get("interval_write_bytes")),
                written,
                _signed_or_none(data.get("balance_before_bytes")),
                _signed_or_none(data.get("balance_after_bytes")),
                _count_or_none(data.get("excluded_bytes")))),
            charge_basis=_closed(data.get("charge_basis"),
                                 MAINTENANCE_CHARGE_BASES),
            settlement=_closed(data.get("settlement"),
                               MAINTENANCE_SETTLEMENTS),
            settlement_reason=_closed(data.get("settlement_reason"),
                                      MAINTENANCE_SETTLEMENT_REASONS),
            t1_ns=_seconds_ns(data.get("t1_seconds")),
        )
    elif safe_phase == "reclaim":
        pending = bool(data.get("deadline_hit")) or not bool(
            data.get("made_progress", True))
        outcome = "deadline" if data.get("deadline_hit") else (
            "ok" if data.get("made_progress", True) else "no_progress")
    elif safe_phase == "checkpoint":
        result = data.get("result")
        outcome = "ok" if (result and result[0] == 0) else "busy"
        pending = not (result and result[0] == 0 and result[1] == 0)
    else:
        pending = bool(data.get("pending"))
        outcome = "ok"

    record = MaintenancePhaseRecord(
        seq=0,
        phase=safe_phase,
        started_ns=time.monotonic_ns() - duration_ns,
        duration_ns=duration_ns,
        outcome=outcome,
        pages_reclaimed=_as_int(data.get("pages_reclaimed")),
        bytes_returned=_as_int(data.get("bytes_returned")),
        pending=pending,
        **extra,
    )
    with _LOCK:
        prior = _STATE
        retained = prior.maintenance_records
        record = dataclasses.replace(
            record,
            seq=(retained[-1].seq + 1) if retained else 1,
        )
        _STATE = dataclasses.replace(
            prior,
            maintenance_records=(
                retained + (record,))[-MAINTENANCE_RING_CAPACITY:],
        )


def begin_tick(
    *, monotonic_ns=None, thread_time_ns=None, standalone: bool = False,
) -> TickContext:
    """Open a tick context and make it ``current()`` on this thread.

    ``standalone`` records a ``tui --render-once`` or
    ``cctally-snapshot-measure`` build: it fills the single standalone slot
    instead of the ring, so it neither advances ``tick_seq`` nor lands in a
    dispatch count (§1.2).
    """
    ctx = TickContext(
        monotonic_ns=monotonic_ns or time.monotonic_ns,
        thread_time_ns=thread_time_ns or time.thread_time_ns,
        standalone=standalone,
    )
    _tls.tick = ctx
    return ctx


def _deep_size(obj, _seen=None) -> int:
    """Recursive ``sys.getsizeof`` over the owned state. Test-only.

    Each distinct object is counted once, so the interned enum strings the
    records share are not multiplied by the ring length.
    """
    if _seen is None:
        _seen = set()
    if id(obj) in _seen:
        return 0
    _seen.add(id(obj))
    total = sys.getsizeof(obj)
    if isinstance(obj, (str, bytes, int, float, bool, type(None))):
        return total
    if isinstance(obj, (dict, types.MappingProxyType)):
        for key, value in obj.items():
            total += _deep_size(key, _seen) + _deep_size(value, _seen)
        return total
    if isinstance(obj, (tuple, list, set, frozenset)):
        for item in obj:
            total += _deep_size(item, _seen)
        return total
    for field in getattr(type(obj), "__slots__", ()):
        total += _deep_size(getattr(obj, field, None), _seen)
    return total
