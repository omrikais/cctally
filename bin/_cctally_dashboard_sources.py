"""Dashboard-only, cache-backed provider read models for #294 S4."""
from __future__ import annotations

import bisect
import copy
import datetime as dt
import hashlib
import json
import itertools
import math
import os
import pathlib
import sqlite3
import sys
import contextlib
import contextvars
import functools
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType, SimpleNamespace
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

import _cctally_quota
from _cctally_core import get_week_start_name, without_tracebacks
from _cctally_cache import (
    _require_codex_service_tier, codex_root_scope_identity, codex_root_withheld,
)
from _cctally_quota import (
    QuotaProjectionIncomplete,
    QuotaSelectionDeadline,
    assert_projection_readable,
    codex_five_hour_partition_since,
    codex_five_hour_percent_at_crossing,
    codex_five_hour_readings_at_crossings,
    codex_quota_breakdown,
    codex_physical_mutation_seq,
    load_codex_quota_observations,
    load_codex_quota_projection_certificate,
)
from _cctally_source_analytics import (
    CodexProjectMetadataHealth,
    CodexThreadMetadataInventory,
    QualifiedMetadataUnavailable,
    RootedCodexAccountingEntry,
    has_cached_codex_accounting_entries,
    load_cached_rooted_codex_accounting_entries,
    load_codex_project_metadata_health,
    load_codex_thread_metadata_inventory,
    # #787 / #861: the dashboard's qualified read runs inside the snapshot
    # build's query scope over the build's own cache session, so it is the
    # query variant (no owner open, no sync), bound under the name this
    # module's readers and their tests have always used.
    query_qualified_codex_entries as load_qualified_codex_entries,
    probe_codex_detail_metadata_health,
)
from _lib_codex_metadata import (
    codex_metadata_is_malformed,
    decode_codex_project_metadata,
)
import _lib_log
import _lib_accounts
import _lib_perf
import _lib_snapshot_cache
import _lib_exact_sum
from _lib_retained_size import retained_size_bytes
from _lib_dashboard_sources import (
    CapabilityRecord,
    ProjectionCoherence,
    SourceDashboardState,
    SourceDashboardWarning,
    assess_codex_projection_coherence,
    alerted_at_order_key,
    alerted_at_order_key_sql,
    build_metadata_health,
    canonical_alerted_at,
    claude_stats_digest,
    combined_accounting_version,
    codex_stats_digest,
    dashboard_resource_key,
    exclude_unreadable,
    unreadable_alert_times,
)
from _lib_quota import (
    FUTURE_CLOCK_SKEW_SECONDS,
    QuotaWindowIdentity,
    build_blocks,
    build_history,
    forecast_quota,
    percent_milestones,
    quota_freshness,
    select_baseline,
    stale_after_seconds,
)
from _lib_milestone_history import cluster_by_reset_jitter
from _lib_jsonl import CodexEntry
from _lib_codex_account_adoption import ACCOUNT_WEEKLY_WINDOW_MINUTES
from _lib_blocks import OwnedWindow, partition_entries_by_owner
from _lib_codex_pools import (
    codex_five_hour_election_key,
    codex_history_is_model_scoped,
    codex_model_scoped_quota_pool,
    codex_quota_row_pool,
    is_model_scoped_codex_quota,
)
from _lib_codex_conversation import _display_title as _codex_display_title
from _lib_fmt import stable_sum
from _lib_aggregators import _aggregate_codex_buckets, codex_path_scope
from _lib_pricing import codex_entry_speed
from _lib_five_hour import (
    _FIVE_HOUR_JITTER_FLOOR_SECONDS,
    latest_five_hour_reading,
)
from _lib_source_analytics import (
    QualifiedCodexEntry,
    assign_collision_safe_project_labels,
    build_codex_project_result,
    collision_safe_project_label_map,
    opaque_project_key,
)
from _lib_source_identity import identity_path
from _lib_view_models import (
    CodexWeeklyView,
    build_codex_daily_view,
    build_codex_monthly_view,
    build_rooted_codex_session_view,
    build_codex_session_view,
)


UTC = dt.timezone.utc


_CODEX_SOURCE_ACCELERATOR_DIRTY = True
_CODEX_SOURCE_ACCELERATOR_DIRTY_LOCK = threading.Lock()
_CODEX_SOURCE_ACCELERATOR_GENERATION = 0
_CACHE_MISSING = object()


def _mark_codex_source_accelerators_dirty() -> None:
    """Record the first mutation since the last aggregate admission pass."""
    global _CODEX_SOURCE_ACCELERATOR_DIRTY
    global _CODEX_SOURCE_ACCELERATOR_GENERATION
    if _CODEX_SOURCE_ACCELERATOR_DIRTY:
        return
    with _CODEX_SOURCE_ACCELERATOR_DIRTY_LOCK:
        if not _CODEX_SOURCE_ACCELERATOR_DIRTY:
            _CODEX_SOURCE_ACCELERATOR_DIRTY = True
            _CODEX_SOURCE_ACCELERATOR_GENERATION += 1


#: Every mutation surface `_ObservedCacheMixin` accounts for, and the three it
#: deliberately classifies rather than accounts for.
#: `tests/test_retained_byte_accounting.py` DERIVES the surface it checks these
#: against from `dir(dict)` and `dir(OrderedDict)` on the running interpreter,
#: compared to a frozen snapshot of the names those types carried when this set
#: was written, so a mutator a future interpreter version adds is a test
#: failure rather than a silent desynchronisation between the running total and
#: the retained graph.
_OBSERVED_CACHE_ACCOUNTED_MUTATORS = frozenset({
    "__setitem__", "__delitem__", "clear", "pop", "popitem", "setdefault",
    "update",
})
#: Reordering changes eviction order and nothing else, so it adjusts no byte
#: total and marks nothing dirty — a memo HIT calls `move_to_end`, and dirtying
#: the accelerators on a read would make every read a generation. It DOES stamp
#: recency, because a reordering is the memo saying which entry it just used,
#: and an eviction order that could not see that would evict the hottest entry.
_OBSERVED_CACHE_REORDERING_MUTATORS = frozenset({"move_to_end"})
#: Refused outright. `dict.__ior__` mutates in place without routing through
#: `update`, so a `cache |= other` would move the retained graph while the
#: running total stood still. There is no caller; the refusal is what keeps it
#: that way.
_OBSERVED_CACHE_PROHIBITED_MUTATORS = frozenset({"__ior__"})
#: Population rather than mutation: `__init__` runs the C-level constructor,
#: which fills the mapping without routing through `__setitem__`. It is safe
#: only because the ledgers are initialised in the SAME call, immediately
#: before that constructor runs, so a fresh object's total and contents agree.
#: Re-invoking it on a live cache is what the classification forbids, and
#: `_ObservedCacheMixin.__init__` refuses that outright rather than leaving a
#: zeroed ledger beside a populated mapping.
_OBSERVED_CACHE_CONSTRUCTION_SURFACES = frozenset({"__init__"})
#: The names `dict` and `OrderedDict` carried when the classification above was
#: written, on CPython 3.13. The completeness test compares the RUNNING
#: interpreter's `dir()` against this, so a name either type gains later has to
#: be classified before the estate goes green again.
_OBSERVED_CACHE_KNOWN_MAPPING_NAMES = frozenset({
    "__class__", "__class_getitem__", "__contains__", "__delattr__",
    "__delitem__", "__dict__", "__dir__", "__doc__", "__eq__", "__format__",
    "__ge__", "__getattribute__", "__getitem__", "__getstate__", "__gt__",
    "__hash__", "__init__", "__init_subclass__", "__ior__", "__iter__",
    "__le__", "__len__", "__lt__", "__ne__", "__new__", "__or__",
    "__reduce__", "__reduce_ex__", "__repr__", "__reversed__", "__ror__",
    "__setattr__", "__setitem__", "__sizeof__", "__str__",
    "__subclasshook__", "clear", "copy", "fromkeys", "get", "items", "keys",
    "move_to_end", "pop", "popitem", "setdefault", "update", "values",
})


#: One monotonic clock for cache recency, so entries from different caches are
#: comparable when the budget has to choose between them.
_CODEX_SOURCE_RECENCY = 0
_CODEX_SOURCE_RECENCY_LOCK = threading.Lock()


def _next_cache_recency() -> int:
    global _CODEX_SOURCE_RECENCY
    with _CODEX_SOURCE_RECENCY_LOCK:
        _CODEX_SOURCE_RECENCY += 1
        return _CODEX_SOURCE_RECENCY


#: The build whose journal this thread's cache mutations belong to. A thread
#: with no open overlay journals nothing, which is what keeps eviction, reset
#: and test setup out of a build's rollback.
_CODEX_SOURCE_OVERLAY_STATE = threading.local()


def _journal_source_mutation(cache, key) -> None:
    """Record one key's prior state for the open build on this thread."""
    overlay = getattr(_CODEX_SOURCE_OVERLAY_STATE, "overlay", None)
    if overlay is not None:
        overlay.record(cache, key)


def _journal_source_removed(cache, key, prior) -> None:
    """Record a key whose prior value is only known after its removal."""
    overlay = getattr(_CODEX_SOURCE_OVERLAY_STATE, "overlay", None)
    if overlay is not None:
        overlay.record_removed(cache, key, prior)


def _owner_cache_section(function):
    """Run ``function`` as an owner section of the #862 FIX5 fold gate: an
    owner-side mutation of the source caches outside a build journal (see
    `_CODEX_SOURCE_FOLD_GATE`)."""
    @functools.wraps(function)
    def gated(*args, **kwargs):
        with _codex_owner_section():
            return function(*args, **kwargs)
    return gated


def _journal_source_clear(cache) -> None:
    overlay = getattr(_CODEX_SOURCE_OVERLAY_STATE, "overlay", None)
    if overlay is not None:
        overlay.record_all(cache)


class _ObservedCacheMixin:
    """Make every retained-cache mutation visible to aggregate admission.

    Two things happen at each mutation. The generation counter is bumped, which
    is what schedules aggregate admission, and the owner's RETAINED-BYTE TOTAL
    is adjusted by the delta this mutation makes. The second is what replaced
    the per-generation recursive traversal: the byte total is now known when
    the mutation returns, so nothing has to walk the whole retained graph
    afterwards to find it out.

    Each entry is charged ONCE, when it is admitted, by its owner's declared
    charge function (see `_CODEX_SOURCE_CACHE_OWNERS`), and the charge is
    retained beside the entry. A replacement subtracts the stored charge before
    it adds the new one, so a same-key overwrite cannot leave the old charge
    standing. A removal subtracts. An owner with no declared charge function
    accounts nothing and reports zero, which is the state of a cache during
    module import before `_declare_codex_source_cache_owner` reaches it.
    """

    #: Set by `_declare_codex_source_cache_owner`. `None` means "not a declared
    #: owner", which accounts nothing rather than guessing a charge.
    _cache_owner_name: str | None = None
    _cache_owner_charge = None

    def __init__(self, *args, **kwargs):
        # `dict.__init__` populates at C level without routing through
        # `__setitem__`, so it is a POPULATION surface rather than an accounted
        # mutation. It is sound exactly once, because the ledgers below are
        # created in the same call immediately before it runs. Re-invoking it
        # on a live cache would leave a zeroed ledger beside a populated
        # mapping — the silent desynchronisation the whole surface
        # classification exists to prevent — so it is refused rather than
        # left implicit. See `_OBSERVED_CACHE_CONSTRUCTION_SURFACES`.
        if "_cache_entry_bytes" in vars(self):
            raise TypeError(
                f"{type(self).__name__} refuses a second __init__; it "
                "populates without charging, which would zero the byte ledger "
                "beside a populated mapping")
        self._cache_entry_bytes: dict[object, int] = {}
        self._cache_entry_recency: dict[object, int] = {}
        self._cache_retained_bytes = 0
        super().__init__(*args, **kwargs)

    # ── recency, for byte-weighted segmented eviction ──────────────────────

    def touch(self, key) -> None:
        """Mark one entry as recently used.

        Recency is stamped on every WRITE, and read recency has to be declared
        by the reuse sites, because stamping it inside `get` would add a dict
        write per read and the adapter cache is read once per accounting row
        per build. The sites that return an entry without rewriting it are the
        ones that call this: a cache whose hits never say so would age while
        it was in constant use and be evicted first.
        """
        if key in self._cache_entry_bytes or key in self:
            self._cache_entry_recency[key] = _next_cache_recency()

    # ── the byte ledger ────────────────────────────────────────────────────

    @property
    def retained_owner_bytes(self) -> int:
        """This owner's charge for what it currently retains."""
        return int(self._cache_retained_bytes)

    def _charge(self, key, value) -> None:
        # RECENCY IS STAMPED FIRST, and unconditionally. A self-reported owner
        # has no per-entry charge, but it still has to age: when the stamp sat
        # after this early return, every key of every self-reported owner
        # carried recency 0 and therefore sorted as the coldest thing in the
        # process — so the quota memo, written last, and the whole visible
        # population were the first two buckets any over-budget pass evicted,
        # ahead of genuinely older and far cheaper buckets.
        self._cache_entry_recency[key] = _next_cache_recency()
        charge = self._cache_owner_charge
        if charge is None:
            return
        try:
            entry_bytes = int(charge(key, value))
        except Exception:  # noqa: BLE001 - a charge never fails a mutation
            # A charge that cannot be computed must not take the write with it.
            # Charging zero is the conservative direction: it understates the
            # total, and admission compares the total against a ceiling. The
            # failure is COUNTED rather than swallowed, on the same counter the
            # background verifier used to report its own failures on, so a
            # charge that has stopped working is visible in
            # `/api/debug/backend` instead of quietly deflating the total.
            global _CODEX_SOURCE_ACCELERATOR_MEASUREMENT_ERRORS
            _CODEX_SOURCE_ACCELERATOR_MEASUREMENT_ERRORS += 1
            entry_bytes = 0
        self._cache_entry_bytes[key] = entry_bytes
        self._cache_retained_bytes += entry_bytes

    def _discharge(self, key, *, replacing: bool = False) -> None:
        self._cache_entry_recency.pop(key, None)
        charge = self._cache_owner_charge
        if charge is None:
            return
        self._cache_retained_bytes -= self._cache_entry_bytes.pop(key, 0)
        # #862 §1 F3.3: an incremental charge keeps the components a key's
        # entry holds. A replacement releases the old ones inside the new
        # charge, after acquiring the new ones, so a component both carry is
        # never walked again; a removal releases them here.
        release = getattr(charge, "release", None)
        if release is not None and not replacing:
            release(key)

    def _discharge_all(self) -> None:
        self._cache_entry_recency.clear()
        charge = self._cache_owner_charge
        if charge is None:
            return
        self._cache_entry_bytes.clear()
        self._cache_retained_bytes = 0
        release_all = getattr(charge, "release_all", None)
        if release_all is not None:
            release_all()

    def eviction_candidates(self) -> "list[tuple[int, object, int]]":
        """`(recency, key, bytes)` for everything this owner could give up."""
        return [
            (int(self._cache_entry_recency.get(key, 0)), key,
             int(self._cache_entry_bytes.get(key, 0)))
            for key in tuple(self)
        ]

    # ── the accounted mutation surface ─────────────────────────────────────

    def _refuse_if_oversized(self, key) -> bool:
        """Never admit a single entry that alone exceeds the whole budget.

        This is the accelerator's counterpart to the quota memo's own
        never-admit branch. Admitting an oversized entry and discovering it on
        the NEXT admission pass is not the same thing: between the two the
        cache is over the ceiling, and the pass that finds it has to evict
        other buckets first because it works coldest-first and the oversized
        entry is the one just written. Refusing at the write means the result
        is computed and used by the caller that asked for it, and simply not
        retained — which is what "computed without admission" says.

        A self-reported owner has no per-entry charge and cannot answer this;
        it is bounded by its own admission meter instead.
        """
        if self._cache_owner_charge is None:
            return False
        if self._cache_entry_bytes.get(key, 0) <= (
                _CODEX_SOURCE_ACCELERATOR_MAX_BYTES):
            return False
        global _CODEX_SOURCE_ACCELERATOR_ADMISSION_REFUSALS
        _CODEX_SOURCE_ACCELERATOR_ADMISSION_REFUSALS += 1
        self._discharge(key)
        super().__delitem__(key)
        return True

    def __setitem__(self, key, value):
        _journal_source_mutation(self, key)
        # Subtract before adding: a same-key overwrite otherwise leaves the
        # superseded entry's charge standing in the running total forever.
        self._discharge(key, replacing=True)
        super().__setitem__(key, value)
        self._charge(key, value)
        self._refuse_if_oversized(key)
        _mark_codex_source_accelerators_dirty()

    def __delitem__(self, key):
        _journal_source_mutation(self, key)
        super().__delitem__(key)
        self._discharge(key)
        _mark_codex_source_accelerators_dirty()

    def clear(self):
        if self:
            _journal_source_clear(self)
            super().clear()
            self._discharge_all()
            _mark_codex_source_accelerators_dirty()

    def pop(self, key, default=_CACHE_MISSING):
        existed = key in self
        if existed:
            _journal_source_mutation(self, key)
        if default is _CACHE_MISSING:
            value = super().pop(key)
        else:
            value = super().pop(key, default)
        if existed:
            self._discharge(key)
            _mark_codex_source_accelerators_dirty()
        return value

    def popitem(self, *args, **kwargs):
        # The key is not known until the call returns, so the journal has to
        # take it afterwards. Recording an already-removed key still restores
        # it, because the prior value comes back with the journal entry.
        value = super().popitem(*args, **kwargs)
        _journal_source_removed(self, value[0], value[1])
        self._discharge(value[0])
        _mark_codex_source_accelerators_dirty()
        return value

    def setdefault(self, key, default=None):
        # #862 §1 F3.9 Q10. A hit returns the stored object and changes
        # nothing: no order, recency, bytes or generation. A miss goes through
        # the accounted setter exactly once, which owns journaling, charging,
        # oversized refusal and the dirty mark. Delegating to the base
        # `setdefault` charged an ordered map twice, because
        # `OrderedDict.setdefault` routes a miss through the overridden
        # `__setitem__` and the mixin then charged the key again. The
        # supplied default is returned directly, so a refused (oversized)
        # admission still hands the caller its result.
        if key in self:
            return super().__getitem__(key)
        self[key] = default
        return default

    def update(self, *args, **kwargs):
        before = len(self)
        # The keys are enumerated WITHOUT materialising a copy of the source
        # MAPPING. `dict(other)` here would reintroduce a full-container copy
        # on the restore path, which is one of the two copies this tranche
        # removes.
        #
        # A NON-MAPPING SOURCE IS MATERIALISED ONCE, because `dict.update`
        # accepts any iterable of pairs and a one-shot iterator can only be
        # walked once. Enumerating the keys out of the iterator and then
        # handing the exhausted iterator to `super().update` inserted nothing
        # and then raised `KeyError` charging keys that were never there —
        # `update(iter([("a", 1)]))` failed that way. Rebinding the argument to
        # the materialised pairs keeps `dict.update`'s documented contract.
        sources: list = []
        changed: list = []
        for source in args:
            if hasattr(source, "keys"):
                sources.append(source)
                changed.extend(source.keys())
            else:
                pairs = list(source)
                sources.append(pairs)
                changed.extend(key for key, _value in pairs)
        changed.extend(kwargs)
        # ONE KEY, ONE CHARGE. `dict.update` accepts a key in the positional
        # source AND in `kwargs`, and it appeared twice in `changed`: the
        # discharge loop subtracted it once and then subtracted nothing, while
        # the charge loop ADDED it twice against a `_cache_entry_bytes` that
        # holds it once. The running total then stood permanently above the
        # graph it describes and the caches evicted early for the life of the
        # process, and nothing raised. `dict.fromkeys` deduplicates in
        # first-seen order, which is the order the journal and the discharge
        # loop want anyway.
        changed = list(dict.fromkeys(changed))
        for key in changed:
            _journal_source_mutation(self, key)
            self._discharge(key, replacing=True)
        super().update(*sources, **kwargs)
        for key in changed:
            self._charge(key, self[key])
        if args or kwargs or len(self) != before:
            _mark_codex_source_accelerators_dirty()

    def __ior__(self, other):
        raise TypeError(
            f"{type(self).__name__} refuses |=; use update() so the retained-"
            "byte total moves with the entry")


class _ObservedDict(_ObservedCacheMixin, dict):
    pass


class _ObservedOrderedDict(_ObservedCacheMixin, OrderedDict):
    def move_to_end(self, key, last=True):
        """Reorder, and stamp recency — a reordering IS a use.

        `OrderedDict.move_to_end` is how the quota memo records a hit, and it
        is the only signal that memo emits on one. Leaving it unstamped made
        every memoized entry look untouched since it was written, which is what
        put the most recently used quota window at the head of the eviction
        order. It adjusts no byte total and marks nothing dirty, because
        dirtying the accelerators on a read would make every read a generation.
        """
        super().move_to_end(key, last)
        self._cache_entry_recency[key] = _next_cache_recency()


_CODEX_QUOTA_OBSERVATION_MAX_ENTRIES = 32
_CODEX_QUOTA_OBSERVATION_MAX_BYTES = 64 * 1024 * 1024
_CODEX_QUOTA_OBSERVATION_CACHE: "OrderedDict[object, tuple[object, ...]]" = (
    _ObservedOrderedDict())
_CODEX_QUOTA_OBSERVATION_CACHE_SIZES: dict[object, int] = {}
_CODEX_QUOTA_OBSERVATION_CACHE_BYTES = 0
_CODEX_QUOTA_OBSERVATION_CACHE_EVICTIONS = 0
_CODEX_QUOTA_OBSERVATION_CACHE_FALLBACKS = 0
_CODEX_QUOTA_OBSERVATION_CACHE_LOCK = threading.Lock()


def reset_codex_quota_observation_cache() -> None:
    """Discard #582's value-only quota-read memo. TEST HOOK — no production caller.

    Since #583 S5 removed the per-build clear, nothing in the shipped code path
    calls this: the memo is invalidated by its key moving, never by a caller
    emptying it. It survives as the isolation hook the pytest fixtures and the
    cold-reference comparisons use, and `_codex_source_caches` is what the
    build's own checkpoint/restore goes through.
    """
    global _CODEX_QUOTA_OBSERVATION_CACHE_BYTES
    global _CODEX_QUOTA_OBSERVATION_CACHE_EVICTIONS
    global _CODEX_QUOTA_OBSERVATION_CACHE_FALLBACKS
    with _CODEX_QUOTA_OBSERVATION_CACHE_LOCK:
        _CODEX_QUOTA_OBSERVATION_CACHE.clear()
        _CODEX_QUOTA_OBSERVATION_CACHE_SIZES.clear()
        _CODEX_QUOTA_OBSERVATION_CACHE_BYTES = 0
        _CODEX_QUOTA_OBSERVATION_CACHE_EVICTIONS = 0
        _CODEX_QUOTA_OBSERVATION_CACHE_FALLBACKS = 0


def codex_quota_observation_cache_stats() -> Mapping[str, int]:
    """Retained-byte admission and eviction evidence for the #618 memo."""
    with _CODEX_QUOTA_OBSERVATION_CACHE_LOCK:
        return MappingProxyType({
            "estimatedBytes": int(_CODEX_QUOTA_OBSERVATION_CACHE_BYTES),
            "maxBytes": int(_CODEX_QUOTA_OBSERVATION_MAX_BYTES),
            "entryCount": len(_CODEX_QUOTA_OBSERVATION_CACHE),
            "maxEntries": int(_CODEX_QUOTA_OBSERVATION_MAX_ENTRIES),
            "evictionCount": int(_CODEX_QUOTA_OBSERVATION_CACHE_EVICTIONS),
            "fallbackCount": int(_CODEX_QUOTA_OBSERVATION_CACHE_FALLBACKS),
        })


def _quota_observation_cache_checkpoint() -> tuple[dict, int, int, int, tuple]:
    """The memo's byte ledger, its counters, AND its LRU key order.

    THE ORDER IS CHECKPOINTED OUTRIGHT, because the journal cannot reconstruct
    it. Replaying a journal in reverse reinstates the prior order only when the
    build's removals were last-in-first-out, and this memo evicts with
    `popitem(last=False)`, which takes the OLDEST key; re-assigning that key
    afterwards appends it at the young end. Worse, a memo HIT calls
    `move_to_end`, which is a reordering the journal does not record at all, so
    a build that only READ the memo and was then discarded would leave it
    permanently reordered. Thirty-two keys is a cheap thing to remember, and
    remembering it is the only way the overlay bundle's ordering claim is true.
    """
    with _CODEX_QUOTA_OBSERVATION_CACHE_LOCK:
        return (
            dict(_CODEX_QUOTA_OBSERVATION_CACHE_SIZES),
            int(_CODEX_QUOTA_OBSERVATION_CACHE_BYTES),
            int(_CODEX_QUOTA_OBSERVATION_CACHE_EVICTIONS),
            int(_CODEX_QUOTA_OBSERVATION_CACHE_FALLBACKS),
            tuple(_CODEX_QUOTA_OBSERVATION_CACHE),
        )


def _restore_quota_observation_cache_checkpoint(checkpoint) -> None:
    global _CODEX_QUOTA_OBSERVATION_CACHE_BYTES
    global _CODEX_QUOTA_OBSERVATION_CACHE_EVICTIONS
    global _CODEX_QUOTA_OBSERVATION_CACHE_FALLBACKS
    sizes, retained_bytes, evictions, fallbacks, order = checkpoint
    with _CODEX_QUOTA_OBSERVATION_CACHE_LOCK:
        _CODEX_QUOTA_OBSERVATION_CACHE_SIZES.clear()
        _CODEX_QUOTA_OBSERVATION_CACHE_SIZES.update(sizes)
        _CODEX_QUOTA_OBSERVATION_CACHE_BYTES = int(retained_bytes)
        _CODEX_QUOTA_OBSERVATION_CACHE_EVICTIONS = int(evictions)
        _CODEX_QUOTA_OBSERVATION_CACHE_FALLBACKS = int(fallbacks)
        # Reinstate the eviction order the build started from. The journal has
        # already restored WHICH keys are resident; this restores the order
        # they were in, for the two reasons `_quota_observation_cache_checkpoint`
        # gives. Keys the checkpoint does not name are left where they are
        # rather than dropped, because membership is the journal's business and
        # a restore that also deleted would undo a key this build never wrote.
        for key in order:
            if key in _CODEX_QUOTA_OBSERVATION_CACHE:
                _CODEX_QUOTA_OBSERVATION_CACHE.move_to_end(key)


def _codex_quota_reuse_identity(
    cache_conn, stats_conn, *, stats_identity: tuple | None = None,
) -> tuple | None:
    """The full invalidation basis for the cross-build quota memo (#583 S5).

    The cache legs alone are not sufficient. ``_build_codex_source_state`` used
    to discard this memo on every build precisely because a stats-side
    decoration or account-registry change advances no cache.db leg, so a key
    built only from cache.db would not move for a mutation that changes the
    answer. Returning ``None`` means "cannot establish identity", and every
    caller must treat that as a cold read rather than as a cache hit.

    Six legs, in two halves. The cache.db half is the quota change ledger's
    high-water sequence, the window-attribution revision and the ``main``
    database path -- an unreadable ledger or an absent ledger table is not an
    idle ledger, so both return ``None``. The stats.db half is the three
    digests the build already computes for its own composite signature
    (``bin/_cctally_tui.py``), reused rather than replaced by a fourth
    identity.

    ``stats_identity`` is that reuse, made literal: the caller passes
    ``(codex_stats_digest, accounts_identity_digest, claude_stats_digest)``
    already computed for its own signature and this function does not recompute
    them. Deriving them here is not cheap -- the three helpers issue twelve
    stats.db statements, several of them whole-relation scans with an ``ORDER
    BY``, plus one uncached filesystem read per configured provider root once
    the ``accounts`` registry is non-empty. Measured on a copy of the real store
    (276,391 retained Codex quota rows), warm, five samples after one untimed
    warm-up: 35.2 ms median, range 33.1-35.7 ms per derivation.

    Without a supplied identity the digests are derived here, and then the
    projection gate applies. ``codex_stats_digest``'s relations include
    ``quota_projection_state`` and ``quota_window_blocks``, whose read site is
    classified ``gate_at_caller`` in ``_cctally_quota.PROJECTION_READ_SITE_
    ACTIONS`` precisely because that kernel may not import the gate; this
    function is therefore named in ``PROJECTION_GATE_CALLERS`` and runs it. An
    incomplete projection returns ``None`` rather than propagating, because the
    honest answer for a REUSE IDENTITY is "cannot establish identity" and the
    fail-safe for that is a cold read. Nothing is suppressed by swallowing it:
    every caller of this memo runs a gated projection read of its own within a
    few statements -- ``codex_projection_coherence`` on the build path -- so the
    retry signal still reaches whoever owns the transaction.

    A ``stats_identity`` of the wrong shape is the one input that RAISES instead
    of returning ``None``, and the two cases are different in kind. Everything
    above is an environmental inability to establish an identity -- an absent
    ledger table, an unreadable database, an incomplete projection -- for which
    a cold read is the correct degrade. A caller that hands this function a
    two-element tuple has a defect in the caller, and taking the cold path for
    it would leave the memo permanently and silently disabled. It is unreachable
    from the production callers, all of which pass either ``None`` or
    ``DashboardReadContext.stats_identity``.
    """
    if not isinstance(cache_conn, sqlite3.Connection):
        return None
    if stats_identity is not None:
        if not isinstance(stats_identity, tuple) or len(stats_identity) != 3:
            raise ValueError(
                "stats_identity must be the three-digest tuple or None")
    elif not isinstance(stats_conn, sqlite3.Connection):
        return None
    # #857: the cache.db legs are read through the snapshot-cache kernel, which
    # states each leg's query once and shares it with the doctor's quota probe
    # and the dashboard's quota-dependency identity.
    db_path = _lib_snapshot_cache.codex_main_database_path(cache_conn)
    legs = _lib_snapshot_cache.codex_quota_observation_legs(cache_conn)
    if db_path is None or legs is None:
        return None
    if stats_identity is None:
        try:
            assert_projection_readable(stats_conn)
            stats_identity = (
                codex_stats_digest(stats_conn),
                accounts_identity_digest(stats_conn),
                claude_stats_digest(stats_conn),
            )
        except QuotaProjectionIncomplete:
            return None
        except sqlite3.Error:
            return None
    return (db_path, *legs, *stats_identity)


def _cached_codex_quota_observations(**kwargs) -> tuple[object, ...]:
    """Reuse bounded quota reads while their dedicated mutation stream is idle.

    #583 S5: the memo now survives across source builds, so the key must carry
    the stats-side identity as well as the cache.db legs. ``stats_conn``,
    ``stats_identity`` and ``memoize`` are memo-only inputs; none is forwarded
    to the loader. A caller that already holds the three digests passes
    ``stats_identity`` so they are not recomputed once per memo call.

    ``memoize=False`` is the opt-out for a key that CANNOT match, and it is a
    cost decision rather than a correctness one. A caller whose key carries the
    tick instant -- ``active_at=now`` and a ``now``-derived
    ``captured_at_or_after`` -- moves both terms on every call, so it can never
    read a prior entry. Going through the memo anyway would establish an
    identity it cannot use (35 ms of stats.db work when no ``stats_identity`` is
    supplied) and retain a result nobody can hit, which also evicts the
    clock-free entries that DO reuse, because the memo is discarded whole on
    reaching 32 entries.

    THE GENERATION CONTRACT IS WEAKER THAN IT WAS, and the next reader of
    ``_tui_build_source_bundle``'s pin needs to know exactly how. This dict is a
    plain module global with no ``_assert_owner``, and the per-build clear that
    used to stand in ``_build_codex_source_state`` is gone, so an entry
    populated on a non-builder path -- the share render or the per-request
    cycle-detail route, from an unpinned connection at whatever cache generation
    it saw -- can now be served to the builder INSIDE its pinned read
    transaction. Before #583 S5 every cache-backed read inside that pin was
    physically issued on the pinned connection.

    What still holds, and why that is safe:

    * Every read the builder issues ITSELF still runs on the pinned connection
      and sees the frozen generation. Only a memo HIT returns rows another
      caller loaded, and after the ``memoize=False`` sites above the sole read
      that can hit inside a build is the five-hour correlation read.
    * A hit requires the whole key to match, and the key is the invalidation
      basis: the ``main`` database path, ``quota_window_change_log``'s
      high-water sequence, ``codex_window_attribution_revision`` and the three
      stats digests. Every ``quota_window_snapshots`` mutation is recorded by
      the three ledger triggers in ``bin/_cctally_db.py``
      (``trg_qws_ledger_ins`` / ``_del`` / ``_upd``, the last firing on the
      semantic column set the loader interprets), and the attribution overlay
      bumps its revision in the same transaction as the rows it applies
      (``bin/_cctally_journal.py``). A retained value is therefore served only
      while the evidence it was derived from has not moved, whatever generation
      the connection that loaded it was on.
    * The value is a tuple of frozen ``QuotaObservation``s, so a hit hands back
      no cursor, connection or lazily-read state belonging to the other caller.
    """
    stats_conn = kwargs.pop("stats_conn", None)
    stats_identity = kwargs.pop("stats_identity", None)
    memoize = bool(kwargs.pop("memoize", True))
    # #973 A2-4: every dashboard quota read is a presentation read, withheld
    # while the cache holds the quota recovery obligation (on the read's own
    # snapshot).
    kwargs.setdefault("withhold_during_recovery", True)
    conn = kwargs.get("cache_conn")
    if (
        not memoize or not isinstance(conn, sqlite3.Connection)
        # #888 S2 item 3: the accumulator is filled by the read itself, so a
        # memo hit would hand back rows without their deadline.
        or kwargs.get("selection_deadline") is not None
    ):
        return load_codex_quota_observations(**kwargs)
    withheld = (_cctally_quota.codex_quota_withheld_reason(
        conn, source_root_keys=kwargs.get("source_root_keys"))
        if kwargs["withhold_during_recovery"] else None)
    if withheld is not None:
        # Withheld, and never memoized: the obligation's final transaction
        # need not move the change ledger this key is built from. The reason
        # goes to the caller exactly as the direct read reports it.
        reason_out = kwargs.get("withheld_reason_out")
        if reason_out is not None:
            reason_out.append(withheld)
        return ()
    identity = _codex_quota_reuse_identity(
        conn, stats_conn, stats_identity=stats_identity)
    if identity is None:
        return load_codex_quota_observations(**kwargs)
    roots = kwargs.get("source_root_keys")
    physical_signatures = kwargs.get("physical_signatures")
    physical_groups = kwargs.get("physical_groups")
    key = (
        id(load_codex_quota_observations),
        identity,
        None if roots is None else tuple(sorted(str(root) for root in roots)),
        kwargs.get("captured_at_or_after"),
        kwargs.get("active_at"),
        kwargs.get("max_rows"),
        None if physical_signatures is None else tuple(sorted(
            (str(name), str(value))
            for name, value in physical_signatures.items()
        )),
        kwargs.get("canonical_resets_between"),
        None if physical_groups is None else tuple(sorted(physical_groups)),
        bool(kwargs.get("latest_per_identity", False)),
        kwargs.get("withhold_during_recovery"),
    )
    with _CODEX_QUOTA_OBSERVATION_CACHE_LOCK:
        cached = _CODEX_QUOTA_OBSERVATION_CACHE.get(key)
        if cached is not None:
            _CODEX_QUOTA_OBSERVATION_CACHE.move_to_end(key)
            return cached
    loaded = tuple(load_codex_quota_observations(**kwargs))
    entry_bytes = retained_size_bytes(
        (key, loaded), stop_after=_CODEX_QUOTA_OBSERVATION_MAX_BYTES)
    global _CODEX_QUOTA_OBSERVATION_CACHE_BYTES
    global _CODEX_QUOTA_OBSERVATION_CACHE_EVICTIONS
    global _CODEX_QUOTA_OBSERVATION_CACHE_FALLBACKS
    with _CODEX_QUOTA_OBSERVATION_CACHE_LOCK:
        # Another request may have filled this identity while the loader ran.
        cached = _CODEX_QUOTA_OBSERVATION_CACHE.get(key)
        if cached is not None:
            _CODEX_QUOTA_OBSERVATION_CACHE.move_to_end(key)
            return cached
        if entry_bytes > _CODEX_QUOTA_OBSERVATION_MAX_BYTES:
            _CODEX_QUOTA_OBSERVATION_CACHE_FALLBACKS += 1
            return loaded
        while _CODEX_QUOTA_OBSERVATION_CACHE and (
            len(_CODEX_QUOTA_OBSERVATION_CACHE)
                >= _CODEX_QUOTA_OBSERVATION_MAX_ENTRIES
            or _CODEX_QUOTA_OBSERVATION_CACHE_BYTES + entry_bytes
                > _CODEX_QUOTA_OBSERVATION_MAX_BYTES
        ):
            old_key, _old_value = _CODEX_QUOTA_OBSERVATION_CACHE.popitem(
                last=False)
            _CODEX_QUOTA_OBSERVATION_CACHE_BYTES -= (
                _CODEX_QUOTA_OBSERVATION_CACHE_SIZES.pop(old_key))
            _CODEX_QUOTA_OBSERVATION_CACHE_EVICTIONS += 1
        _CODEX_QUOTA_OBSERVATION_CACHE[key] = loaded
        _CODEX_QUOTA_OBSERVATION_CACHE_SIZES[key] = entry_bytes
        _CODEX_QUOTA_OBSERVATION_CACHE_BYTES += entry_bytes
    return loaded
SOURCE_HISTORY_LIMIT = 250
DASHBOARD_QUOTA_OBSERVATION_LIMIT = 1000
DASHBOARD_QUOTA_RECENT_DAYS = 35


def accounts_identity_digest(stats_conn: sqlite3.Connection) -> str:
    """Digest of the account registry + the providers' live active-account state
    (#341 spec §4 finding 9 — the identity-only invalidation signal).

    Empty when NO account has ever been observed (the ``accounts`` registry is
    empty): every <=1-account install and every pre-accounts fixture is
    byte-neutral (the caller never appends an empty digest to a version/idle
    signature), and no identity-file read happens on the idle path. Once accounts
    exist it folds together (a) each registry row's ``account_key`` / provider /
    label / label_source — catching a new account observed or a label edit — and
    (b) the CURRENTLY-active account keys (``resolve_active_account_keys`` reads
    ``~/.claude.json`` + each Codex root's ``auth.json``, stable-read + best
    effort) — catching an in-place account SWITCH with zero new ingested rows.
    Folded into both the outer dispatch/idle signature and each physical source's
    ``data_version``, so a switch rebuilds the source state (flipping the
    ``active`` marker) on the very next tick without any new rows.
    """
    return _accounts_digest_of(_accounts_registry_parts(stats_conn))


def _accounts_registry_parts(
    stats_conn: sqlite3.Connection,
) -> "list[str] | None":
    """The digest's registry half (a), or ``None`` for its empty case. Apart
    from the identity files, so a read unit need not span them (#1218)."""
    try:
        # #1145 S2 §6.8: scoped to Claude and Codex, before the empty fast
        # path and in the row read, so an Antigravity account observed or
        # labelled never invalidates a Claude or Codex snapshot.
        row = stats_conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE provider IN ('claude','codex')"
        ).fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None  # no account ever observed -> byte-stable, no identity I/O
    parts: list[str] = []
    try:
        for r in stats_conn.execute(
            "SELECT account_key, provider, label, label_source FROM accounts "
            "WHERE provider IN ('claude','codex') ORDER BY provider, account_key"
        ):
            parts.append(f"{r[0]}|{r[1]}|{r[2] or ''}|{r[3] or ''}")
    except sqlite3.Error:
        pass
    return parts


def _accounts_digest_of(parts: "list[str] | None") -> str:
    """The digest over the registry half and the active accounts (b)."""
    if parts is None:
        return ""
    try:
        import _cctally_account
        active = sorted(_cctally_account.resolve_active_account_keys())
    except Exception:
        active = []
    parts = [*parts, "active\x1f" + ",".join(active)]
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:16]


class CodexCycleUnavailable(RuntimeError):
    """No single active native seven-day boundary can bound hero accounting."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class SourceCapabilityUnavailable(ValueError):
    """A source is not a physical owner or cannot serve a resource domain."""


class SourceResourceNotFound(LookupError):
    """A valid opaque resource key has no row in its provider state."""


class SourceResourceStale(LookupError):
    """A listed resource can no longer be shown as its listing states it."""


@dataclass(frozen=True)
class CodexCycleBoundary:
    """The one active native subscription cycle usable for hero accounting."""

    window_minutes: int
    start_at: dt.datetime
    resets_at: dt.datetime
    # Root provenance is server-only accounting input, never public wire data.
    source_root_keys: tuple[str, ...]
    used_percent: float | None = None
    # Exact server-side quota identity selected for the hero. It is never
    # serialized; milestone-history keys hash it opaquely.
    quota_identity: QuotaWindowIdentity | None = None
    # #350: whether this boundary won the §3.2 ranking on STALE evidence (no
    # fresh boundary existed for the account). Backward-looking actuals stay
    # bounded, but the hero discloses it through ``hero.cycle_freshness``.
    evidence_stale: bool = False


@dataclass(frozen=True)
class CodexWeeklyPeriod:
    """One non-overlapping observed native seven-day quota cycle segment."""

    start_at: dt.datetime
    end_at: dt.datetime
    source_root_keys: tuple[str, ...]
    used_percent: float | None = None
    account_keys: tuple[str, ...] = ()


def _codex_history_row_is_model_scoped(row: object) -> bool:
    """Whether a SERIALIZED Codex quota history row sits outside account quota.

    The single predicate both the initial build (``_quota_read_model``) and the
    idle refresh (``refresh_codex_source_clock``) consult, so the two paths
    cannot drift apart: the build stamps ``model_scoped`` from
    ``codex_history_is_model_scoped`` and then asks THIS function about the row
    it just built, and the refresh — which only ever sees the serialized row —
    asks the same function. Fixing one path and not the other is exactly how
    the quota summary and its idle refresh would disagree (#373 spec §7.2).

    The key is additive and OMITTED when false (spec §7.3), so a row without it
    is standard account quota and every fixture that has no model-scoped window
    serializes byte-identically.
    """
    return bool(isinstance(row, Mapping) and row.get("model_scoped"))


def _active_row_from_history(
    history_row: Mapping[str, object], *, now_utc: dt.datetime,
) -> dict[str, object] | None:
    """Project a serialized quota history row onto its ``summary.active[]`` row.

    #429 §4.1. The ONE home for the active-window predicate and the active-row
    shape, so the initial build and ``refresh_codex_source_clock`` cannot
    disagree about what ``captured_at`` means — the defect this fixes. Callers
    must keep no separate copy of any part of the predicate, including the #373
    model-pool exclusion: a live Spark/foreign-pool window must never reach an
    account-level aggregate.

    Both call sites see the same serialized shape. The clock's forecast refresh
    rewrites ``status``, ``remaining_seconds`` and ``projected_percent`` but
    never ``current_percent`` or ``resets_at``, so the fields read here are
    identical at build time and at every tick.

    #428: the liveness predicate and the emitted ``resets_at`` are the SAME
    ``forecast.resets_at``, which is ``baseline.canonical_resets_at``
    (``_lib_quota.forecast_quota``). The client compares ``active[].resets_at``
    against ``hero.cycle.resets_at`` (``activeWeeklyKeys``) to decide which
    weekly history is the live one, so both must carry that one anchor.
    """
    if _codex_history_row_is_model_scoped(history_row):
        return None
    forecast = history_row.get("forecast")
    if not isinstance(forecast, Mapping):
        return None
    current = forecast.get("current_percent")
    if not isinstance(current, (int, float)) or isinstance(current, bool):
        return None
    resets_at = forecast.get("resets_at")
    try:
        reset = dt.datetime.fromisoformat(
            str(resets_at).replace("Z", "+00:00")
        ).astimezone(UTC)
    except (TypeError, ValueError):
        return None
    if reset <= now_utc:
        return None
    row: dict[str, object] = {
        "key": history_row.get("key"),
        "current_percent": current,
        # #429 §3: evidence recency — the newest PHYSICAL observation, the same
        # one that produced this row's `freshness` and `stale_after_seconds`.
        # Not the interpreted baseline, which is a value axis and belongs to
        # `current_percent` alone.
        "captured_at": history_row.get("captured_at"),
        "resets_at": resets_at,
        "freshness": history_row.get("freshness"),
        "stale_after_seconds": history_row.get("stale_after_seconds"),
    }
    account_key = history_row.get("account_key")
    if account_key:
        row["account_key"] = account_key
    # #1222: set by the build when the winner's key is shared.
    if history_row.get("current_weekly"):
        row["current_weekly"] = True
    return row


def _resolve_codex_weekly_cycle(
    observations: Iterable[object],
    now_utc: dt.datetime,
) -> list[CodexCycleBoundary]:
    """Resolve one active 10,080-minute native cycle PER ACCOUNT (#341 spec §4).

    Returns a list with one :class:`CodexCycleBoundary` per account that has
    exactly one active weekly boundary — N simultaneously-active account cycles
    are each valid instead of collapsing to ``CodexCycleUnavailable("conflicting")``.
    ``conflicting`` now fires only for a genuine conflict WITHIN one account.
    Raises ``CodexCycleUnavailable`` only when NO account yields a live cycle. A
    single-account install returns a 1-element list = today's boundary
    byte-for-byte (the hero path is unchanged, spec R8).

    #350 — FRESH-FIRST ranking (spec §3.2). Codex has no background quota poll,
    so ``stale_after_seconds(10_080) == 3600`` makes an idle weekly observation
    stale after exactly one hour. Discarding a stale-but-ACTIVE boundary blanked
    the hero's backward-looking actuals even though the spend was never lost, so
    each account's weekly boundaries that contain ``now`` are collected into a
    fresh set and a stale set and ranked:

    1. exactly one FRESH boundary -> valid, cycle fresh;
    2. else, no fresh boundaries and exactly one STALE boundary -> valid, cycle
       stale (``CodexCycleBoundary.evidence_stale``, surfaced as the additive
       ``hero.cycle_freshness``);
    3. else -> invalid, with today's ``conflicting``/``stale``/``missing`` reason.

    Fresh-first ordering is load-bearing: a flat count over the union would
    regress one-fresh-plus-one-stale, which resolves valid today. Only the EXACT
    ``"stale"`` freshness state is eligible — ``"future"`` (a capture ahead of
    ``now``) and ``"unavailable"`` stay invalid and keep today's reason.
    """
    fresh_by_account: dict[str, dict[tuple[int, dt.datetime], list[tuple[object, object]]]] = {}
    stale_by_account: dict[str, dict[tuple[int, dt.datetime], list[tuple[object, object]]]] = {}
    accounts_seen: set[str] = set()
    ineligible_by_account: dict[str, bool] = {}
    for history in build_history(tuple(observations)):
        if history.identity.window_minutes != 10_080:
            continue
        # The baseline observation is the §7.1 label authority, so it is
        # resolved BEFORE classification wherever the call site has one.
        baseline = select_baseline(history.observations, now_utc)
        if codex_history_is_model_scoped(history, baseline=baseline):
            continue
        account = history.identity.account_key
        accounts_seen.add(account)
        # #428: the CANONICAL anchor, never the raw provider reset. Blocks and
        # milestones are keyed on the anchor (#416 §4.1), so publishing the raw
        # value here mints a second spelling of one window — and the client's
        # current-cycle milestone filter matches `resets_at` exactly, so the
        # ladder empties for precisely the jittered cycles canonicalization
        # exists to collapse. Liveness rides the same instant the hero shows.
        # #599: a future reset is not active when its nominal start is also in
        # the future; admitting it makes the bounded accounting range empty.
        if (
            baseline is None
            or baseline.canonical_resets_at <= now_utc
            or baseline.canonical_resets_at - dt.timedelta(
                minutes=history.identity.window_minutes
            ) >= now_utc
        ):
            continue
        state = quota_freshness(history.physical_observations, now_utc).state
        boundary = (history.identity.window_minutes, baseline.canonical_resets_at)
        if state == "fresh":
            bucket = fresh_by_account
        elif state == "stale":
            bucket = stale_by_account
        else:
            # "future"/"unavailable" evidence is never a stale fallback; it keeps
            # today's non-fresh reason so the envelope degrades exactly as before.
            ineligible_by_account[account] = True
            continue
        bucket.setdefault(account, {}).setdefault(boundary, []).append((history, baseline))
    cycles: list[CodexCycleBoundary] = []
    reasons: list[str] = []
    for account in sorted(accounts_seen | set(fresh_by_account) | set(stale_by_account)):
        fresh_boundaries = fresh_by_account.get(account, {})
        stale_boundaries = stale_by_account.get(account, {})
        if len(fresh_boundaries) == 1:
            boundaries, evidence_stale = fresh_boundaries, False
        elif not fresh_boundaries and len(stale_boundaries) == 1:
            boundaries, evidence_stale = stale_boundaries, True
        else:
            # Within one account: >=2 fresh, or no fresh and >=2 stale ->
            # conflicting; nothing eligible -> today's stale/missing reason.
            reasons.append(
                "conflicting" if (fresh_boundaries or stale_boundaries)
                else ("stale" if ineligible_by_account.get(account) else "missing")
            )
            continue
        (window_minutes, resets_at), candidates = next(iter(boundaries.items()))
        # Preserve the existing hero's max-used-percent choice, then pin every
        # remaining tie deterministically. The selected full identity—not the
        # union of sibling roots/slots/limits—owns the account's hero cycle.
        # #1222: the baseline's capture is no tie-breaker. It is the first row
        # of a run of equal readings, so it depends on how much of the run the
        # bounded read returned.
        history, baseline = max(
            candidates,
            key=lambda item: (
                float(item[1].used_percent),
                item[0].identity.source_root_key,
                item[0].identity.logical_limit_key,
                item[0].identity.observed_slot,
            ),
        )
        selected_identity = history.identity
        cycles.append(CodexCycleBoundary(
            window_minutes=window_minutes,
            start_at=resets_at - dt.timedelta(minutes=window_minutes),
            resets_at=resets_at,
            source_root_keys=(selected_identity.source_root_key,),
            used_percent=float(baseline.used_percent),
            quota_identity=selected_identity,
            evidence_stale=evidence_stale,
        ))
    if not cycles:
        # Aggregate reason: for a single account this is exactly the old reason
        # (byte-stable); across accounts, conflicting > stale > missing.
        if "conflicting" in reasons:
            raise CodexCycleUnavailable("conflicting")
        if "stale" in reasons:
            raise CodexCycleUnavailable("stale")
        raise CodexCycleUnavailable("missing")
    return cycles


def codex_quota_roots(
    active_roots: Iterable[str], root_scope: object | None,
) -> tuple[str, ...]:
    """The registry roots a DISPLAYED Codex quota read may name (#1108 §3.4).

    A root the read scope withholds (a retired root while its prune debt is
    pending) is dropped before every bounded read, so it can neither take a
    row cap nor merge its percent or boundaries into the current root's.
    Physical consumers (projection coherence, the ingest backlog) keep the
    registry roots. ``None`` withholds nothing, so the tuple is unchanged.
    """
    return tuple(
        root for root in active_roots
        if not codex_root_withheld(root_scope, root)
    )


def resolve_codex_cycle_detail_identity(
    cache_conn,
    *,
    source_root_keys: Iterable[str],
    now_utc: dt.datetime,
    account_key: str | None = None,
    stats_conn=None,
    root_scope: object | None = None,
):
    """The live-cycle identity for a per-request Codex cycle-DETAIL read (#373).

    The cycle INDEX is built with the hero's live ``CodexCycleBoundary``; the
    detail route runs outside the snapshot build and has no envelope, so it used
    to pass a stub carrying no ``resets_at``. The former future-reset proxy then
    reported ``is_current: true`` for every future-ending cycle — including a
    historic one that an early re-anchor had already closed. Resolving the same
    boundary here is what makes one cycle key describe one cycle on both routes.

    ``source_root_keys`` scopes the returned identity's cycle LOOKUP (the caller
    passes every retained Codex root, so a just-closed cycle stays fetchable);
    the live boundary itself is resolved from the active roots' observations,
    exactly as the source build does.

    ``account_key`` (#416 QA sweep) picks the LIVE boundary belonging to the
    account the route is focused on. ``_resolve_codex_weekly_cycle`` returns one
    boundary per account and this function used ``cycles[0]`` — the first
    account by sorted key — unconditionally, while ``build_codex_cycle_detail``
    was already given the account predicate. So a focused read enumerated
    account B's cycles and judged them against account A's reset: no candidate
    falls inside ``CODEX_CYCLE_JITTER_FLOOR_SECONDS`` of a foreign boundary, so
    ``_select_live_physical_cycle`` returned ``None`` and B's own live cycle
    lost both its ``is_current`` flag and the §7.4 no-clip guard — the exact
    index/detail disagreement #373 closed, re-opened one account over.

    An account with no live weekly cycle resolves to NO boundary rather than a
    sibling's: an unarmed guard is today's honest degrade, a foreign boundary is
    a wrong answer. ``None`` keeps the merged representative and is byte-stable.

    ``root_scope`` (#1108) is the published snapshot's read scope: the live
    boundary is resolved from current roots only, as the source build does.
    The cycle LOOKUP keys (``source_root_keys``) stay every retained root.

    Degrades to a bare-roots identity — today's behaviour — whenever no live
    cycle resolves. The clip guard stays unarmed on that identity by design
    (``_boundary_has_live_reset``), so the detail keeps clipping as it did
    before #373 rather than trusting the proxy.
    """
    identity = SimpleNamespace(
        source_root_keys=tuple(source_root_keys),
        resets_at=None,
        quota_identity=None,
    )
    if cache_conn is None:
        return identity
    try:
        active_roots = tuple(sorted(
            str(row[0]) for row in cache_conn.execute(
                "SELECT source_root_key FROM codex_source_roots"
            )
        ))
        active_roots = codex_quota_roots(active_roots, root_scope)
        if not active_roots:
            return identity
        observations = _cached_codex_quota_observations(
            source_root_keys=active_roots,
            cache_conn=cache_conn,
            stats_conn=stats_conn,
            # Both bounds are derived from this request's own instant, so this
            # key can never match a retained entry. See `memoize` there.
            memoize=False,
            captured_at_or_after=(
                now_utc - dt.timedelta(days=DASHBOARD_QUOTA_RECENT_DAYS)
            ),
            active_at=now_utc,
            max_rows=DASHBOARD_QUOTA_OBSERVATION_LIMIT,
        )
        cycles = _resolve_codex_weekly_cycle(observations, now_utc)
    except (sqlite3.Error, CodexCycleUnavailable, ValueError):
        return identity
    if not cycles:
        return identity
    if account_key is None:
        boundary = cycles[0]
    else:
        boundary = next(
            (
                cyc for cyc in cycles
                if (
                    cyc.quota_identity.account_key
                    if cyc.quota_identity is not None
                    else _lib_accounts.UNATTRIBUTED
                ) == account_key
            ),
            None,
        )
        if boundary is None:
            return identity
    identity.resets_at = boundary.resets_at
    identity.quota_identity = boundary.quota_identity
    return identity


def _codex_next_decision_at(
    observations: Iterable[object],
    cycles: Iterable[CodexCycleBoundary],
    now_utc: dt.datetime,
    *,
    selection_deadline: dt.datetime | None = None,
) -> dt.datetime | None:
    """The earliest future instant at which weekly-cycle resolution can change.

    #350 spec §3.3. Cycle validity is time-dependent even on FROZEN evidence:
    ``_resolve_codex_weekly_cycle`` passes ``now_utc`` to both ``select_baseline``
    (a future-dated capture becomes baseline-eligible purely because time passed,
    which can switch the selected reset) and ``quota_freshness`` (fresh flips to
    stale as age crosses ``stale_after_seconds``). One fresh plus one stale
    boundary resolves FRESH today and ``conflicting`` an hour later on the very
    same rows. The idle clock cannot re-resolve that itself — the public
    histories it sees are capped at ``SOURCE_HISTORY_LIMIT`` and omit
    ``logical_limit_key`` (§2.3) — so build time instead records WHEN the clock
    must stop trusting its verdict, and the tick rebuilds authoritatively at the
    crossing. That is one rebuild per deadline (a handful per weekly cycle), not
    one per tick.

    The deadline is the ``min`` of every candidate below, dropping any
    candidate at or before ``now_utc``. #857 made the set COMPLETE, because a
    settled cycle-unavailable generation now idles until this instant: a
    transition with no candidate is never picked up at all, and one whose
    candidate fires early is lost too — the rebuild at the early instant drops
    the candidate (it is no longer after ``now``) while the transition it stood
    for is still ahead. Each candidate is therefore the FIRST instant its
    transition is observable, under the resolver's own comparison:

    1. every weekly baseline's ``canonical_resets_at`` — selected or not, since
       an UNSELECTED boundary expiring is what resolves a ``conflicting``
       account (the resolver drops ``resets_at <= now``, so the reset instant
       itself is the first expired one). Every selected cycle's ``resets_at`` is
       one of these; they stay listed explicitly for the #341 multi-account case
       where account A expires while B stays live;
    2. every weekly baseline's nominal start plus one microsecond: the resolver
       rejects ``start >= now`` (#599), so a window captured ahead of its start
       becomes eligible strictly after it, on frozen evidence;
    3. for every weekly history with a baseline that has not reset: the
       fresh -> stale flip of its latest physical capture, which
       ``quota_freshness`` takes when the whole-second age EXCEEDS
       ``stale_after_seconds`` — ``capture + stale_after + 1s``, not
       ``capture + stale_after`` — and the future -> fresh flip, when the
       truncated age stops being below ``-FUTURE_CLOCK_SKEW_SECONDS`` —
       strictly after ``capture - (skew + 1)s``. This is a deliberate SUPERSET
       of the §3.2 ranking participants, because an extra candidate can only
       pull the deadline EARLIER and costs one rebuild at an instant where the
       verdict could have changed;
    4. the ``captured_at`` of any future-dated weekly observation (baseline
       eligibility, ``captured_at <= now``). Recorded BEFORE the model-scoped
       skip: the pool label is read from the baseline and ``limit_name`` is not
       part of history identity, so a future capture can move a history out of
       a model-scoped pool;
    5. ``selection_deadline`` (#888 S2 item 3, spec §5.4): the first instant
       at which the capped recent read that produced ``observations`` would
       select a different population on the same evidence
       (``QuotaSelectionDeadline``). The candidates above see only the rows
       the cap kept, so a row crowded out of it, or one about to leave it,
       moves the verdict with no candidate of its own;
    6. for every five-hour history (#1222), its baseline's
       ``canonical_resets_at``, beside its future captures under 4: the
       account card shows that live percent, and nothing else dates it.

    Returns ``None`` when nothing can flip. Server-only: it rides ``clock_data``
    and never reaches the public source envelope.
    """
    one_microsecond = dt.timedelta(microseconds=1)
    candidates: list[dt.datetime] = []
    for cycle in cycles:
        candidates.append(cycle.resets_at.astimezone(UTC))
    for history in build_history(tuple(observations)):
        if history.identity.window_minutes not in (300, 10_080):
            continue
        # 4. A capture ahead of ``now`` is not baseline-eligible yet, so this
        # runs even for a history with no live baseline at all.
        for observation in (
            *history.observations, *history.physical_observations,
        ):
            captured_at = observation.captured_at.astimezone(UTC)
            if captured_at > now_utc:
                candidates.append(captured_at)
            elif observation.canonical_resets_at > now_utc:
                start = observation.canonical_resets_at - dt.timedelta(
                    minutes=history.identity.window_minutes)
                if start > now_utc and len(history.observations) > 1:
                    candidates.append(start)
        baseline = select_baseline(history.observations, now_utc)
        if history.identity.window_minutes == 300:                  # 6.
            if baseline is not None:
                candidates.append(baseline.canonical_resets_at.astimezone(UTC))
            continue
        if codex_history_is_model_scoped(history, baseline=baseline):
            continue
        if baseline is None:
            continue
        # #428: the anchor, so the decision deadline describes the same window
        # the hero publishes rather than a jitter sibling up to 600s away.
        resets_at = baseline.canonical_resets_at.astimezone(UTC)
        window = dt.timedelta(minutes=history.identity.window_minutes)
        candidates.append(resets_at)                                # 1.
        candidates.append(resets_at - window + one_microsecond)     # 2.
        if resets_at > now_utc:                                     # 3.
            captured = quota_freshness(history.physical_observations, now_utc).captured_at
            if captured is not None:
                latest_at = captured.astimezone(UTC)
                candidates.append(latest_at + dt.timedelta(
                    seconds=stale_after_seconds(
                        history.identity.window_minutes) + 1,
                ))
                candidates.append(
                    latest_at
                    - dt.timedelta(seconds=FUTURE_CLOCK_SKEW_SECONDS + 1)
                    + one_microsecond
                )
    if selection_deadline is not None:                              # 5.
        candidates.append(selection_deadline.astimezone(UTC))
    live = [candidate for candidate in candidates if candidate > now_utc]
    return min(live) if live else None


def codex_decision_deadline_passed(
    state: object,
    now_utc: dt.datetime,
) -> bool:
    """Whether a published Codex state's cycle decision deadline has elapsed.

    #350 spec §3.3. When this holds the tick MUST rebuild Codex authoritatively
    via ``build_codex_source_state`` — bypassing both the idle clock and
    ``reuse_coherent_source_state`` — because the frozen evidence would now
    resolve to a different cycle (or to none). A state with no recorded deadline
    (``None``, or an older generation that predates the field) never forces a
    rebuild; the clock's expiry guard remains its safety net.
    """
    clock_data = getattr(state, "clock_data", None)
    if not isinstance(clock_data, Mapping):
        return False
    deadline = clock_data.get("codex_next_decision_at")
    if not isinstance(deadline, dt.datetime):
        return False
    if deadline.tzinfo is None or deadline.utcoffset() is None:
        return False
    return now_utc.astimezone(UTC) >= deadline.astimezone(UTC)


#: #1179 spec §5.4: the caught read failures of the Codex build running in
#: this context, ``{account key or None: panel read IDs}``. A context value
#: rather than an argument, because the readers below also serve callers that
#: publish no source state (the cycle-detail route); None there records
#: nothing.
_CODEX_READ_FAILURES: "contextvars.ContextVar[dict | None]" = (
    contextvars.ContextVar("codex_read_failures", default=None))


@contextlib.contextmanager
def _noting_codex_read_failures(failures: "dict[str | None, set[str]]"):
    """Collect every caught read failure of the block into ``failures``."""
    token = _CODEX_READ_FAILURES.set(failures)
    try:
        yield failures
    finally:
        _CODEX_READ_FAILURES.reset(token)


def _note_codex_read_failure(
    read: str, account_key: str | None = None,
) -> None:
    """The panel read ``read`` failed and its rows are published without it.
    ``account_key`` names the account child it was made for; None is a read
    of the provider's own."""
    failures = _CODEX_READ_FAILURES.get()
    if failures is not None:
        failures.setdefault(account_key, set()).add(read)


def _codex_weekly_periods(
    stats_conn: sqlite3.Connection,
    *,
    source_root_keys: Iterable[str],
    active_cycle: CodexCycleBoundary | None,
    account_key: str | None = None,
) -> tuple[CodexWeeklyPeriod, ...]:
    """Read durable 10,080-minute boundaries and clip early re-anchors.

    A provider-granted reset changes the native window's nominal start before
    the prior seven-day deadline.  Sorting those nominal starts and ending the
    prior segment at the next start preserves the actual quota-cycle boundary
    without double-counting the overlapping nominal windows.

    ``account_key`` (#416 Slice 3A review B1) scopes the read to ONE account.
    ``quota_window_blocks`` is ``UNIQUE(source, source_root_key, account_key,
    logical_limit_key, observed_slot, window_minutes, resets_at_utc)``, so two
    accounts on one root genuinely produce two weekly rows; without the
    predicate the jitter merge below pools their ``current_percent`` values and
    ``max(...)`` hands the focused account the OTHER account's percentage —
    the never-combine violation D6 forbids — while ``end_at = min(resets_at,
    next_start)`` clips one account's week at the other's start. ``None`` keeps
    the merged "All accounts" read used by the parent. Every merged boundary
    retains the account-key set that contributed its percentage; the parent
    publishes that set only under the existing multi-account decoration gate.

    The predicate is strict equality, deliberately NOT the one-directional
    ``(account, unattributed)`` widening ``_codex_five_hour_rows`` uses: that
    widening produces a LISTING whose members each keep their own percentage,
    whereas the merge here ADOPTS a pooled percentage onto one account's row.
    Unattributed weekly boundaries are already rendered by the ``unattributed``
    child, which is a first-class scope after D1.
    """
    roots = tuple(sorted({
        root for root in source_root_keys if isinstance(root, str) and root
    }))
    if not roots:
        return ()
    placeholders = ",".join("?" for _ in roots)
    # `quota_window_blocks.account_key` is `NOT NULL DEFAULT 'unattributed'`,
    # so the sentinel needs no NULL branch here (unlike the cache tables).
    account_predicate = "" if account_key is None else "AND account_key = ? "
    account_params: tuple = () if account_key is None else (account_key,)
    # BEFORE the `try`, per #496 S5b section 4.7: beneath that handler a denial
    # would be rendered as empty data rather than as an error.
    with _read_group(stats_conn):
        assert_projection_readable(stats_conn)
        try:
            rows = stats_conn.execute(
                "SELECT source_root_key, account_key, logical_limit_key, limit_name, "
                "resets_at_utc, nominal_start_at_utc, current_percent "
                "FROM quota_window_blocks "
                "WHERE source='codex' AND window_minutes=10080 "
                f"AND source_root_key IN ({placeholders}) AND orphaned_at IS NULL "
                f"{account_predicate}"
                "ORDER BY nominal_start_at_utc DESC, resets_at_utc DESC, source_root_key "
                "LIMIT ?",
                (*roots, *account_params, SOURCE_HISTORY_LIMIT),
            ).fetchall()
        except sqlite3.Error:
            _note_codex_read_failure("weekly", account_key)
            rows = ()

    # #373 §7.4: the fifth element marks the LIVE boundary, which is never
    # clipped by a successor. Durable rows are never live on their own — only
    # the caller's `active_cycle` is — but the jitter-merge below folds the
    # live boundary together with its own durable row, so the flag is OR-ed on
    # merge rather than taken from either side.
    raw_boundaries: list[
        tuple[dt.datetime, dt.datetime, set[str], list[float], set[str], bool]
    ] = []

    for (root_key, row_account_key, logical_limit_key, limit_name, resets_at_raw,
         start_at_raw, current_percent) in rows:
        if is_model_scoped_codex_quota(logical_limit_key, limit_name):
            continue
        try:
            start_at = dt.datetime.fromisoformat(str(start_at_raw).replace("Z", "+00:00"))
            resets_at = dt.datetime.fromisoformat(str(resets_at_raw).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if start_at.tzinfo is None or resets_at.tzinfo is None:
            continue
        start_at = start_at.astimezone(UTC)
        resets_at = resets_at.astimezone(UTC)
        if resets_at <= start_at:
            continue
        used_values = []
        if isinstance(current_percent, (int, float)) and not isinstance(current_percent, bool):
            used_values.append(float(current_percent))
        raw_boundaries.append((
            start_at,
            resets_at,
            {str(root_key)},
            used_values,
            {str(row_account_key or _lib_accounts.UNATTRIBUTED)},
            False,
        ))

    # `active_cycle is None` is the case §7.4 calls out explicitly: no boundary
    # is live, so nothing is exempt and every period clips exactly as before.
    if active_cycle is not None:
        raw_boundaries.append((
            active_cycle.start_at.astimezone(UTC),
            active_cycle.resets_at.astimezone(UTC),
            set(active_cycle.source_root_keys),
            [active_cycle.used_percent] if active_cycle.used_percent is not None else [],
            {
                active_cycle.quota_identity.account_key
                if active_cycle.quota_identity is not None
                else _lib_accounts.UNATTRIBUTED
            },
            True,
        ))

    ordered: list[
        tuple[dt.datetime, dt.datetime, set[str], list[float], set[str], bool]
    ] = []
    for start_at, resets_at, period_roots, used_values, period_accounts, is_live in sorted(
        raw_boundaries, key=lambda item: (item[0], item[1]),
    ):
        if (
            ordered
            and (start_at - ordered[-1][0]).total_seconds()
            < _FIVE_HOUR_JITTER_FLOOR_SECONDS
        ):
            (
                first_start, latest_reset, existing_roots, existing_used,
                existing_accounts, existing_live,
            ) = ordered[-1]
            existing_roots.update(period_roots)
            existing_used.extend(used_values)
            existing_accounts.update(period_accounts)
            ordered[-1] = (
                first_start, max(latest_reset, resets_at), existing_roots, existing_used,
                existing_accounts, existing_live or is_live,
            )
        else:
            ordered.append((
                start_at, resets_at, set(period_roots), list(used_values),
                set(period_accounts), is_live,
            ))
    periods: list[CodexWeeklyPeriod] = []
    for index, (
        start_at, resets_at, period_roots, used_values, period_accounts, is_live,
    ) in enumerate(ordered):
        next_start = ordered[index + 1][0] if index + 1 < len(ordered) else None
        # The live cycle always ends at its own reset (#373 §7.4).
        if is_live:
            next_start = None
        end_at = min(resets_at, next_start) if next_start is not None else resets_at
        if end_at <= start_at:
            continue
        periods.append(CodexWeeklyPeriod(
            start_at=start_at,
            end_at=end_at,
            source_root_keys=tuple(sorted(period_roots)),
            used_percent=max(used_values) if used_values else None,
            account_keys=tuple(sorted(period_accounts)),
        ))
    return tuple(periods)


def _native_limit_label(limit_name: object, window_minutes: object) -> str:
    """Prefer provider label text, deriving duration copy only when absent."""
    if isinstance(limit_name, str) and limit_name.strip():
        return limit_name.strip()
    if window_minutes == 300:
        return "5-hour limit"
    if window_minutes == 10_080:
        return "7-day limit"
    if not isinstance(window_minutes, int) or isinstance(window_minutes, bool) or window_minutes <= 0:
        return "Codex quota"
    if window_minutes % 1_440 == 0:
        return f"{window_minutes // 1_440}-day limit"
    if window_minutes % 60 == 0:
        return f"{window_minutes // 60}-hour limit"
    return f"{window_minutes}-minute limit"


@dataclass(frozen=True)
class DashboardSourceSemantics:
    """One canonical CLI configuration resolution for a dashboard read.

    The source bundle must use the same effective Codex tier and calendar-week
    anchor as the CLI.  Keeping that resolution in one small immutable object
    also makes every render-affecting configuration input explicit in the
    provider identity rather than accidentally treating it as an idle tick.
    """

    display_tz_name: str | None
    week_start_name: str
    week_start_idx: int
    speed: str
    codex_budget: Mapping[str, object] | None
    codex_quota_actual_thresholds: tuple[int, ...]
    codex_quota_projected_thresholds: tuple[int, ...]
    cache_report_anomaly_threshold_pp: int
    claude_identity: str
    codex_identity: str
    # #556 S5 §3.4 — the Claude half of the same budget block, resolved through
    # the same `_get_budget_config` call so the validator's warn-and-ignore
    # stderr line is emitted ONCE per tick rather than once per consumer.
    # Always a mapping (the validator fills defaults); `weekly_usd` is `None`
    # when nothing is configured.
    claude_budget: Mapping[str, object] | None = None


def resolve_dashboard_source_semantics(
    config: Mapping[str, object] | None,
    *,
    display_tz_name: str | None,
    speed: str | None = None,
) -> DashboardSourceSemantics:
    """Resolve dashboard semantics through the shipped CLI kernels.

    Automatic pricing follows the retained tier of each request. The
    weekly index comes from the same ``get_week_start_name``/``WEEKDAY_MAP``
    pair used by the report and budget command surfaces.

    ``speed`` (#1050 spec 4.7) is the selector already captured this
    tick — the dashboard captures it beside its dispatch read and keys the idle
    gate on it — so the build uses that one value; ``None`` resolves here.
    """
    c = sys.modules["cctally"]
    raw_config = dict(config or {})
    week_start_name = get_week_start_name(raw_config)
    week_start_idx = c.WEEKDAY_MAP[week_start_name]
    if speed is None:
        speed = c._resolve_codex_speed("auto")
    budget_config = c._get_budget_config(raw_config)
    quota_alerts = c._get_quota_alerts_config(raw_config)
    raw_cache_report = raw_config.get("cache_report")
    raw_cache_threshold = (
        raw_cache_report.get("anomaly_threshold_pp")
        if isinstance(raw_cache_report, Mapping) else None
    )
    # #443 S3 F17: one definition of what the setting means, shared with
    # the Claude read path and the persistence gate. An absent key
    # reaches the resolver as None and defaults there, not here.
    cache_threshold = c._load_sibling(
        "_lib_cache_report"
    ).resolve_cache_report_threshold(raw_cache_threshold)
    raw_codex_budget = budget_config.get("codex")
    codex_budget = (
        MappingProxyType(dict(raw_codex_budget))
        if isinstance(raw_codex_budget, Mapping) else None
    )
    # The legacy Claude projection owns the non-Codex config surface.  Codex
    # budget semantics are explicitly excluded so changing them cannot evict a
    # byte-identical Claude source object.
    claude_config = dict(raw_config)
    raw_budget = claude_config.get("budget")
    if isinstance(raw_budget, Mapping):
        claude_budget = dict(raw_budget)
        claude_budget.pop("codex", None)
        if claude_budget:
            claude_config["budget"] = claude_budget
        else:
            claude_config.pop("budget", None)
    claude_identity_payload = {
        "display_tz_name": display_tz_name,
        "render_config": claude_config,
    }
    codex_identity_payload = {
        "codex_budget": dict(codex_budget) if codex_budget is not None else None,
        "codex_quota_alerts": quota_alerts,
        "cache_report_anomaly_threshold_pp": cache_threshold,
        "display_tz_name": display_tz_name,
        "speed": speed,
        "week_start_name": week_start_name,
    }
    claude_identity = hashlib.sha256(json.dumps(
        claude_identity_payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()[:24]
    codex_identity = hashlib.sha256(json.dumps(
        codex_identity_payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()[:24]
    return DashboardSourceSemantics(
        display_tz_name=display_tz_name,
        week_start_name=week_start_name,
        week_start_idx=week_start_idx,
        speed=speed,
        codex_budget=codex_budget,
        codex_quota_actual_thresholds=tuple(quota_alerts["actual_thresholds"]),
        codex_quota_projected_thresholds=tuple(quota_alerts["projected_thresholds"]),
        cache_report_anomaly_threshold_pp=cache_threshold,
        claude_identity=claude_identity,
        codex_identity=codex_identity,
        claude_budget=MappingProxyType({
            name: value for name, value in budget_config.items()
            if name != "codex"
        }),
    )


@dataclass(frozen=True)
class DashboardReadContext:
    """Already-open, coordinated-ingest database inputs for one provider read."""

    cache_conn: sqlite3.Connection
    stats_conn: sqlite3.Connection
    range_start: dt.datetime
    now_utc: dt.datetime
    display_tz_name: str | None
    week_start_idx: int = 0
    week_start_name: str = "monday"
    speed: str = "auto"
    codex_budget: Mapping[str, object] | None = None
    codex_quota_actual_thresholds: tuple[int, ...] = ()
    codex_quota_projected_thresholds: tuple[int, ...] = ()
    cache_report_anomaly_threshold_pp: int = 15
    #: ``(codex_stats_digest, accounts_identity_digest, claude_stats_digest)``
    #: when the caller already computed them for its own composite signature,
    #: so the quota memo's reuse identity does not derive a second copy once
    #: per call (#583 S5 spec §2.1 item 1, Preserve 2). ``None`` means the
    #: identity derives them itself under the projection gate; that is the
    #: share path and the per-request cycle-detail route, neither of which
    #: computes a build signature.
    stats_identity: tuple[str, str, str] | None = None
    #: #1108 spec §3.2: the owner tick's resolved current-root read scope
    #: (a ``_CodexPruneScope``), or ``None`` for no withholding. Request paths
    #: pass the published snapshot's scope and never discover.
    codex_root_scope: object | None = None

    def __post_init__(self) -> None:
        for name in ("range_start", "now_utc"):
            value = getattr(self, name)
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{name} must be timezone-aware")
            object.__setattr__(self, name, value.astimezone(UTC))
        if self.now_utc < self.range_start:
            raise ValueError("now_utc must not precede range_start")
        if not isinstance(self.week_start_name, str) or not self.week_start_name:
            raise ValueError("week_start_name must be a non-empty string")
        if self.codex_budget is not None and not isinstance(self.codex_budget, Mapping):
            raise ValueError("codex_budget must be a mapping or None")


#: #769 S6 / #809. Handle-lifetime tokens for connections with no file
#: identity. ``id()`` is an ADDRESS, not an identity: CPython hands a released
#: connection's address straight to the next allocation of the same size —
#: measured, nineteen of twenty sequential create/close/drop cycles share one
#: ``id()`` — so an in-memory corpus opened after the previous handle was
#: released matched the stale process memo. That is exactly the collision #809
#: exists to close, moved from file-backed stores to in-memory ones.
#:
#: The registry holds a STRONG reference to each connection it has issued a
#: token for, which is what makes the token an identity: while the entry lives
#: the object cannot be freed, so its address cannot be handed to anything
#: else. ``sqlite3.Connection`` supports neither weak references nor attribute
#: assignment, so there is no lighter binding available.
#:
#: Pruning of entries whose connection has been CLOSED runs on the MISS path
#: only, immediately before a new token is issued. A hit returns at
#: ``move_to_end`` without pruning, so a closed connection's entry — and the
#: strong reference it holds — stays resident until the next miss prunes it or
#: the capacity below evicts it. That is a bounded retention rather than a
#: prompt release, and it is deliberate: pruning is O(registry) and a hit is
#: the common call. Tokens are drawn from a monotonic counter and never
#: reused, so a pruned or evicted connection that is used again simply
#: receives a NEW token and misses the memo — fail-closed in both directions.
_CONNECTION_IDENTITY_TOKENS: "OrderedDict[int, tuple[sqlite3.Connection, str]]" = (
    OrderedDict()
)
_CONNECTION_IDENTITY_LOCK = threading.Lock()
_CONNECTION_IDENTITY_SEQUENCE = itertools.count(1)
#: Bounds what the registry retains. Only in-memory and unreadable-path stores
#: reach it, so this is generous; eviction is safe because it can only cause a
#: miss, never a false hit.
_CONNECTION_IDENTITY_CAPACITY = 64


def _connection_is_closed(conn: sqlite3.Connection) -> bool:
    """True when the handle has been closed. Never raises."""
    try:
        conn.total_changes
    except sqlite3.ProgrammingError:
        return True
    except Exception:                                       # noqa: BLE001
        return False
    return False


def _connection_identity_token(conn: sqlite3.Connection) -> str:
    """A token bound to this handle's lifetime, never to its address."""
    key = id(conn)
    with _CONNECTION_IDENTITY_LOCK:
        entry = _CONNECTION_IDENTITY_TOKENS.get(key)
        if entry is not None and entry[0] is conn:
            _CONNECTION_IDENTITY_TOKENS.move_to_end(key)
            return entry[1]
        for stale in [
            stale_key
            for stale_key, (held, _token) in _CONNECTION_IDENTITY_TOKENS.items()
            if _connection_is_closed(held)
        ]:
            _CONNECTION_IDENTITY_TOKENS.pop(stale, None)
        while len(_CONNECTION_IDENTITY_TOKENS) >= _CONNECTION_IDENTITY_CAPACITY:
            _CONNECTION_IDENTITY_TOKENS.popitem(last=False)
        token = f"handle-{next(_CONNECTION_IDENTITY_SEQUENCE)}"
        _CONNECTION_IDENTITY_TOKENS[key] = (conn, token)
        return token


def _read_group(conn):
    """`_cctally_store_access.read_group` (#1218), resolved at call time."""
    import _cctally_store_access
    return _cctally_store_access.read_group(conn)


def _cache_database_identity(conn: sqlite3.Connection) -> tuple[object, ...]:
    """Identity of the cache.db file currently backing ``conn``.

    A pathname is not an identity: rebuild publishes a replacement at the same
    pathname.  The device/inode pair makes every process memo fail closed on
    that replacement.  In-memory and unreadable paths use a handle-lifetime
    token, which intentionally prevents reuse across a newly-opened handle —
    see ``_connection_identity_token`` for why the connection's address is not
    usable for this.
    """
    try:
        db_path = next(
            str(row[2]) for row in conn.execute("PRAGMA database_list")
            if str(row[1]) == "main"
        )
    except (sqlite3.Error, StopIteration):
        return ("connection", _connection_identity_token(conn))
    if not db_path:
        return ("connection", _connection_identity_token(conn))
    try:
        stat = os.stat(db_path)
    except OSError:
        return ("path-unreadable", db_path, _connection_identity_token(conn))
    return ("file", db_path, int(stat.st_dev), int(stat.st_ino))


#: #769 S6 / #753. The named per-account hero operands, and nothing else. The
#: cohort copies exactly these keys out of an account card; a card also carries
#: a label, a plan, a percentage, a reset and freshness disclosure, none of
#: which is a hero operand and all of which belong to the current generation.
_HERO_CARD_OPERANDS = (
    "spendUsd", "inputTokens", "cachedInputTokens", "outputTokens",
    "reasoningOutputTokens", "totalTokens",
)

#: The provider hero's own accounting operands.
_HERO_PROVIDER_OPERANDS = (
    "cost_usd", "input_tokens", "cached_input_tokens", "output_tokens",
    "reasoning_output_tokens", "total_tokens",
)


def _codex_cycle_vector(cycles: "Iterable[CodexCycleBoundary]") -> tuple:
    """The per-account cycle boundary vector, as the cohort's validity input.

    Boundaries only. The spend a cycle bounds is the thing being retained, so
    folding it in here would invalidate the cohort on exactly the ticks the
    retention exists to survive. The winning root, limit and slot are part of
    the boundary (#1222): the spend is that root's, and another root can hold
    the same account's window with the same bounds.
    """
    return tuple(sorted(
        (
            str(
                cycle.quota_identity.account_key
                if cycle.quota_identity is not None
                else _lib_accounts.UNATTRIBUTED
            ),
            int(cycle.window_minutes),
            cycle.start_at.astimezone(UTC).isoformat(),
            cycle.resets_at.astimezone(UTC).isoformat(),
            *(
                (
                    str(cycle.quota_identity.source_root_key),
                    str(cycle.quota_identity.logical_limit_key),
                    str(cycle.quota_identity.observed_slot),
                )
                if cycle.quota_identity is not None
                else (",".join(cycle.source_root_keys), "", "")
            ),
        )
        for cycle in cycles
    ))


def _codex_hero_cohort_validity(
    context: DashboardReadContext,
    *,
    cycle_vector: tuple,
    cache_identity: "tuple[object, ...] | None" = None,
) -> "dict[str, object] | None":
    """The retained hero cohort's validity key, or None when unresolvable.

    R8 decoration turns on at more than one REAL account, so a count or a
    decoration boolean cannot distinguish the account set A and B from A and C,
    nor a label change, nor a change of active account — and a cohort retained
    across any of those would show an account or a decoration the current
    generation should not. The key is therefore the existing
    ``accounts_identity_digest``, which already covers account keys, provider,
    labels and active identities, together with the full per-account cycle
    vector and BOTH store identities.

    ``None`` means the key could not be resolved, and the caller drops the
    cohort and renders Pending. The retention fails closed.

    ``cache_identity`` (#1218) is the cache store identity this build already
    read for its accounting keys; ``None`` reads it here.
    """
    try:
        # `accounts_identity_digest` swallows a read failure and returns "",
        # which is also exactly what a no-account install returns. Probing the
        # registry here is what separates the two, so an unreadable registry
        # fails closed rather than matching every other unreadable one.
        with _read_group(context.stats_conn):
            context.stats_conn.execute(
                "SELECT COUNT(*) FROM accounts").fetchone()
            registry = (
                _accounts_registry_parts(context.stats_conn)
                if context.stats_identity is None else None)
            # The same helper as the cache's, on the other store. It reads
            # `PRAGMA database_list` off whatever connection it is given, so
            # it is generic over SQLite handles despite its name naming the
            # store it was written for.
            stats_identity = _cache_database_identity(context.stats_conn)
        accounts_digest = (
            _accounts_digest_of(registry) if context.stats_identity is None
            else str(context.stats_identity[1]))
        return {
            "accounts_digest": accounts_digest,
            "cycle_vector": cycle_vector,
            "cache_identity": (
                cache_identity if cache_identity is not None
                else _cache_database_identity(context.cache_conn)),
            "stats_identity": stats_identity,
        }
    except Exception:                                       # noqa: BLE001
        return None


def _retained_hero_cohort(
    prior_hero_cohort: "Mapping[str, object] | None",
    validity: "Mapping[str, object] | None",
) -> "Mapping[str, object] | None":
    """The prior cohort, but only when this generation still certifies it."""
    if not isinstance(prior_hero_cohort, Mapping) or validity is None:
        return None
    prior_validity = prior_hero_cohort.get("validity")
    if not isinstance(prior_validity, Mapping):
        return None
    if _cohort_validity_key(prior_validity) != _cohort_validity_key(validity):
        return None
    return prior_hero_cohort


def _cohort_validity_key(validity: "Mapping[str, object]") -> str:
    """One canonical spelling of a validity key.

    The prior cohort was frozen when its state was constructed, so its tuples
    arrive as read-only mappings and sequences while the freshly-derived key
    holds plain dicts and tuples. Rendering both through the same serializer is
    what makes the comparison an equality of VALUES rather than of containers.
    """
    def normalize(value: object) -> object:
        # `_freeze` turns the retained key's dicts into read-only mappings and
        # `json.dumps` refuses those, so a plain dump would fall through to
        # `default=str` on one side and produce a repr that no freshly-derived
        # key can ever equal. Sequences are levelled to lists for the same
        # reason: a tuple and a list of the same values must compare equal.
        if isinstance(value, Mapping):
            return {str(key): normalize(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [normalize(item) for item in value]
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        return str(value)

    return json.dumps(
        normalize(validity), sort_keys=True, allow_nan=False,
        separators=(",", ":"),
    )


def _codex_accounting_period_signature(
    cache_conn: sqlite3.Connection,
    range_start: dt.datetime,
    metadata_incomplete: bool,
    *,
    cache_identity: "tuple[object, ...] | None" = None,
) -> tuple[object, ...]:
    """The accounting memo's semantic signature — the ONE construction site.

    #769 S6 / #809. This signature has SEVEN direct consumers — the daily,
    monthly, weekly, session and project views, the cache-report wire and the
    account scope, which passes it on to the account-scoped session memo — and
    until this change it carried no store identity. Two stores built in one
    process that agreed on ``range_start`` and ``metadata_incomplete`` shared
    one memo entry, and because the incremental path evicts a cached row only
    when it ages past the cutoff or appears in ``changed_old`` / ``changed_new``,
    a row simply ABSENT from the second corpus survived into that corpus's
    published rows.

    Its sibling ``("codex-visible-population-v1", _cache_database_identity(…),
    …)`` already folds store identity in, as does the accounting loader's
    ``extra_signature``. This signature was the outlier in its own family, and
    the element is inserted in the same position the sibling puts it.

    The identity never reaches the wire, so #782's single-store behaviour and
    published bytes are unchanged: on a single store the added element is
    constant. ``cache_identity`` (#1218) is the one the build already read;
    ``None`` reads it here.
    """
    return (
        "codex-accounting-v1",
        (cache_identity if cache_identity is not None
         else _cache_database_identity(cache_conn)),
        range_start,
        metadata_incomplete,
    )


_RESOURCE_ROWS = {
    "session": ("sessions", "rows"),
    "project": ("projects", "rows"),
    "block": ("quota", "blocks"),
}

# #556 S2: additional collections a resource may ALSO be routed through.
#
# The primary above stays the capability gate — its absence is still
# `SourceCapabilityUnavailable`. These are searched only after the primary
# misses, and their own absence is an ordinary not-found rather than a
# capability failure, because a provider legitimately need not publish them (a
# Codex source has no aggregate sibling, and a Claude source whose bounded fold
# failed publishes none either).
#
# Projects needs one because `projects.rows` is the current SUBSCRIPTION WEEK
# while `projects.aggregate.rows` is folded over the thirty-day shared range.
# Without this the aggregate ranking would publish rows the drill-down route
# answers 404 for — in the committed `all-combined` fixture, four of six.
_RESOURCE_EXTRA_ROWS: Mapping[str, tuple[tuple[str, ...], ...]] = MappingProxyType({
    "project": (("projects", "aggregate", "rows"),),
})


def _rows_at(data: Mapping, path: "tuple[str, ...]") -> "list | tuple":
    """Read one optional nested rows collection, or an empty tuple."""
    node: object = data
    for step in path:
        if not isinstance(node, Mapping):
            return ()
        node = node.get(step)
    return node if isinstance(node, (list, tuple)) else ()


def _public_copy(value: object) -> object:
    """Detach a bounded source row from its immutable published state."""
    if isinstance(value, Mapping):
        return {str(key): _public_copy(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_public_copy(item) for item in value]
    return value


def source_detail_lookup(
    bundle: object, source: str, resource: str, key: str,
    account: "str | None" = None,
) -> dict[str, object]:
    """Find one provider-owned opaque row without I/O, ingest, or fallback.

    The handler has already parsed the fixed route grammar.  This adapter only
    reads the frozen bundle published by the dashboard owner thread, so a
    request cannot accidentally trigger cache sync, rollout parsing, or a
    Claude fallback for a Codex key.

    Server-side account row-ownership (#341 Task 4, spec §4 finding 10).
    ``account`` is the qualifier the modal captured with ``(source, account)`` at
    open. When it is provided AND any row matching ``key`` carries an
    ``account_key`` (the decorated wire shape — two accounts can share one opaque
    resource key), the server VERIFIES ownership: it returns the row owned by
    ``account`` and NEVER a different account's row — a key resolving only to
    another account raises ``SourceResourceNotFound`` rather than leaking it.
    Account-agnostic rows (no ``account_key``: sessions/projects per Decision R4,
    or any undecorated source) ignore the qualifier and match by key alone, so
    the undecorated path stays byte-identical.
    """
    if source not in ("claude", "codex") or resource not in _RESOURCE_ROWS:
        raise SourceCapabilityUnavailable()
    try:
        state = bundle.sources[source]
        data = state.data
    except (AttributeError, KeyError, TypeError) as exc:
        raise SourceCapabilityUnavailable() from exc
    if state.availability == "unavailable" or not isinstance(data, Mapping):
        raise SourceCapabilityUnavailable()
    domain, rows_key = _RESOURCE_ROWS[resource]
    try:
        rows = data[domain][rows_key]
    except (KeyError, TypeError) as exc:
        raise SourceCapabilityUnavailable() from exc
    key_matches = [
        row for row in rows
        if isinstance(row, Mapping) and row.get("key") == key
    ]
    if not key_matches:
        # Only after the primary collection misses, so every key that resolves
        # today keeps resolving to the same row. The account-ownership branch
        # below does NOT see an unchanged candidate set — a key that resolves
        # only here reaches it as a row the primary collection never carried.
        # That leaks nothing, because an aggregate row carries no
        # `account_key` and the ownership check refuses a row it cannot
        # attribute, but the set is genuinely wider than it was.
        for path in _RESOURCE_EXTRA_ROWS.get(resource, ()):
            key_matches = [
                row for row in _rows_at(data, path)
                if isinstance(row, Mapping) and row.get("key") == key
            ]
            if key_matches:
                break
    if not key_matches:
        raise SourceResourceNotFound()
    if account is not None:
        # Any key-match that carries an account_key is account-scoped: enforce
        # ownership so a fetch qualified to account X can never fall through to
        # account Y's row sharing the same opaque key.
        scoped = [row for row in key_matches if "account_key" in row]
        if scoped:
            owned = [row for row in scoped if row.get("account_key") == account]
            if not owned:
                raise SourceResourceNotFound()
            return _public_copy(owned[0])  # type: ignore[return-value]
    return _public_copy(key_matches[0])  # type: ignore[return-value]


def source_rows_for_key(
    bundle: object, source: str, resource: str, key: str,
) -> "tuple[Mapping[str, object], ...]":
    """Every published row of ``source``'s primary ``resource`` collection
    that carries ``key``: none when the bundle or the collection is missing,
    and more than one when rows share a key."""
    try:
        data = bundle.sources[source].data
    except (AttributeError, KeyError, TypeError):
        return ()
    return tuple(
        row for row in _rows_at(data, _RESOURCE_ROWS[resource])
        if isinstance(row, Mapping) and row.get("key") == key)


def codex_projection_coherence(
    context: DashboardReadContext,
) -> ProjectionCoherence:
    """Check every active root against the post-reconciliation certificate.

    The source adapter is intentionally a reader: it never reconciles or
    mutates either database.  The certificate is stamped from S2's exact full
    physical signature only after its stats transaction commits, and its cache
    sequence must still match before presentation can use it.
    """
    # BEFORE the `try`, per #496 S5b section 4.7, and for the same reason every
    # other gated site places it there: the handler below catches
    # `ValueError`/`TypeError` as well as `sqlite3.Error`, so a refusal raised
    # inside it would be rendered as `ProjectionCoherence(False,
    # "projection_read_failed")` — a degraded-data verdict instead of a denial.
    assert_projection_readable(context.stats_conn)
    try:
        active_roots = tuple(sorted(
            str(row[0]) for row in context.cache_conn.execute(
                "SELECT source_root_key FROM codex_source_roots"
            )
        ))
        if not active_roots:
            return ProjectionCoherence(True)
        certificate = load_codex_quota_projection_certificate(context.cache_conn)
        if certificate is None or certificate[0] != codex_physical_mutation_seq(context.cache_conn):
            return ProjectionCoherence(False, "projection_certificate_stale")
        resolved_physical_signatures = dict(certificate[1])
        projection_signatures = {
            str(root_key): str(signature)
            for root_key, signature in context.stats_conn.execute(
                "SELECT source_root_key, physical_signature "
                "FROM quota_projection_state"
            )
        }
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return ProjectionCoherence(False, "projection_read_failed")
    return assess_codex_projection_coherence(
        active_root_keys=active_roots,
        physical_signatures=resolved_physical_signatures,
        projection_signatures=projection_signatures,
    )


# #556 S5 Unit 2 review F13 — one-shot per process, following the repo's
# established warn-once pattern (`_CONFIG_CORRUPT_WARNED` in
# `bin/_cctally_config.py`, `_DISPLAY_TZ_BAD_CONFIG_WARNED` in
# `bin/_lib_display_tz.py`). Both call sites below run on EVERY dashboard
# rebuild tick, so an unresolvable window — a bad `display.tz` or `period` is
# not transient — wrote a full traceback per tick indefinitely. The condition
# is already visible to the user: the same failure nulls the budget status and
# publishes `budget_compute_failed`.
_CODEX_BUDGET_WINDOW_WARNED: set[str] = set()


def _warn_codex_budget_window_once(site: str) -> None:
    """Log an unresolvable Codex budget window once PER CALL SITE.

    Keyed by site, not by module. A single flag shared by both callers would let
    whichever failed first permanently silence the other, and the two are not
    interchangeable: one degrades the accounting range, the other is the site
    that used to destroy the whole Codex provider. The site also reaches the
    message, so a reader of the log knows which one they are looking at.
    """
    if site in _CODEX_BUDGET_WINDOW_WARNED:
        return
    _CODEX_BUDGET_WINDOW_WARNED.add(site)
    _lib_log.get_logger("dashboard").error(
        "codex budget window could not be resolved at %s "
        "(logged once per process per site)", site, exc_info=True,
    )


def _codex_budget_cost_events(
    context: DashboardReadContext,
    entries: Iterable[object],
) -> tuple[tuple[dt.datetime, float], ...]:
    """Freeze every configured-window cost event for exact idle pace updates.

    #556 S5 §3.5: window resolution is guarded here as well as in
    ``_codex_budget_status_domain``. This runs FIRST at the build site, so an
    unresolvable period raising out of it would take the provider down before
    the status helper's own boundary could name the reason. Degrading to no
    events cannot publish a false ``$0``, because the same failure reaches the
    status helper and nulls the status instead.
    """
    if context.codex_budget is None:
        return ()
    try:
        _period, start_at, end_at = _configured_codex_budget_window(context)
    except Exception:
        _warn_codex_budget_window_once("cost_events")
        return ()
    c = sys.modules["cctally"]
    events: list[tuple[dt.datetime, float]] = []
    for entry in entries:
        timestamp = getattr(entry, "timestamp", None)
        if not isinstance(timestamp, dt.datetime):
            continue
        timestamp = timestamp.astimezone(UTC)
        if not start_at <= timestamp < end_at:
            continue
        loaded_cost = getattr(entry, "cost_usd", None)
        events.append((
            timestamp,
            float(loaded_cost) if loaded_cost is not None else
            c._calculate_codex_entry_cost(
                str(getattr(entry, "model")),
                int(getattr(entry, "input_tokens")),
                int(getattr(entry, "cached_input_tokens")),
                int(getattr(entry, "output_tokens")),
                int(getattr(entry, "reasoning_output_tokens")),
                speed=codex_entry_speed(context.speed, getattr(entry, "service_tier", None)),
            ),
        ))
    return tuple(events)


def _bucket_wire(bucket: Any) -> dict[str, object]:
    result = {
        "label": bucket.bucket,
        "cost_usd": bucket.cost_usd,
        "input_tokens": bucket.input_tokens,
        "cached_input_tokens": bucket.cached_input_tokens,
        "output_tokens": bucket.output_tokens,
        "reasoning_output_tokens": bucket.reasoning_output_tokens,
        "total_tokens": bucket.total_tokens,
        "models": tuple(bucket.models),
        "model_breakdowns": tuple(dict(row) for row in bucket.model_breakdowns),
    }
    for name in ("period_start_at", "period_end_at"):
        value = getattr(bucket, name, None)
        if isinstance(value, dt.datetime):
            result[name.replace("period_", "")] = value.astimezone(UTC).isoformat()
    for name in ("used_pct", "dollar_per_pct"):
        value = getattr(bucket, name, None)
        if value is not None:
            result[name] = value
    account_keys = getattr(bucket, "account_keys", ())
    if account_keys:
        result["account_keys"] = tuple(account_keys)
    return result


def _period_wire(view: Any) -> dict[str, object]:
    return {
        "rows": tuple(_bucket_wire(row) for row in view.rows),
        "total_cost_usd": view.total_cost_usd,
        "total_tokens": view.total_tokens,
        "display_tz": view.display_tz_label,
    }


_CODEX_PERIOD_VIEW_CACHE: dict[object, tuple] = _ObservedDict()
_CODEX_CACHE_REPORT_ROWS: dict[object, tuple] = _ObservedDict()
_CODEX_SESSION_VIEW_CACHE: dict[object, tuple[object, Any]] = _ObservedDict()


def _codex_session_row_key(row: object) -> tuple[str, str]:
    return (
        str(getattr(row, "codex_root", "") or ""),
        str(getattr(row, "session_id_path", "") or ""),
    )


def _codex_session_path_key(source_path: str) -> tuple[str, str]:
    import _lib_aggregators
    id_path, _file_name, _directory = _lib_aggregators._session_path_parts(
        source_path,
    )
    suffix = id_path + ".jsonl"
    root_prefix = (
        source_path[: -len(suffix)]
        if source_path.endswith(suffix) else source_path
    )
    return (
        _lib_aggregators._codex_home_root_from_prefix(root_prefix), id_path,
    )


def _codex_incremental_entry_order(entry: object) -> tuple[object, str, str, int]:
    """Canonical accounting encounter key retained by incremental groups."""
    return (
        getattr(entry, "timestamp"),
        str(getattr(entry, "source_root_key", "") or ""),
        str(getattr(entry, "conversation_key", "") or ""),
        int(getattr(entry, "cache_entry_id", 0) or 0),
    )


def _cached_codex_session_view(
    entries: Iterable[CodexEntry],
    *,
    changed_old: Iterable[object],
    changed_new: Iterable[object],
    cache_key: object,
    semantic_signature: object,
    now_utc: dt.datetime,
    tz_name: str | None,
    speed: str,
    retention: "_CodexRetention | None" = None,
) -> Any:
    """Rebuild only session-file groups touched by accounting changes.

    #862 §1 F3.9 Q9: a projected build (``retention``) carries no delta, so
    its rows come from the retained session groups instead
    (`_retained_codex_session_view`)."""
    values = tuple(entries)
    if retention is not None:
        return _retained_codex_session_view(
            values, retention=retention,
            scope="" if tuple(cache_key) == ("parent",)
            else str(tuple(cache_key)[-1]),
            identity=repr((retention.identity, tz_name, speed)),
            now_utc=now_utc, tz_name=tz_name, speed=speed)
    signature = (semantic_signature, tz_name, speed)
    state = _CODEX_SESSION_VIEW_CACHE.get(cache_key)
    _CODEX_SESSION_VIEW_CACHE.touch(cache_key)
    if state is None or state[0] != signature:
        view = build_codex_session_view(
            values, now_utc=now_utc, tz_name=tz_name, speed=speed,
        )
        groups: dict[tuple[str, str], list[CodexEntry]] = {}
        for entry in values:
            groups.setdefault(
                _codex_session_path_key(entry.source_path), [],
            ).append(entry)
        _CODEX_SESSION_VIEW_CACHE[cache_key] = (
            signature, view,
            {key: tuple(group) for key, group in groups.items()},
        )
        return view
    changed_paths = {
        str(getattr(entry, "source_path", "") or "")
        for entry in (*tuple(changed_old), *tuple(changed_new))
        if getattr(entry, "source_path", None)
    }
    if not changed_paths:
        return state[1]
    affected_keys = {
        _codex_session_path_key(source_path) for source_path in changed_paths
    }
    old_ids = {
        int(getattr(entry, "cache_entry_id", 0) or 0)
        for entry in changed_old
    }
    groups = dict(state[2])
    for key in affected_keys:
        groups[key] = tuple(
            entry for entry in groups.get(key, ())
            if int(getattr(entry, "cache_entry_id", 0) or 0) not in old_ids
        )
    for entry in changed_new:
        key = _codex_session_path_key(entry.source_path)
        groups[key] = (*groups.get(key, ()), entry)
    for key in affected_keys:
        if groups.get(key):
            groups[key] = tuple(sorted(
                groups[key], key=_codex_incremental_entry_order,
            ))
        else:
            groups.pop(key, None)
    partial_entries = tuple(sorted(
        (
            entry for key in affected_keys for entry in groups.get(key, ())
        ),
        key=_codex_incremental_entry_order,
    ))
    partial = build_codex_session_view(
        partial_entries,
        now_utc=now_utc, tz_name=tz_name, speed=speed,
    )
    encounter_order = {
        key: _codex_incremental_entry_order(group[0])
        for key, group in groups.items() if group
    }
    rows_by_encounter = sorted(
        (
            *(row for row in state[1].rows
              if _codex_session_row_key(row) not in affected_keys),
            *partial.rows,
        ),
        key=lambda row: encounter_order.get(
            _codex_session_row_key(row),
            (dt.datetime.max.replace(tzinfo=UTC), "", "", 0),
        ),
    )
    # The canonical aggregator performs a stable descending timestamp sort, so
    # establish first-encounter order before applying that same stable sort.
    rows = tuple(sorted(
        rows_by_encounter, key=lambda row: row.last_activity, reverse=True,
    ))
    # #862 §5.3a: an exact sum of the rows rounded once inside a build.
    import _lib_exact_sum
    total_cost = _lib_exact_sum.money_zero()
    total_tokens = 0
    for row in rows:
        total_cost = _lib_exact_sum.money_add(total_cost, row.cost_usd)
        total_tokens += row.total_tokens
    total_cost = _lib_exact_sum.money_value(total_cost)
    view = replace(
        state[1], rows=rows, total_sessions=len(rows),
        total_cost_usd=total_cost,
        total_tokens=total_tokens,
        period_start=(min((row.last_activity for row in rows), default=None)),
        period_end=now_utc,
    )
    _CODEX_SESSION_VIEW_CACHE[cache_key] = (signature, view, groups)
    return view


def _codex_period_bucket(
    entry: CodexEntry, *, kind: str, tz_name: str | None,
) -> str:
    zone = ZoneInfo(tz_name) if tz_name else None
    local = entry.timestamp.astimezone(zone) if zone else entry.timestamp.astimezone()
    return local.strftime("%Y-%m-%d" if kind == "daily" else "%Y-%m")


def _cached_codex_period_view(
    entries: Iterable[CodexEntry],
    *,
    changed_old: Iterable[CodexEntry],
    changed_new: Iterable[CodexEntry],
    kind: str,
    cache_key: object,
    semantic_signature: object,
    now_utc: dt.datetime,
    tz_name: str | None,
    speed: str,
) -> Any:
    """Rebuild only date/month buckets touched by changed accounting rows."""
    values = tuple(entries)
    signature = (semantic_signature, kind, tz_name, speed)
    state = _CODEX_PERIOD_VIEW_CACHE.get((cache_key, kind))
    _CODEX_PERIOD_VIEW_CACHE.touch((cache_key, kind))
    builder = build_codex_daily_view if kind == "daily" else build_codex_monthly_view
    if state is None or state[0] != signature:
        view = builder(values, now_utc=now_utc, tz_name=tz_name, speed=speed)
        groups: dict[str, list[CodexEntry]] = {}
        for entry in values:
            groups.setdefault(
                _codex_period_bucket(entry, kind=kind, tz_name=tz_name), [],
            ).append(entry)
        _CODEX_PERIOD_VIEW_CACHE[(cache_key, kind)] = (signature, view, groups)
        return view
    old_values = tuple(changed_old)
    new_values = tuple(changed_new)
    affected = {
        _codex_period_bucket(entry, kind=kind, tz_name=tz_name)
        for entry in (*old_values, *new_values)
    }
    if not affected:
        return state[1]
    prior = state[1]
    # Copy the mapping only. Unaffected bucket lists are immutable-by-contract
    # and remain shared; affected buckets below receive fresh lists.
    groups = dict(state[2])
    old_ids = {int(entry.cache_entry_id) for entry in old_values}
    for label in affected:
        groups[label] = [
            entry for entry in groups.get(label, ())
            if int(entry.cache_entry_id) not in old_ids
        ]
    for entry in new_values:
        label = _codex_period_bucket(entry, kind=kind, tz_name=tz_name)
        groups.setdefault(label, []).append(entry)
    for label in affected:
        groups[label].sort(key=lambda entry: (
            entry.timestamp, entry.source_root_key,
            entry.conversation_key, int(entry.cache_entry_id),
        ))
    replacements: dict[str, object] = {}
    for label in affected:
        partial = builder(
            tuple(groups[label]),
            now_utc=now_utc, tz_name=tz_name, speed=speed,
        )
        if partial.rows:
            replacements[label] = partial.rows[0]
        else:
            groups.pop(label, None)
    rows = tuple(sorted(
        (
            *(row for row in prior.rows if row.bucket not in affected),
            *replacements.values(),
        ),
        key=lambda row: row.bucket,
    ))
    # #862 §5.3a: an exact sum of the rows rounded once inside a build.
    import _lib_exact_sum
    total_cost = _lib_exact_sum.money_zero()
    total_tokens = 0
    for row in rows:
        total_cost = _lib_exact_sum.money_add(total_cost, row.cost_usd)
        total_tokens += row.total_tokens
    total_cost = _lib_exact_sum.money_value(total_cost)
    period_start = None
    if rows:
        if kind == "daily":
            first = dt.date.fromisoformat(rows[0].bucket)
            period_start = dt.datetime.combine(first, dt.time.min, tzinfo=UTC)
        else:
            year, month = rows[0].bucket.split("-")
            period_start = dt.datetime(int(year), int(month), 1, tzinfo=UTC)
    view = replace(
        prior,
        rows=rows,
        total_cost_usd=total_cost,
        total_tokens=total_tokens,
        period_start=period_start,
        period_end=now_utc,
        period_civil_bucket=bool(rows),
    )
    _CODEX_PERIOD_VIEW_CACHE[(cache_key, kind)] = (signature, view, groups)
    return view


# ── #862 §1 F3.9 Q9: retained projected report components and session rows ──
#
# A projected capture names its population by the cut it read and carries no
# delta: `changed_old`/`changed_new` are empty, it has no base, and the base
# check and the covered build's exit both clear the delta-advanced caches.
# Before F3.9 the cache report therefore wrapped, refroze and recharged its
# whole 14-day window, and the session view rebuilt every session, on every
# changed version (2.26 s and 3.24 M walk steps, 0.54 s and 0.32 M, per fold
# at current size). Changing the two caches' signatures alone would have
# served stale results, because nothing would have said what changed.
#
# These two stores keep bounded, immutable components of the projected views
# across successful publications instead, each under one key of the existing
# owner (`cache_report_rows`, `session_views`), and certify reuse themselves:
#
# - REUSE KEYS. A store is reused only by a build whose retention identity it
#   names: the store identity and incarnation, the Codex projection generation,
#   feed epoch and pricing digest, the speed, the admitted roots and read
#   scope, and (per view) the display zone, the effective bucket zone and the
#   report window. Anything else starts the store empty.
# - MEMBERSHIP. Within a key, a component is reused only after the slice it
#   covers is compared with the build's complete current projected membership
#   once, entry by entry, by rooted contribution identity and every value the
#   view consumes: timestamp and encounter order, account, model, resolved
#   project, the token and clamped cache lanes, and the carried exact savings
#   and cost (the report consumes the cost rounded; the session view consumes
#   it exact). A group can keep its first entry id while its amounts change,
#   an entry can move day or account, a member can be deleted or age past the
#   rolling cutoff with no row write, and a relabel changes only the resolved
#   project: each is a value or membership difference, so each refreezes the
#   old and the new slice and nothing else. The comparison allocates nothing
#   for an unchanged entry, and the account children reuse the parent's
#   verdicts for the same entry objects within one build.
# - TRANSACTIONS. Every write goes through the owner mapping, so the build
#   journal (`_CodexSourceBuildOverlay`) rolls a rejected build's writes back
#   and a request route's fold, whose journal is always discarded, never
#   advances the installed stores.
# - BYTES. A store's charge is the sum of its components' charges, each walked
#   once, by the owner's charge of the first store that holds it
#   (`_component_bytes`): a report component holds
#   its own copies of every string, timestamp and amount it keeps, so no two
#   retained report components, and no other owner, share an object the walk
#   could pay for twice; only the interpreter's shared singletons (small
#   integers, `None`, booleans, interned strings, the empty tuple, the zero
#   float) are left to the interpreter. An unchanged component is never
#   walked again. A session group instead holds the build's projected entries
#   by reference, and a session spanning two accounts has a parent group and
#   an account child's group over the same entry objects (#862 R3-E R4): such
#   a child group is charged without its members, which the parent's group
#   pays for (`_retained_sessions_bytes`).

#: The key each store occupies in its owner's mapping.
_RETAINED_PROJECTION_KEY = ("retained-projection",)
#: Shard and day versions: unique for the process, so a day's stamp names the
#: exact shards it was frozen from.
_RETAINED_VERSIONS = itertools.count(1)
_ZERO_DELTA = dt.timedelta(0)
_is_interned_str = getattr(sys, "_is_interned", None)


class _CodexRetention:
    """One projected build's retention context (#862 §1 F3.9 Q9): the
    identity the stores must name, and the build-local verdicts the account
    children reuse for the entry objects their parent already compared."""

    __slots__ = ("identity", "report_memo", "session_memo", "path_keys",
                 "accounts")

    def __init__(self, identity: tuple, accounts=()) -> None:
        self.identity = repr(identity)
        #: The accounts the build's visible population holds (its account
        #: partition's keys), which name the account children.
        self.accounts = frozenset(accounts)
        #: id(entry) -> (entry, retained report entry)
        self.report_memo: dict[int, tuple] = {}
        #: session group key -> (current members, retained group)
        self.session_memo: dict[tuple, tuple] = {}
        #: source path -> session group key
        self.path_keys: dict[str, tuple] = {}


def _interpreter_shared(obj) -> bool:
    """An object the interpreter shares between unrelated holders, which no
    retained component can own: left out of every component charge."""
    kind = type(obj)
    if obj is None or kind is bool:
        return True
    if kind is int:
        return -5 <= obj <= 256
    if kind is float:
        return obj == 0.0
    if kind is str:
        if len(obj) <= 1:
            return True
        if _is_interned_str is not None:
            return bool(_is_interned_str(obj))
        return obj.isidentifier()
    if kind is tuple:
        return not obj
    return False


def _retained_component_bytes(component, *, borrowed=None) -> int:
    """One retained component's charge: one walk of what it owns."""
    def excluded(obj) -> bool:
        return _interpreter_shared(obj) or (
            borrowed is not None and borrowed(obj))
    return retained_size_bytes(component, borrowed=excluded)


def _fresh_str(value: str) -> str:
    return value if len(value) <= 1 else (value + "\x00")[:-1]


def _fresh_int(value: int) -> int:
    return value + 0


def _fresh_float(value: float) -> float:
    return float.fromhex(float(value).hex())


def _same_money(a, b) -> bool:
    """Equal as an exact node consumes them: a carried exact sum by its
    exact value, a plain float by its value and sign."""
    if a is b:
        return True
    if a is None or b is None:
        return False
    exact = _lib_exact_sum.ExactFloat
    if type(a) is exact or type(b) is exact:
        return type(a) is type(b) and a.exact == b.exact
    return a == b and (a != 0.0 or str(a) == str(b))


class _RetainedReportEntry:
    """One cache-report entry a retained report shard keeps: the shape the
    report kernel reads (`_aggregate_cache_by_day`, the breakdowns), built
    from its own copies of the values it holds."""

    __slots__ = ("timestamp", "model", "cost_usd", "project_path",
                 "input_tokens", "output_tokens", "cache_read_tokens",
                 "cache_saved_usd", "_cache_entry_id", "_cache_order")

    cache_creation_tokens = 0
    cache_wasted_usd = 0.0

    @property
    def cache_net_usd(self):
        return self.cache_saved_usd

    @property
    def usage(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": self.cache_read_tokens,
        }


class _RetainedReportShard:
    """The retained report entries of one bucket day and one account, in
    encounter order, with their breakdown contributions (unrounded) and the
    string pool every entry of the shard draws its strings from."""

    __slots__ = ("key", "wrappers", "ids", "parts", "pool", "version",
                 "bytes")


class _RetainedReportDay:
    """One scope's frozen report day, and the shard versions it froze."""

    __slots__ = ("stamp", "unit", "bytes")


class _RetainedReport:
    """The retained cache report of one retention identity: its shards, the
    entry index that locates each retained entry, and every scope's days."""

    __slots__ = ("identity", "shards", "index", "days", "bytes")


def _retained_report_entry(entry, project: str, bucket_tz):
    """``(bucket day, retained entry)`` for one projected entry."""
    timestamp = entry.timestamp + _ZERO_DELTA
    cached, uncached, saved = entry.cache_lanes
    cache_entry_id = _fresh_int(int(entry.cache_entry_id))
    wrapped = _RetainedReportEntry()
    wrapped.timestamp = timestamp
    wrapped.model = str(getattr(entry, "model", "") or "unknown")
    wrapped.cost_usd = _fresh_float(float(entry.cost_usd or 0.0))
    wrapped.project_path = project
    wrapped.input_tokens = _fresh_int(int(uncached))
    wrapped.output_tokens = _fresh_int(int(entry.output_tokens))
    wrapped.cache_read_tokens = _fresh_int(int(cached))
    wrapped.cache_saved_usd = saved
    wrapped._cache_entry_id = cache_entry_id
    wrapped._cache_order = (
        timestamp, str(entry.source_root_key or ""),
        str(entry.conversation_key or ""), cache_entry_id)
    return (timestamp.astimezone(bucket_tz).strftime("%Y-%m-%d"), wrapped)


def _same_report_input(entry, wrapped, project: str) -> bool:
    """Does ``wrapped`` still hold every value the report consumes from
    ``entry``?"""
    order = wrapped._cache_order
    lanes = entry.cache_lanes
    return (
        wrapped.timestamp == entry.timestamp
        and order[1] == str(entry.source_root_key or "")
        and order[2] == str(entry.conversation_key or "")
        and wrapped.model == str(getattr(entry, "model", "") or "unknown")
        and wrapped.project_path == project
        and wrapped.cache_read_tokens == lanes[0]
        and wrapped.input_tokens == lanes[1]
        and _same_money(lanes[2], wrapped.cache_saved_usd)
        and wrapped.output_tokens == int(entry.output_tokens)
        and _same_money(float(entry.cost_usd or 0.0), wrapped.cost_usd)
    )


def _retained_report_parts(wrappers) -> tuple:
    """A shard's unrounded breakdown contributions per axis (project, then
    model): ``(key, first encounter, exact net, input, creation, read)`` in
    first-seen order, as the cold breakdown accumulates them."""
    axes: tuple[dict, dict] = ({}, {})
    for wrapped in wrappers:
        if wrapped.model == "<synthetic>":
            continue
        for axis, key in ((axes[0], wrapped.project_path),
                          (axes[1], wrapped.model)):
            parts = axis.get(key)
            if parts is None:
                axis[key] = [wrapped._cache_order, [wrapped.cache_saved_usd],
                             wrapped.input_tokens, wrapped.cache_read_tokens]
            else:
                parts[1].append(wrapped.cache_saved_usd)
                parts[2] += wrapped.input_tokens
                parts[3] += wrapped.cache_read_tokens
    return tuple(
        tuple((key, parts[0], _lib_exact_sum.ExactSum.of(parts[1]),
               parts[2], 0, parts[3]) for key, parts in axis.items())
        for axis in axes)


def _new_retained_report_shard(prior, key, kept, added):
    """A shard holding ``kept`` (already pooled) and ``added`` (pooled
    here), or None when it holds nothing."""
    if not kept and not added:
        return None
    pool = dict(prior.pool) if prior is not None else {}

    def own(text: str) -> str:
        pooled = pool.get(text)
        if pooled is None:
            pooled = _fresh_str(text)
            if len(pooled) > 1:
                pool[pooled] = pooled
        return pooled

    for wrapped in added:
        wrapped.model = own(wrapped.model)
        wrapped.project_path = own(wrapped.project_path)
        order = wrapped._cache_order
        wrapped._cache_order = (order[0], own(order[1]), own(order[2]),
                                order[3])
    wrappers = tuple(sorted((*kept, *added),
                            key=lambda wrapped: wrapped._cache_order))
    shard = _RetainedReportShard()
    shard.key = prior.key if prior is not None else (own(key[0]), own(key[1]))
    shard.wrappers = wrappers
    shard.ids = {wrapped._cache_entry_id: wrapped for wrapped in wrappers}
    shard.parts = _retained_report_parts(wrappers)
    shard.pool = pool
    shard.version = next(_RETAINED_VERSIONS)
    shard.bytes = None
    return shard


def _component_bytes(component, *, borrowed=None) -> int:
    """A retained component's charge, walked once, on the first charge of
    a store that holds it, and kept on the component."""
    if component.bytes is None:
        charged = _retained_component_bytes(component, borrowed=borrowed)
        component.bytes = charged + sys.getsizeof(charged)
    return component.bytes


def _day_strings_borrowed(obj) -> bool:
    # A frozen day's strings are its shards' own, or the kernel's date text.
    return type(obj) is str


def _retained_report_bytes(state) -> int:
    if state.bytes is not None:
        return state.bytes
    total = (sys.getsizeof(state) + sys.getsizeof(state.identity)
             + sys.getsizeof(state.shards) + sys.getsizeof(state.index)
             + sys.getsizeof(state.days))
    total += sum(_component_bytes(shard) for shard in state.shards.values())
    total += sum(_component_bytes(day, borrowed=_day_strings_borrowed)
                 for day in state.days.values())
    state.bytes = total + sys.getsizeof(total)
    return state.bytes


def _retained_cache_report_days(values, *, retention, scope: str,
                                identity: str, cutoff, bucket_tz,
                                project_of, freeze_day):
    """The retained report's frozen days for ``scope`` (``""``: the parent,
    else one account) and the scope's shards, after reconciling the store
    with ``values`` (#862 §1 F3.9 Q9); None when an entry is not a
    projected one, and the caller folds cold."""
    import heapq
    prior = _CODEX_CACHE_REPORT_ROWS.get(_RETAINED_PROJECTION_KEY)
    if not isinstance(prior, _RetainedReport) or prior.identity != identity:
        prior = None
    shards = prior.shards if prior is not None else {}
    index = prior.index if prior is not None else {}
    days = prior.days if prior is not None else {}
    memo = retention.report_memo
    unattributed = _lib_accounts.UNATTRIBUTED
    verified: set[int] = set()
    seen: dict[tuple, int] = {}
    foreign: dict[tuple, set[int]] = {}
    added: dict[tuple, list] = {}

    def in_scope(key) -> bool:
        return not scope or key[1] == scope

    for entry in values:
        if getattr(entry, "cache_lanes", None) is None:
            return None
        if entry.timestamp < cutoff:
            continue
        cache_entry_id = int(entry.cache_entry_id)
        account = str(getattr(entry, "account_key", "") or unattributed)
        key = index.get(cache_entry_id)
        shard = shards.get(key) if key is not None else None
        retained = (shard.ids.get(cache_entry_id)
                    if shard is not None else None)
        if retained is not None and key[1] == account:
            hit = memo.get(id(entry))
            if hit is not None and hit[0] is entry and hit[1] is retained:
                verified.add(cache_entry_id)
                seen[key] = seen.get(key, 0) + 1
                continue
        project = project_of(entry)
        if (retained is not None and key[1] == account
                and _same_report_input(entry, retained, project)):
            verified.add(cache_entry_id)
            seen[key] = seen.get(key, 0) + 1
            memo[id(entry)] = (entry, retained)
            continue
        if retained is not None and not in_scope(key):
            foreign.setdefault(key, set()).add(cache_entry_id)
        day, wrapped = _retained_report_entry(entry, project, bucket_tz)
        added.setdefault((day, account), []).append(wrapped)
        memo[id(entry)] = (entry, wrapped)

    rebuild = set(foreign) | {
        shard.key for shard in (shards.get(key) for key in added)
        if shard is not None}
    for key, shard in shards.items():
        if in_scope(key) and seen.get(key, 0) != len(shard.wrappers):
            rebuild.add(key)
    new_keys = [key for key in added if key not in shards]
    changed = bool(rebuild or new_keys or prior is None)
    new_shards = dict(shards) if changed else shards
    new_index = dict(index) if changed else index
    # Old contributions leave before their replacements arrive.
    rebuilt: list[tuple] = []
    for key in rebuild:
        shard = shards[key]
        drop = foreign.get(key) if not in_scope(key) else None
        kept = tuple(
            wrapped for wrapped in shard.wrappers
            if (int(wrapped._cache_entry_id) not in drop if drop is not None
                else int(wrapped._cache_entry_id) in verified))
        kept_ids = {id(wrapped) for wrapped in kept}
        for wrapped in shard.wrappers:
            if (id(wrapped) not in kept_ids
                    and new_index.get(wrapped._cache_entry_id) is shard.key):
                del new_index[wrapped._cache_entry_id]
        rebuilt.append((shard, kept))
    for shard, kept in rebuilt:
        replacement = _new_retained_report_shard(
            shard, shard.key, kept, added.get(shard.key, ()))
        if replacement is None:
            new_shards.pop(shard.key, None)
            continue
        new_shards[replacement.key] = replacement
    for key in new_keys:
        new_shards_entry = _new_retained_report_shard(None, key, (), added[key])
        new_shards[new_shards_entry.key] = new_shards_entry
    if changed:
        for key, wrappers in added.items():
            shard = new_shards.get(key)
            for wrapped in wrappers:
                new_index.pop(wrapped._cache_entry_id, None)
                new_index[wrapped._cache_entry_id] = shard.key

    by_day: dict[str, list] = {}
    accounts: set[str] = set()
    for key, shard in new_shards.items():
        accounts.add(key[1])
        if in_scope(key):
            by_day.setdefault(key[0], []).append(shard)
    new_days = None
    cached_days: dict[str, object] = {}
    for day, members in by_day.items():
        members.sort(key=lambda shard: shard.version)
        stamp = "|".join(str(shard.version) for shard in members)
        current = days.get((scope, day))
        if current is not None and current.stamp == stamp:
            if current.unit is not None:
                cached_days[day] = current.unit
            continue
        merged = (list(members[0].wrappers) if len(members) == 1
                  else list(heapq.merge(
                      *(shard.wrappers for shard in members),
                      key=lambda wrapped: wrapped._cache_order)))
        unit = freeze_day(merged)
        record = _RetainedReportDay()
        record.stamp = stamp
        record.unit = unit
        record.bytes = None
        if new_days is None:
            new_days = dict(days)
        new_days[(scope, day)] = record
        if unit is not None:
            cached_days[day] = unit
    for day_key in tuple(days):
        if ((day_key[0] == scope and day_key[1] not in by_day)
                or (day_key[0] and day_key[0] not in accounts)):
            if new_days is None:
                new_days = dict(days)
            new_days.pop(day_key, None)
    if changed or new_days is not None:
        state = _RetainedReport()
        state.identity = identity
        state.shards = new_shards
        state.index = new_index
        state.days = new_days if new_days is not None else days
        state.bytes = None
        _CODEX_CACHE_REPORT_ROWS[_RETAINED_PROJECTION_KEY] = state
    else:
        _CODEX_CACHE_REPORT_ROWS.touch(_RETAINED_PROJECTION_KEY)
    return cached_days, [shard for key, shard in new_shards.items()
                         if in_scope(key)]


def _retained_report_breakdowns(shards, kept_dates, crk):
    """The project and model breakdowns over ``kept_dates``, merged from
    the shards' unrounded contributions: one exact sum per key rounded once,
    and first-seen order by the key's earliest entry, as the cold fold."""
    axes: tuple[dict, dict] = ({}, {})
    for shard in shards:
        if shard.key[0] not in kept_dates:
            continue
        for axis, rows in zip(axes, shard.parts):
            for key, first, net, input_tokens, creation, read in rows:
                parts = axis.get(key)
                if parts is None:
                    axis[key] = [first, net, input_tokens, creation, read]
                    continue
                if first < parts[0]:
                    parts[0] = first
                parts[1] = parts[1] + net
                parts[2] += input_tokens
                parts[3] += creation
                parts[4] += read
    result = []
    for axis in axes:
        rows = [
            crk.CacheBreakdownRow(
                key=key,
                cache_hit_percent=crk._compute_cache_hit_percent(
                    parts[2], parts[3], parts[4]),
                net_usd=parts[1].value("fsum"),
                input_tokens=parts[2],
                cache_creation_tokens=parts[3],
                cache_read_tokens=parts[4],
            )
            for key, parts in sorted(axis.items(),
                                     key=lambda item: item[1][0])
        ]
        result.append(crk._finalize_breakdown_rows(rows))
    return result[0], result[1]


class _RetainedSessionGroup:
    """One canonical rooted session-path group's members and its row."""

    __slots__ = ("key", "members", "row", "bytes", "shared_bytes")


class _RetainedSessions:
    """The retained session rows of one retention identity, per scope."""

    __slots__ = ("identity", "scopes", "bytes")


def _codex_session_group_key(source_path: str) -> tuple[str, str]:
    """The session aggregator's own group key for one source path
    (`_lib_aggregators._aggregate_codex_sessions`)."""
    import _lib_aggregators
    id_path, _file_name, _directory = _lib_aggregators._session_path_parts(
        source_path)
    suffix = id_path + ".jsonl"
    root_prefix = (source_path[: -len(suffix)]
                   if source_path.endswith(suffix) else source_path)
    return (_fresh_str(root_prefix), _fresh_str(id_path))


def _same_session_members(old, new) -> bool:
    if len(old) != len(new):
        return False
    for a, b in zip(old, new):
        if a is b:
            continue
        if (a != b or a.cache_entry_id != b.cache_entry_id
                or a.source_root_key != b.source_root_key
                or a.conversation_key != b.conversation_key
                or not _same_money(a.cost_usd, b.cost_usd)):
            return False
    return True


def _session_group_bytes_without_members(group) -> int:
    """A session group's charge without its member entries (held, and paid
    for, by the parent's group of the same session), walked once and kept
    on the group: its members never change."""
    if group.shared_bytes is None:
        members = {id(entry) for entry in group.members}
        charged = _retained_component_bytes(
            group, borrowed=lambda obj: id(obj) in members)
        group.shared_bytes = charged + sys.getsizeof(charged)
    return group.shared_bytes


def _retained_sessions_bytes(state) -> int:
    if state.bytes is not None:
        return state.bytes
    total = (sys.getsizeof(state) + sys.getsizeof(state.identity)
             + sys.getsizeof(state.scopes))
    parent = state.scopes.get("") or {}
    parent_groups = {id(group) for group in parent.values()}
    parent_entries: "set[int] | None" = None
    groups: dict[int, int] = {}
    for scope, scope_groups in state.scopes.items():
        total += sys.getsizeof(scope_groups)
        if not _interpreter_shared(scope):
            total += sys.getsizeof(scope)
        for group in scope_groups.values():
            if id(group) in groups:
                continue
            if scope and id(group) not in parent_groups and group.members:
                # #862 R3-E R4: a child group of a session spanning accounts
                # holds entries its parent group already pays for.
                if parent_entries is None:
                    parent_entries = {id(entry) for held in parent.values()
                                      for entry in held.members}
                if all(id(entry) in parent_entries
                       for entry in group.members):
                    groups[id(group)] = (
                        _session_group_bytes_without_members(group))
                    continue
            groups[id(group)] = _component_bytes(group)
    total += sum(groups.values())
    state.bytes = total + sys.getsizeof(total)
    return state.bytes


def _retained_codex_session_view(values, *, retention, scope: str,
                                 identity: str, now_utc, tz_name, speed):
    """The session view of ``values`` from retained session rows (#862 §1
    F3.9 Q9): a group whose complete current membership equals its retained
    members keeps its row, and only a changed, new or departed group is
    folded. Rows keep the cold order: first encounter, then a stable sort
    by last activity; totals are the cold builder's."""
    import _lib_aggregators
    import _lib_view_models
    prior = _CODEX_SESSION_VIEW_CACHE.get(_RETAINED_PROJECTION_KEY)
    if not isinstance(prior, _RetainedSessions) or prior.identity != identity:
        prior = None
    prior_groups = prior.scopes.get(scope) if prior is not None else None
    path_keys = retention.path_keys
    current: dict[tuple, list] = {}
    for entry in values:
        source_path = entry.source_path
        key = path_keys.get(source_path)
        if key is None:
            key = _codex_session_group_key(source_path)
            path_keys[source_path] = key
        bucket = current.get(key)
        if bucket is None:
            current[key] = [entry]
        else:
            bucket.append(entry)
    memo = retention.session_memo
    groups: dict[tuple, _RetainedSessionGroup] = {}
    changed = prior_groups is None
    for key, members in current.items():
        hit = memo.get(key)
        if (hit is not None and len(hit[0]) == len(members)
                and all(a is b for a, b in zip(hit[0], members))):
            group = hit[1]
        else:
            group = prior_groups.get(key) if prior_groups else None
            if group is None or not _same_session_members(
                    group.members, members):
                rows = _lib_aggregators._aggregate_codex_sessions(
                    members, speed=speed)
                if len(rows) != 1:
                    raise AssertionError(
                        "one session group produced several rows")
                group = _RetainedSessionGroup()
                group.key = key
                group.members = tuple(members)
                group.row = rows[0]
                group.bytes = None
                group.shared_bytes = None
            memo[key] = (members, group)
        if prior_groups is None or prior_groups.get(group.key) is not group:
            changed = True
        groups[group.key] = group
    if prior_groups is not None and len(prior_groups) != len(groups):
        changed = True
    if changed:
        scopes = dict(prior.scopes) if prior is not None else {}
        scopes[_fresh_str(scope)] = groups
        if not scope:
            # A child naming an account the parent population no longer
            # holds is pruned; it rebuilds if asked. #862 R3-E R4: by
            # account, not by shared groups, so a child whose every session
            # spans accounts (none of its groups the parent's) is kept.
            accounts = retention.accounts
            for name in tuple(scopes):
                if name and name not in accounts:
                    del scopes[name]
        state = _RetainedSessions()
        state.identity = identity
        state.scopes = scopes
        state.bytes = None
        _CODEX_SESSION_VIEW_CACHE[_RETAINED_PROJECTION_KEY] = state
    else:
        _CODEX_SESSION_VIEW_CACHE.touch(_RETAINED_PROJECTION_KEY)
    rows = [group.row for group in groups.values()]
    rows.sort(key=lambda row: row.last_activity, reverse=True)
    return _lib_view_models._build_codex_session_view_from_rows(
        rows, now_utc=now_utc, tz_name=tz_name)


def _charge_cache_report_entry(key, value) -> int:
    """The cache report owner's charge: the retained store's own component
    charge, or one walk of a cold entry's own structure."""
    if isinstance(value, _RetainedReport):
        return _retained_report_bytes(value)
    return _charge_borrowing_payloads(key, value)


def _codex_cache_report_wire(
    entries: Iterable[object],
    *,
    metadata: Mapping[tuple[str, str], Mapping[str, object]],
    by_accounting_identity: "Mapping[tuple[str, str, str], Mapping[str, object]] | None" = None,
    withhold_projects: bool = False,
    now_utc: dt.datetime,
    display_tz_name: str | None,
    speed: str,
    anomaly_threshold_pp: int = 15,
    window_days: int = 14,
    cache_key: object | None = None,
    changed_old: Iterable[object] = (),
    changed_new: Iterable[object] = (),
    semantic_signature: object | None = None,
    retention: "_CodexRetention | None" = None,
) -> dict[str, object]:
    """Compute the canonical cache report from Codex's inclusive counters.

    Codex input is cache-inclusive, so the shared cache-report kernel receives
    uncached input plus cached input as two disjoint counters. OpenAI does not
    charge a cache-write premium; the counterfactual is therefore the exact
    uncached-vs-cached input price difference for each token-count event.
    """
    c = sys.modules["cctally"]
    crk = c._load_sibling("_lib_cache_report")
    # #443 S2 F18 — the one serializer shared with the Claude producer.
    wire = c._load_sibling("_lib_cache_report_wire")
    display_tz = ZoneInfo(display_tz_name) if display_tz_name else None
    cutoff = now_utc - dt.timedelta(days=window_days)
    bucket_tz = crk._resolve_bucket_tz(display_tz)

    cache_saved_usd = c._load_sibling("_lib_pricing").codex_cache_saved_usd

    def _project_of(entry: object) -> str:
        # #845 §4.4: in the partial generation the lookup is by accounting
        # identity, so one rollout path hosting a healthy and a malformed
        # conversation does not publish one decision for both. An entry the
        # identity map leaves unattributed lands in this fold's existing
        # `(unknown)` bucket, which is its not-attributed bucket rather than a
        # project.
        if by_accounting_identity is not None:
            item_metadata = by_accounting_identity.get(
                _codex_accounting_identity(entry)) or {}
        else:
            identity = (
                str(getattr(entry, "source_root_key", "") or ""),
                str(getattr(entry, "source_path", "") or ""),
            )
            item_metadata = metadata.get(identity) or {}
        return (
            str(getattr(entry, "project_label", "") or "").strip()
            or str(item_metadata.get("project_label") or "").strip()
            or "(unknown)"
        )

    def _wrap_entry(entry: object) -> object | None:
        timestamp = getattr(entry, "timestamp", None)
        if not isinstance(timestamp, dt.datetime) or timestamp < cutoff:
            return None
        model = str(getattr(entry, "model", "") or "unknown")
        input_tokens = int(getattr(entry, "input_tokens", 0))
        projected = getattr(entry, "cache_lanes", None)
        if projected is not None:
            # #862 T10: a projected contribution group carries the per-entry
            # clamp and saving already summed (the projector applies the same
            # kernel to each member entry), since neither is linear in the
            # group's summed counters.
            cached_tokens, uncached_tokens, saved = projected
        else:
            cached_tokens = min(
                input_tokens, int(getattr(entry, "cached_input_tokens", 0)))
            uncached_tokens = max(0, input_tokens - cached_tokens)
            saved = cache_saved_usd(
                model, input_tokens,
                int(getattr(entry, "cached_input_tokens", 0)),
                codex_entry_speed(speed, getattr(entry, "service_tier", None)))
        project = _project_of(entry)
        return SimpleNamespace(
            timestamp=timestamp,
            model=model,
            cost_usd=_lib_exact_sum.carried_float(
                getattr(entry, "cost_usd", 0.0)),
            project_path=project,
            input_tokens=uncached_tokens,
            output_tokens=int(getattr(entry, "output_tokens", 0)),
            cache_creation_tokens=0,
            cache_read_tokens=cached_tokens,
            cache_saved_usd=saved,
            cache_wasted_usd=0.0,
            cache_net_usd=saved,
            _cache_entry_id=int(getattr(entry, "cache_entry_id", 0) or 0),
            _cache_day=timestamp.astimezone(bucket_tz).strftime("%Y-%m-%d"),
            _cache_order=_codex_incremental_entry_order(entry),
            usage={
                "input_tokens": uncached_tokens,
                "output_tokens": int(getattr(entry, "output_tokens", 0)),
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": cached_tokens,
            },
        )

    def _freeze_day(day_entries: Iterable[object]):
        """Freeze one changed day without re-folding the retained window."""
        day_values = tuple(day_entries)
        rows = crk._aggregate_cache_by_day(
            day_values,
            display_tz=display_tz,
            pricing=c.CODEX_MODEL_PRICING,
            cost_calculator=(
                lambda _model, _usage, _mode, cost, *, request_at: float(
                    cost or 0.0)
            ),
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise AssertionError("one cache-report day produced multiple rows")
        row = rows[0]
        project_nets: dict[str, list[float]] = {}
        project_tokens: dict[str, list[int]] = {}
        for entry in day_values:
            if entry.model == "<synthetic>":
                continue
            project = entry.project_path or "(unknown)"
            project_nets.setdefault(project, []).append(entry.cache_net_usd)
            tokens = project_tokens.setdefault(project, [0, 0, 0])
            tokens[0] += entry.input_tokens
            tokens[1] += entry.cache_creation_tokens
            tokens[2] += entry.cache_read_tokens
        project_partials = tuple(sorted(
            (
                project,
                crk._ProjectPartial(
                    net_usd=stable_sum(project_nets[project]),
                    input_tokens=tokens[0],
                    cache_creation_tokens=tokens[1],
                    cache_read_tokens=tokens[2],
                ),
            )
            for project, tokens in project_tokens.items()
        ))
        return crk.CachedCacheReportDay(
            date=row.date,
            cache_hit_percent=row.cache_hit_percent,
            input_tokens=row.input_tokens,
            output_tokens=row.output_tokens,
            cache_creation_tokens=row.cache_creation_tokens,
            cache_read_tokens=row.cache_read_tokens,
            cost=row.cost,
            saved_usd=row.saved_usd,
            wasted_usd=row.wasted_usd,
            net_usd=row.net_usd,
            model_breakdowns=tuple(
                crk._FrozenModelBreakdown(
                    model_name=model.model_name,
                    input_tokens=model.input_tokens,
                    output_tokens=model.output_tokens,
                    cache_creation_tokens=model.cache_creation_tokens,
                    cache_read_tokens=model.cache_read_tokens,
                    cache_hit_percent=model.cache_hit_percent,
                    cost=model.cost,
                    saved_usd=model.saved_usd,
                    wasted_usd=model.wasted_usd,
                    net_usd=model.net_usd,
                )
                for model in row.model_breakdowns
            ),
            project_partials=project_partials,
        )

    values = tuple(entries)
    cacheable = cache_key is not None and all(
        int(getattr(entry, "cache_entry_id", 0) or 0) for entry in values
    )
    signature = (semantic_signature, speed, window_days, display_tz_name)
    cached_days = None
    retained = None
    if (retention is not None and cache_key is not None
            and by_accounting_identity is None
            and _lib_exact_sum.exact_money()):
        # #862 §1 F3.9 Q9: a projected build's report reconciles the
        # retained components with this population instead.
        retained = _retained_cache_report_days(
            values, retention=retention,
            scope="" if tuple(cache_key) == ("parent",)
            else str(tuple(cache_key)[-1]),
            identity=repr((retention.identity, window_days, display_tz_name,
                           str(bucket_tz), speed)),
            cutoff=cutoff, bucket_tz=bucket_tz, project_of=_project_of,
            freeze_day=_freeze_day)
    if retained is not None:
        cached_days, retained_shards = retained
        wrapped = []
    elif not cacheable:
        wrapped = [
            wrapped_entry for entry in values
            if (wrapped_entry := _wrap_entry(entry)) is not None
        ]
    else:
        state = _CODEX_CACHE_REPORT_ROWS.get(cache_key)
        _CODEX_CACHE_REPORT_ROWS.touch(cache_key)
        if state is None or len(state) != 4 or state[0] != signature:
            cached_rows = {}
            for entry in values:
                wrapped_entry = _wrap_entry(entry)
                if wrapped_entry is not None:
                    cached_rows[int(entry.cache_entry_id)] = wrapped_entry
            groups: dict[str, tuple[int, ...]] = {}
            mutable_groups: dict[str, list[int]] = {}
            for entry in cached_rows.values():
                mutable_groups.setdefault(entry._cache_day, []).append(
                    entry._cache_entry_id)
            for day, ids in mutable_groups.items():
                groups[day] = tuple(sorted(
                    ids, key=lambda cache_id: cached_rows[cache_id]._cache_order,
                ))
            cached_days = {
                day: _freeze_day(cached_rows[cache_id] for cache_id in ids)
                for day, ids in groups.items()
            }
        else:
            cached_rows = dict(state[1])
            groups = dict(state[2])
            cached_days = dict(state[3])
            affected_days: set[str] = set()
            old_ids: set[int] = set()
            # The accounting population is wider than the cache-report window.
            # Rows can therefore age out without any ledger mutation. Preserve
            # the old full-fold contract by evicting them whenever a later
            # dirty source build advances `now_utc`.
            for cache_entry_id, prior in tuple(cached_rows.items()):
                if prior.timestamp < cutoff:
                    old_ids.add(cache_entry_id)
                    affected_days.add(prior._cache_day)
                    cached_rows.pop(cache_entry_id, None)
            for entry in changed_old:
                cache_entry_id = int(getattr(entry, "cache_entry_id", 0) or 0)
                if cache_entry_id:
                    old_ids.add(cache_entry_id)
                    prior = cached_rows.get(cache_entry_id)
                    if prior is not None:
                        affected_days.add(prior._cache_day)
                    cached_rows.pop(cache_entry_id, None)
            for entry in changed_new:
                cache_entry_id = int(getattr(entry, "cache_entry_id", 0) or 0)
                if not cache_entry_id:
                    continue
                wrapped_entry = _wrap_entry(entry)
                # A replaced row's PREVIOUS day has to be retired with it
                # (#769 S4 #782). `groups` files each id under the day it was
                # last frozen at, and only `old_ids` removes it from there, so
                # replacing a row whose day moved left the id in both groups.
                # Refreezing the old day then handed `_aggregate_cache_by_day`
                # two dates at once and it raised
                # "one cache-report day produced multiple rows" — and when the
                # old day was NOT refrozen, it silently kept publishing a row
                # that no longer belonged to it. The same applies when the
                # replacement wraps to None (the row aged past the window):
                # without this the id stays in `groups` while `cached_rows` no
                # longer holds it, and the next refreeze of that day raises
                # KeyError while sorting.
                prior = cached_rows.get(cache_entry_id)
                if wrapped_entry is None:
                    if prior is not None:
                        old_ids.add(cache_entry_id)
                        affected_days.add(prior._cache_day)
                    cached_rows.pop(cache_entry_id, None)
                else:
                    if (prior is not None
                            and prior._cache_day != wrapped_entry._cache_day):
                        old_ids.add(cache_entry_id)
                        affected_days.add(prior._cache_day)
                    cached_rows[cache_entry_id] = wrapped_entry
                    affected_days.add(wrapped_entry._cache_day)
            for day in affected_days:
                groups[day] = tuple(
                    cache_id for cache_id in groups.get(day, ())
                    if cache_id not in old_ids
                )
            for entry in changed_new:
                cache_entry_id = int(getattr(entry, "cache_entry_id", 0) or 0)
                wrapped_entry = cached_rows.get(cache_entry_id)
                if wrapped_entry is not None:
                    groups[wrapped_entry._cache_day] = (
                        *groups.get(wrapped_entry._cache_day, ()), cache_entry_id,
                    )
            for day in affected_days:
                ids = tuple(sorted(
                    dict.fromkeys(groups.get(day, ())),
                    key=lambda cache_id: cached_rows[cache_id]._cache_order,
                ))
                if ids:
                    groups[day] = ids
                    cached_days[day] = _freeze_day(
                        cached_rows[cache_id] for cache_id in ids)
                else:
                    groups.pop(day, None)
                    cached_days.pop(day, None)
        cached_days = {
            day: unit for day, unit in cached_days.items() if unit is not None
        }
        _CODEX_CACHE_REPORT_ROWS[cache_key] = (
            signature, cached_rows, groups, cached_days,
        )
        wrapped = []

    # One current day per invocation (#443 S3 F23): the focal day and the
    # entry filter below both resolve through the SAME zone the kernel
    # buckets by. ``display_tz or UTC`` diverged from host-local bucketing
    # on every non-UTC host, which published a fabricated spotlight and let
    # the breakdowns draw from a different entry population than the days.
    today_iso = now_utc.astimezone(bucket_tz).strftime("%Y-%m-%d")
    if not wrapped and not cached_days:
        # An empty store measured nothing, so ``observed`` is False and
        # every applicable predicate is unevaluated. The client
        # short-circuits on ``is_empty`` before reading either, so this
        # costs nothing and keeps the empty and populated returns one shape.
        return wire.build_cache_report_wire(
            provider="codex", window_days=window_days,
            anomaly_threshold_pp=anomaly_threshold_pp,
            anomaly_window_days=window_days,
            today={
                "date": today_iso, "cache_hit_percent": 0.0,
                "baseline_median_percent": None, "delta_pp": None,
                "net_usd": 0.0, "saved_usd": 0.0, "wasted_usd": 0.0,
                "anomaly_triggered": False, "anomaly_reasons": (),
                "baseline_daily_row_count": 0,
                "anomaly_unevaluated": wire.CODEX_PREDICATES, "observed": False,
            },
            days=(), by_project=(), by_model=(),
            seven_day_net_usd=0.0, seven_day_anomaly_count=0,
            fourteen_day_counterfactual_usd=0.0,
            fourteen_day_efficiency_ratio=0.0, is_empty=True,
        )

    if cached_days is None:
        result = crk._build_cache_report(
            wrapped,
            now_utc=now_utc,
            window_days=window_days,
            anomaly_threshold_pp=anomaly_threshold_pp,
            anomaly_window_days=window_days,
            display_tz=display_tz,
            pricing=c.CODEX_MODEL_PRICING,
            cost_calculator=lambda _model, _usage, _mode, cost, *, request_at: (
                float(cost or 0.0)),
        )
    else:
        result = crk.classify_and_summarize(
            [
                crk.reconstruct_cache_row(cached_days[day])
                for day in sorted(cached_days)
            ],
            now_utc=now_utc,
            window_days=window_days,
            anomaly_threshold_pp=anomaly_threshold_pp,
            anomaly_window_days=window_days,
            display_tz=display_tz,
        )
    raw_rows = sorted(result.rows, key=lambda row: row.date or "", reverse=True)
    today_row = next((row for row in raw_rows if row.date == today_iso), None)
    # #443 F13/F14 — both charts label their rightmost element "Today"
    # positionally, so an idle day left the newest REAL row wearing that
    # label while the spotlight published a fabricated 0%. The Claude
    # builder solves this with a synthetic row for exactly this reason;
    # Codex now does the same. Slice AFTER inserting, as Claude does.
    synthetic_today = today_row is None
    day_dicts = [{
        "date": row.date or "",
        "cache_hit_percent": row.cache_hit_percent,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "cache_creation_tokens": row.cache_creation_tokens,
        "cache_read_tokens": row.cache_read_tokens,
        "saved_usd": row.saved_usd,
        "wasted_usd": row.wasted_usd,
        "net_usd": row.net_usd,
        "anomaly_triggered": row.anomaly_triggered,
        "anomaly_reasons": tuple(row.anomaly_reasons),
        "anomaly_unevaluated": tuple(getattr(row, "anomaly_unevaluated", ())),
        "observed": True,
    } for row in raw_rows]
    if synthetic_today:
        day_dicts.insert(0, {
            "date": today_iso, "cache_hit_percent": 0.0,
            "input_tokens": 0, "output_tokens": 0,
            "cache_creation_tokens": 0, "cache_read_tokens": 0,
            "saved_usd": 0.0, "wasted_usd": 0.0, "net_usd": 0.0,
            "anomaly_triggered": False, "anomaly_reasons": (),
            "anomaly_unevaluated": wire.CODEX_PREDICATES, "observed": False,
        })
    days = tuple(day_dicts[:window_days])
    # #443 S3 F22: the rows the median was actually taken over, not every
    # non-today row. The old count was unbounded by the baseline window.
    baseline_count = result.today_baseline_sample_count
    baseline = result.today_baseline_median
    today_hit = today_row.cache_hit_percent if today_row else 0.0
    kept_dates = {row["date"] for row in days}
    if retained is not None:
        by_project, by_model = _retained_report_breakdowns(
            retained_shards, kept_dates, crk)
    elif cached_days is None:
        kept_entries = [
            entry for entry in wrapped
            if entry.timestamp.astimezone(bucket_tz).strftime("%Y-%m-%d")
            in kept_dates
        ]
        by_project = crk._aggregate_cache_breakdown(
            kept_entries, key_fn=lambda entry: entry.project_path,
            pricing=c.CODEX_MODEL_PRICING,
        )
        by_model = crk._aggregate_cache_breakdown(
            kept_entries, key_fn=lambda entry: entry.model,
            pricing=c.CODEX_MODEL_PRICING,
        )
    else:
        # Preserve the prior exact float fold: one stable_sum over every
        # individual entry net, not a stable_sum of per-day stable_sums (the
        # latter can differ by one ULP). Walk the already-wrapped immutable
        # rows once and accumulate both axes together, avoiding the old two
        # full pricing/adapter folds while retaining first-seen tie order.
        breakdowns: dict[str, dict[str, list[object]]] = {
            "project": {}, "model": {},
        }
        for raw in values:
            cache_entry_id = int(getattr(raw, "cache_entry_id", 0) or 0)
            entry = cached_rows.get(cache_entry_id)
            if (
                entry is None or entry._cache_day not in kept_dates
                or entry.model == "<synthetic>"
            ):
                continue
            for axis, key in (
                ("project", entry.project_path), ("model", entry.model),
            ):
                parts = breakdowns[axis].setdefault(
                    key, [[], 0, 0, 0],
                )
                parts[0].append(entry.cache_net_usd)
                parts[1] += entry.input_tokens
                parts[2] += entry.cache_creation_tokens
                parts[3] += entry.cache_read_tokens

        def _finish_breakdown(axis: str):
            rows = []
            for key, parts in breakdowns[axis].items():
                rows.append(crk.CacheBreakdownRow(
                    key=key,
                    cache_hit_percent=crk._compute_cache_hit_percent(
                        parts[1], parts[2], parts[3],
                    ),
                    net_usd=stable_sum(parts[0]),
                    input_tokens=parts[1],
                    cache_creation_tokens=parts[2],
                    cache_read_tokens=parts[3],
                ))
            return crk._finalize_breakdown_rows(rows)

        by_project = _finish_breakdown("project")
        by_model = _finish_breakdown("model")
    if withhold_projects:
        # #845 §4.5. The conversation-metadata read failed, so no entry has a
        # project identity at all. Publishing an empty collection says that;
        # converting every entry to `(unknown)` would report a bucket the
        # reader cannot distinguish from a real absence of attribution.
        by_project = ()
    seven = days[:7]
    saved_total = stable_sum(float(row["saved_usd"]) for row in days)
    wasted_total = stable_sum(float(row["wasted_usd"]) for row in days)
    efficiency_denom = saved_total + abs(wasted_total)
    return wire.build_cache_report_wire(
        provider="codex",
        window_days=window_days,
        anomaly_threshold_pp=anomaly_threshold_pp,
        anomaly_window_days=window_days,
        today={
            "date": today_iso,
            "cache_hit_percent": today_hit,
            "baseline_median_percent": baseline,
            "delta_pp": today_hit - baseline if baseline is not None else None,
            "net_usd": today_row.net_usd if today_row else 0.0,
            "saved_usd": today_row.saved_usd if today_row else 0.0,
            "wasted_usd": today_row.wasted_usd if today_row else 0.0,
            "anomaly_triggered": today_row.anomaly_triggered if today_row else False,
            "anomaly_reasons": tuple(today_row.anomaly_reasons) if today_row else (),
            "baseline_daily_row_count": baseline_count,
            "anomaly_unevaluated": (
                tuple(getattr(today_row, "anomaly_unevaluated", ()))
                if today_row else wire.CODEX_PREDICATES
            ),
            "observed": today_row is not None,
        },
        days=days,
        by_project=tuple({
            "key": row.key, "cache_hit_percent": row.cache_hit_percent,
            "net_usd": row.net_usd,
        } for row in by_project),
        by_model=tuple({
            "key": row.key, "cache_hit_percent": row.cache_hit_percent,
            "net_usd": row.net_usd,
        } for row in by_model),
        seven_day_net_usd=stable_sum(float(row["net_usd"]) for row in seven),
        # Placeholder: on the Codex path the builder RECOMPUTES this from
        # the day blocks it has already filtered, because a count taken
        # here would still include verdicts whose only reason is about to
        # be dropped as inapplicable. Computing it twice would just invite
        # the two to drift.
        seven_day_anomaly_count=0,
        fourteen_day_counterfactual_usd=saved_total,
        fourteen_day_efficiency_ratio=(
            saved_total / efficiency_denom if efficiency_denom > 1e-9 else 0.0
        ),
        is_empty=False,
    )


#: Per-file terminal thread aliases, each with its file's first accounting
#: instant.
#:
#: #901 W2 (spec §5.2, T2). The pre-#901 form LEFT JOINed every accounting row
#: and GROUPed the join back to one row per file, which needed two temp b-trees
#: over the joined history (168 MB of temp-file writes per Codex-active build on
#: the measured store). ``codex_session_files.path`` is the primary key, so the
#: grouping only ever collapsed one file's joined rows; a correlated MIN per
#: file answers the same question with one covering seek of
#: ``idx_codex_entries_root_path_time``, and ``idx_codex_files_alias_recent``
#: (partial on the same filter, in the final order) removes the sorter. A file
#: with no accounting row still yields NULL, and the root qualification is
#: unchanged. Module-level so the plan tests assert THIS text rather than a
#: copy that can drift from it.
_CODEX_FILE_ALIAS_SQL = (
    "SELECT f.source_root_key, f.path, f.last_native_thread_id, "
    "f.last_session_id, "
    "(SELECT MIN(e.timestamp_utc) FROM codex_session_entries AS e "
    "WHERE e.source_root_key=f.source_root_key AND e.source_path=f.path) "
    "FROM codex_session_files AS f "
    "WHERE f.last_native_thread_id IS NOT NULL AND f.last_native_thread_id != '' "
    "ORDER BY f.last_ingested_at DESC, f.path DESC"
)

#: Conversation threads with their accounting session and first accounting
#: instant (#901 W2, spec §5.2, T2).
#:
#: Two INDEPENDENT correlated lookups replace the pre-#901 ``WITH accounting``
#: CTE, which grouped every accounting row (materialized, then probed through
#: an automatic index, then sorted). The accounting session is the row with the
#: minimum ``id`` (``idx_codex_entries_root_path``, whose trailing rowid makes it
#: a seek) and ``started_at`` is the minimum ``timestamp_utc``
#: (``idx_codex_entries_root_path_time``); they need not be the same row, which
#: is exactly what the CTE's two independent minima computed.
#: ``idx_codex_threads_recent`` serves the final order. A thread with no
#: accounting rows still yields NULL for both.
_CODEX_CONVERSATION_METADATA_CORE_SQL = (
    "SELECT t.source_root_key, t.source_path, t.native_thread_id, "
    "(SELECT e.session_id FROM codex_session_entries AS e WHERE e.id = ("
    "SELECT MIN(f.id) FROM codex_session_entries AS f "
    "WHERE f.source_root_key=t.source_root_key AND f.source_path=t.source_path"
    ")) AS accounting_session_id, "
    "CAST(t.cwd AS BLOB) AS cwd_blob, "
    "CAST(t.git_json AS BLOB) AS git_json_blob, "
    "(SELECT MIN(s.timestamp_utc) FROM codex_session_entries AS s "
    "WHERE s.source_root_key=t.source_root_key AND s.source_path=t.source_path"
    ") AS started_at, t.last_seen_utc "
    "FROM codex_conversation_threads AS t "
    "ORDER BY t.last_seen_utc DESC, t.conversation_key DESC"
)


#: The two metadata reads over named rows only (#862 T10 item 2): the same
#: projection as the whole-table statements above, restricted to the thread
#: and file-alias rows ``codex_metadata_scope`` names and returned unordered
#: (each lookup is a primary-key seek, so no statement reads a row it does
#: not return); the caller restores the whole-table statement's order with
#: the SQLite storage-class order keys.
_CODEX_CONVERSATION_METADATA_SCOPED_SQL = (
    _CODEX_CONVERSATION_METADATA_CORE_SQL.replace(
        "t.last_seen_utc FROM codex_conversation_threads AS t "
        "ORDER BY t.last_seen_utc DESC, t.conversation_key DESC",
        "t.last_seen_utc, t.conversation_key "
        "FROM codex_conversation_threads AS t "
        "WHERE t.conversation_key IN (SELECT value FROM json_each(?))")
)
_CODEX_FILE_ALIAS_SCOPED_SQL = (
    _CODEX_FILE_ALIAS_SQL.replace(
        "f.path) FROM codex_session_files AS f "
        "WHERE f.last_native_thread_id IS NOT NULL",
        "f.path), f.last_ingested_at FROM codex_session_files AS f "
        "WHERE f.path IN (SELECT value FROM json_each(?)) "
        "AND f.last_native_thread_id IS NOT NULL").replace(
        " ORDER BY f.last_ingested_at DESC, f.path DESC", "")
)
if (_CODEX_CONVERSATION_METADATA_SCOPED_SQL
        == _CODEX_CONVERSATION_METADATA_CORE_SQL
        or "ORDER BY" in _CODEX_FILE_ALIAS_SCOPED_SQL
        or "json_each" not in _CODEX_FILE_ALIAS_SCOPED_SQL):
    raise RuntimeError("the scoped Codex metadata statements no longer "
                       "derive from the whole-table statements")


def _codex_scoped_metadata_rows(
    cache_conn: sqlite3.Connection, scope: "tuple[Sequence[str], Sequence[str]]",
) -> "tuple[tuple, tuple]":
    """``(core rows, file-alias rows)`` of the scope's named rows, in the
    whole-table statements' order and shape (#862 T10 item 2)."""
    from _cctally_source_analytics import _sqlite_order_key
    thread_keys, file_paths = scope
    core = sorted(
        cache_conn.execute(_CODEX_CONVERSATION_METADATA_SCOPED_SQL,
                           (json.dumps(list(thread_keys), allow_nan=False),)),
        key=lambda row: (_sqlite_order_key(row[7]),
                         _sqlite_order_key(row[8])),
        reverse=True)
    aliases = sorted(
        cache_conn.execute(_CODEX_FILE_ALIAS_SCOPED_SQL,
                           (json.dumps(list(file_paths), allow_nan=False),)),
        key=lambda row: (_sqlite_order_key(row[5]),
                         _sqlite_order_key(row[1])),
        reverse=True)
    return (tuple(row[:8] for row in core),
            tuple(row[:5] for row in aliases))


@dataclass(frozen=True)
class _CodexConversationMetadataRead:
    """The typed result of the conversation-metadata read (#845 §4.5).

    ``metadata`` is the legacy path map, keyed ``(source_root_key,
    source_path)`` and built exactly as it was. ``by_accounting_identity`` is
    the per-conversation map of §4.4, keyed ``(source_root_key,
    conversation_key or "", source_path)`` and materialized only for the
    partial generation. ``error`` distinguishes a store with no Codex
    conversations, which returns two empty maps and ``None``, from a read that
    failed, which returns two empty maps and the exception: without it the two
    were byte-identical afterwards and the second published as the first.
    """

    metadata: "Mapping[tuple[str, str], Mapping[str, object]]"
    by_accounting_identity: "Mapping[tuple[str, str, str], Mapping[str, object]]"
    error: "BaseException | None" = None


def _codex_accounting_identity(entry: object) -> tuple[str, str, str]:
    """The identity map's key for one accounting entry, with no fallback.

    The exact key for every entry: a sentinel fallback between this key and
    the path-keyed one would silently attribute a refused entry through a
    neighbour that shares its path.
    """
    return (
        str(getattr(entry, "source_root_key", "") or ""),
        str(getattr(entry, "conversation_key", "") or ""),
        str(getattr(entry, "source_path", "") or ""),
    )


def _codex_identity_map(
    cache_conn: sqlite3.Connection,
    accounting_entries: "Iterable[object]",
    inventory: "CodexThreadMetadataInventory | None" = None,
) -> dict[tuple[str, str, str], dict[str, object]]:
    """Decide project attribution per accounting identity (§4.4).

    The decision order is the qualified reader's, so the map, the counter and
    the reader agree on every rooted entry. First the reader's two refusals,
    which precede any metadata: an empty ``conversation_key``, whatever its
    path's alias winner holds, and a nonempty key with neither a thread row nor
    an alias winner. A refused item carries ``None`` for both fields; no
    resolver is called and the predicate is not consulted.

    Every other entry is classified through ``codex_metadata_is_malformed``
    with its direct row and its path's inherited winner, and a malformed one
    carries ``None`` for both fields too. Otherwise the entry is attributed
    exactly as the qualified reader would attribute it: the merged fields
    ``cwd = direct.cwd or inherited.cwd`` and ``git_json = direct.git_json or
    inherited.git_json``, with the same ``inherited`` operand the decision
    used. An alias-only identity therefore attributes through the inventory's
    ordering-only winner rather than through the path map's native-id
    inheritance, so an unrelated malformed row can never relabel or remove a
    healthy project row.

    The reader's first refusal, an empty ``source_root_key``, is not mirrored
    here: the rooted loader raises for such a row before any entry reaches this
    map (§4.6 rule 3).
    """
    from _cctally_cache import _codex_conversation_project_attribution

    if inventory is None:
        inventory = load_codex_thread_metadata_inventory(cache_conn)
    decided: dict[tuple[str, str, str], dict[str, object]] = {}
    for entry in accounting_entries:
        identity = _codex_accounting_identity(entry)
        if identity in decided:
            continue
        root_key, conversation_key, source_path = identity
        direct = inventory.direct_by_conversation.get((root_key, conversation_key))
        inherited = inventory.inherited_by_path.get((root_key, source_path))
        refused = not conversation_key or (direct is None and inherited is None)
        if refused or codex_metadata_is_malformed(
            direct if conversation_key else None, inherited,
        ):
            decided[identity] = {"project_key": None, "project_label": None}
            continue
        cwd = (direct.cwd if direct is not None else None) or (
            inherited.cwd if inherited is not None else None)
        git_json = (direct.git_json if direct is not None else None) or (
            inherited.git_json if inherited is not None else None)
        # #888 S2 (V3): one observing memo per valid resolution, so the
        # partial generation's spellings join the #1059 sweep while each
        # resolution keeps its own alias memo (#972 §5.8).
        project_key, project_label = _codex_conversation_project_attribution(
            root_key, cwd, git_json,
            resolver_memo=_lib_snapshot_cache.observing_project_memo())
        decided[identity] = {
            "project_key": project_key, "project_label": project_label,
        }
    return decided


def codex_unattributed_paths(
    accounting_entries: "Iterable[object]",
    by_accounting_identity: "Mapping[tuple[str, str, str], Mapping[str, object]]",
) -> "frozenset[tuple[str, str]]":
    """The ``(root, path)`` set whose session rows must publish NULL projects.

    Computed per caller from the entries that built THAT session view — the
    parent over every fallback entry, each account child over its own
    partition — so a child whose entries carry no unattributed identity on a
    shared path keeps that path's session project while a child whose entries
    do receives NULL. A session row's single project field cannot represent a
    mixed path.
    """
    unattributed: set[tuple[str, str]] = set()
    for entry in accounting_entries:
        identity = _codex_accounting_identity(entry)
        item = by_accounting_identity.get(identity)
        if item is None or not item.get("project_key"):
            unattributed.add((identity[0], identity[2]))
    return frozenset(unattributed)


def _codex_read_task_titles(
    root_path: "str | pathlib.Path", native_ids: "Iterable[str]",
) -> dict[str, str]:
    """Task names for ``native_ids`` from one provider root's
    ``state_5.sqlite`` (``threads.title``, cleaned for display); an absent or
    unreadable state file names nothing."""
    ids = tuple(sorted({str(item) for item in native_ids if item}))
    found: dict[str, str] = {}
    if not ids or not root_path:
        return found
    state_path = pathlib.Path(root_path) / "state_5.sqlite"
    if not state_path.is_file():
        return found
    state_conn: sqlite3.Connection | None = None
    try:
        state_conn = sqlite3.connect(
            f"{state_path.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=0.05,
        )
        for offset in range(0, len(ids), 500):
            batch = ids[offset:offset + 500]
            placeholders = ",".join("?" for _ in batch)
            for thread_id, title in state_conn.execute(
                f"SELECT id, title FROM threads WHERE id IN ({placeholders})",
                batch,
            ):
                clean_title = _codex_display_title(
                    str(title) if title is not None else None
                )
                if clean_title:
                    found[str(thread_id)] = clean_title
    except (OSError, sqlite3.Error):
        # The names read before the fault stand, as they always have.
        pass
    finally:
        if state_conn is not None:
            state_conn.close()
    return found


#: Server-private ``clock_data`` key of a projected generation: each
#: published Codex session row's ``(resource key, provider root path, native
#: thread id)``, so its task name is re-read before installation (#862 §7.3).
_CODEX_SESSION_TITLES_KEY = "codex_session_titles"


class _CodexTaskTitles:
    """Task names read on demand for the session rows a build publishes
    (#862 §7.3), keyed ``(provider root, native id)``, and the identity of
    every row that asked, for the re-read before installation."""

    def __init__(self) -> None:
        self._found: dict[tuple[str, str], "str | None"] = {}
        self.identities: dict[str, tuple[str, str]] = {}

    def prefetch(self, keys: "Iterable[tuple[str, str]]") -> None:
        wanted: dict[str, set[str]] = {}
        for root_path, native_id in keys:
            if (root_path, native_id) in self._found:
                continue
            if root_path and native_id:
                wanted.setdefault(root_path, set()).add(native_id)
            else:
                self._found[(root_path, native_id)] = None
        for root_path, native_ids in sorted(wanted.items()):
            names = _codex_read_task_titles(root_path, native_ids)
            for native_id in native_ids:
                self._found[(root_path, native_id)] = names.get(native_id)

    def get(self, root_path: str, native_id: str) -> "str | None":
        self.prefetch(((root_path, native_id),))
        return self._found.get((root_path, native_id))


class _TitledCodexMetadata(Mapping):
    """The read-only conversation-metadata path map of a projected build:
    its items carry no task name, and ``task_titles`` reads the names of the
    rows a session wire publishes. It keeps the capture's one session-row
    lookup (``session_lookup``, #862 §1 F3.3), shared by every session wire
    the build assembles."""

    def __init__(self, metadata: Mapping, task_titles: _CodexTaskTitles):
        self._metadata = metadata
        self.task_titles = task_titles
        self._session_lookup: "_CodexSessionMetadataLookup | None" = None

    def session_lookup(self) -> "_CodexSessionMetadataLookup":
        if self._session_lookup is None:
            # The map itself, not this holder of the lookup (#1104).
            self._session_lookup = _CodexSessionMetadataLookup(self._metadata)
        return self._session_lookup

    def __getitem__(self, key):
        return self._metadata[key]

    def __iter__(self):
        return iter(self._metadata)

    def __len__(self) -> int:
        return len(self._metadata)


@_owner_cache_section
def refresh_codex_session_titles(
    state: SourceDashboardState,
) -> SourceDashboardState:
    """Re-read the task names of a projected generation's published session
    rows before it is installed (#862 §7.3), so a task renamed after the
    build, which no feed change reports, is the label the installed bundle
    carries. Any other generation is returned unchanged."""
    clock = state.clock_data if isinstance(state.clock_data, Mapping) else {}
    identities = clock.get(_CODEX_SESSION_TITLES_KEY)
    if state.source != "codex" or not identities:
        return state
    titles = _CodexTaskTitles()
    titles.prefetch((root_path, native_id)
                    for _key, root_path, native_id in identities)
    labels = {
        key: title for key, root_path, native_id in identities
        if (title := _codex_display_title(titles.get(root_path, native_id)))
    }
    if labels == dict(state.private_session_labels or {}):
        return state
    return replace(state, private_session_labels=labels)


def _codex_conversation_metadata(
    cache_conn: sqlite3.Connection,
    *,
    accounting_entries: "Iterable[object]" = (),
    build_identity_map: bool = False,
    inventory: "CodexThreadMetadataInventory | None" = None,
    read_titles: bool = True,
    scope: "tuple[Sequence[str], Sequence[str]] | None" = None,
    identity_map: "Mapping[tuple[str, str, str], Mapping[str, object]] | None" = None,
) -> _CodexConversationMetadataRead:
    """Read task short names and cached project metadata by rooted rollout.

    ``state_5.sqlite.threads.title`` is Codex's persisted user-facing task name.
    Conversation rollup titles are derived from prompt text and therefore must
    never be substituted for that name on the dashboard. Project attribution
    is derived from the compact thread ``cwd``/``git_json`` retained in
    ``cache.db`` so non-conversation panels never open ``conversations.db``.
    ``read_titles=False`` (a projected build, #862 §7.3) reads no task name:
    the session wire reads the names of the rows it publishes instead.

    ``scope`` (a projected build, #862 T10 item 2) names the thread and
    file-alias rows ``codex_metadata_scope`` found to decide the published
    rows' entries, so the read grows with the published rows rather than
    with every thread and alias the cache retains; ``identity_map`` is that
    build's per-accounting-identity map, decided from ``codex_metadata_class``
    instead of the whole-table inventory.
    """
    metadata: dict[tuple[str, str], dict[str, object]] = {}
    try:
        scoped = (None if scope is None
                  else _codex_scoped_metadata_rows(cache_conn, scope))
        core_rows = (scoped[0] if scoped is not None else tuple(
            cache_conn.execute(_CODEX_CONVERSATION_METADATA_CORE_SQL)))
        from _cctally_cache import _codex_conversation_project_attribution

        def _attribution(root_key, cwd_blob, git_json_blob):
            # #845 §4.1. The two columns arrive as BLOBs; a thread whose
            # resolver path reaches an undecodable field carries no attribution
            # at all rather than the `(unassigned)` its decoded `None` fields
            # would otherwise produce.
            decoded = decode_codex_project_metadata(cwd_blob, git_json_blob)
            if codex_metadata_is_malformed(decoded, None):
                return (None, None)
            return _codex_conversation_project_attribution(
                root_key, decoded.cwd, decoded.git_json)

        rows = tuple(
            (
                root_key, source_path, native_thread_id, accounting_session_id,
                *_attribution(root_key, cwd_blob, git_json_blob),
                first_seen_at,
            )
            for (
                root_key, source_path, native_thread_id, accounting_session_id,
                cwd_blob, git_json_blob, first_seen_at, _last_seen_at,
            ) in core_rows
        )
        file_aliases = (scoped[1] if scoped is not None else tuple(
            cache_conn.execute(_CODEX_FILE_ALIAS_SQL)))
        native_ids = tuple(sorted({
            str(native_thread_id) for _, _, native_thread_id, *_ in rows
            if isinstance(native_thread_id, str) and native_thread_id
        } | {
            str(native_thread_id) for _, _, native_thread_id, *_ in file_aliases
            if isinstance(native_thread_id, str) and native_thread_id
        }))
        provider_roots = {
            str(root_key): pathlib.Path(root_path)
            for root_key, root_path in cache_conn.execute(
                "SELECT source_root_key, canonical_root_path FROM codex_source_roots "
                "ORDER BY source_root_key"
            )
            if isinstance(root_key, str) and root_key
            and isinstance(root_path, str) and root_path
        }
        # #862 §7.3: keyed ``(root_key, native_id)``. Each root's task names
        # come from that root's own ``state_5.sqlite``; one map keyed by the
        # bare native id gave two roots sharing an id the last root's title.
        short_names: dict[tuple[str, str], str] = {}
        for title_root_key, provider_root in (
                provider_roots.items() if read_titles else ()):
            for thread_id, clean_title in _codex_read_task_titles(
                    provider_root, native_ids).items():
                short_names[(title_root_key, thread_id)] = clean_title

        metadata_by_native: dict[tuple[str, str], dict[str, object]] = {}
        for (
            root_key, source_path, native_thread_id, accounting_session_id,
            project_key, project_label, started_at,
        ) in rows:
            identity = (str(root_key or ""), str(source_path or ""))
            if not all(identity) or identity in metadata:
                continue
            item = {
                "title": short_names.get(
                    (identity[0], str(native_thread_id or ""))),
                "native_thread_id": native_thread_id,
                "accounting_session_id": accounting_session_id,
                "root_path": str(provider_roots.get(identity[0]) or ""),
                "project_key": project_key,
                "project_label": project_label,
                "started_at": started_at,
            }
            metadata[identity] = item
            native_identity = (identity[0], str(native_thread_id or ""))
            existing = metadata_by_native.get(native_identity)
            if existing is None or (not existing.get("project_key") and project_key):
                metadata_by_native[native_identity] = item

        # A child rollout can be accounting-complete while its own historical
        # conversation-thread row is absent (for example, a file first cached
        # before conversation normalization was introduced). The cursor still
        # persists the rooted native thread id. Inherit only presentation
        # metadata from that rooted task; the child's accounting path and
        # session id remain its own identity and totals are never merged.
        for (
            root_key, source_path, native_thread_id, accounting_session_id,
            started_at,
        ) in file_aliases:
            identity = (str(root_key or ""), str(source_path or ""))
            if not all(identity) or identity in metadata:
                continue
            native_identity = (identity[0], str(native_thread_id or ""))
            inherited = metadata_by_native.get(native_identity)
            metadata[identity] = {
                "title": short_names.get(native_identity) or (inherited or {}).get("title"),
                "native_thread_id": native_thread_id,
                "accounting_session_id": accounting_session_id,
                "root_path": str(provider_roots.get(identity[0]) or ""),
                "project_key": (inherited or {}).get("project_key"),
                "project_label": (inherited or {}).get("project_label"),
                "started_at": started_at or (inherited or {}).get("started_at"),
            }
    except sqlite3.Error as exc:
        return _CodexConversationMetadataRead(
            {}, {}, without_tracebacks(exc))
    by_identity: dict[tuple[str, str, str], dict[str, object]] = {}
    if build_identity_map and identity_map is not None:
        by_identity = {key: dict(value) for key, value in identity_map.items()}
    elif build_identity_map:
        try:
            by_identity = _codex_identity_map(
                cache_conn, accounting_entries, inventory)
        except sqlite3.Error as exc:
            return _CodexConversationMetadataRead(
                {}, {}, without_tracebacks(exc))
    return _CodexConversationMetadataRead(metadata, by_identity, None)


class _CodexSessionMetadataLookup:
    """One path map's session-row lookup (#862 §1 F3.3, D-TC3 Q3/Q6).

    A row resolves to its own ``(root, path)`` entry, else to the FIRST
    entry in the map's order that names its session as a native id or an
    accounting session, or names its path, and that lies under the row's
    root (its key or its root path) when the row has one. That rule used to
    be a linear search of the whole map for every row that missed, run
    twice per row (title prefetch and wire assembly) on every changed Codex
    version. Here the map is indexed once, at the first miss, by session
    spelling and by path, each index in the map's order, so a miss reads
    only its own candidates and the first eligible one by map position is
    the one the search found."""

    __slots__ = ("_metadata", "_by_session", "_by_path")

    def __init__(self, metadata: "Mapping[tuple[str, str], Mapping[str, object]]"):
        self._metadata = metadata
        self._by_session: "dict[str, list[tuple]] | None" = None
        self._by_path: "dict[object, list[tuple]] | None" = None

    def _index(self) -> None:
        by_session: "dict[str, list[tuple]]" = {}
        by_path: "dict[object, list[tuple]]" = {}
        for position, ((root_key, source_path), value) in enumerate(
                self._metadata.items()):
            candidate = (position, root_key,
                         str(value.get("root_path") or ""), value)
            native = str(value.get("native_thread_id") or "")
            accounting = str(value.get("accounting_session_id") or "")
            by_session.setdefault(native, []).append(candidate)
            if accounting != native:
                by_session.setdefault(accounting, []).append(candidate)
            by_path.setdefault(source_path, []).append(candidate)
        self._by_session, self._by_path = by_session, by_path

    def get(self, row: Any) -> "Mapping[str, object] | None":
        found = self._metadata.get(
            (str(row.codex_root or ""), str(row.session_id_path)))
        if found is not None:
            return found
        if self._by_session is None:
            self._index()
        root = str(row.codex_root) if row.codex_root else ""
        best: "tuple | None" = None
        for candidates in (
                self._by_session.get(str(row.session_id or ""), ()),
                self._by_path.get(str(row.session_id_path), ())):
            for position, root_key, root_path, value in candidates:
                if best is not None and position >= best[0]:
                    break
                if not root or root in (root_key, root_path):
                    best = (position, value)
                    break
        return None if best is None else best[1]


def _codex_session_metadata_lookup(
    metadata: "Mapping[tuple[str, str], Mapping[str, object]]",
) -> _CodexSessionMetadataLookup:
    """The capture's lookup when the map carries one, else a new one."""
    shared = getattr(metadata, "session_lookup", None)
    if callable(shared):
        return shared()
    return _CodexSessionMetadataLookup(metadata)


def _session_row_metadata(
    row: Any, metadata: "Mapping[tuple[str, str], Mapping[str, object]] | None",
) -> "Mapping[str, object] | None":
    """One session row's path-map entry: its own ``(root, path)``, else the
    entry naming its session, accounting session or path under its root
    (``_CodexSessionMetadataLookup``)."""
    if metadata is None:
        return None
    return _codex_session_metadata_lookup(metadata).get(row)


def _codex_row_title_identity(
    row_metadata: "Mapping[str, object] | None",
) -> tuple[str, str]:
    """The ``(provider root path, native thread id)`` naming a row's task."""
    if not row_metadata:
        return ("", "")
    return (str(row_metadata.get("root_path") or ""),
            str(row_metadata.get("native_thread_id") or ""))


def _session_wire(
    view: Any,
    *,
    metadata: Mapping[tuple[str, str], Mapping[str, object]] | None = None,
    private_labels: dict[str, str] | None = None,
    unattributed_paths: "frozenset[tuple[str, str]]" = frozenset(),
) -> dict[str, object]:
    """Fold one session view; ``unattributed_paths`` nulls a row's project.

    #845 §4.4: a row's project fields are NULL exactly when its
    ``(source_root_key, source_path)`` is in that set, because the row's single
    project field cannot represent a path that hosts one healthy and one
    malformed conversation. Otherwise they come from the path map as they do
    today, so a healthy path's session row is unchanged in the partial
    generation. Titles and ``started_at`` always come from the path map.
    """
    rows = []
    task_titles = getattr(metadata, "task_titles", None)
    # #862 §1 F3.3: each row resolves once, for the title prefetch and the
    # wire alike, through the capture's one lookup.
    lookup = (None if metadata is None
              else _codex_session_metadata_lookup(metadata))
    resolved = [None if lookup is None else lookup.get(row)
                for row in view.rows]
    if task_titles is not None:
        task_titles.prefetch(
            _codex_row_title_identity(row_metadata)
            for row_metadata in resolved)
    for row, row_metadata in zip(view.rows, resolved):
        # The Codex session aggregator intentionally splits equal relative
        # session paths from distinct $CODEX_HOME roots.  The opaque detail
        # key must use that same grouping identity or two visible rows route
        # to one another's detail payload.
        root_identity = (
            identity_path(row.codex_root) if row.codex_root else "single-root"
        )
        if task_titles is not None and row_metadata is not None:
            title_identity = _codex_row_title_identity(row_metadata)
            row_metadata = {
                **row_metadata, "title": task_titles.get(*title_identity)}
            if all(title_identity):
                task_titles.identities[dashboard_resource_key(
                    "session", "codex", root_identity, row.session_id_path,
                )] = title_identity
        title = _codex_display_title(
            str(row_metadata.get("title"))
            if row_metadata and row_metadata.get("title") is not None
            else None
        )
        unattributed = (
            str(row.codex_root or ""), str(row.session_id_path),
        ) in unattributed_paths
        project = (
            ""
            if unattributed
            else str(row_metadata.get("project_label") or "").strip()
            if row_metadata else ""
        )
        started_at = row_metadata.get("started_at") if row_metadata else None
        duration_min = None
        if isinstance(started_at, str):
            try:
                started_dt = dt.datetime.fromisoformat(started_at.replace("Z", "+00:00"))
                duration_min = max(0, round((row.last_activity.astimezone(UTC) - started_dt.astimezone(UTC)).total_seconds() / 60))
            except (TypeError, ValueError):
                started_at = None
        key = dashboard_resource_key(
            "session", "codex", root_identity, row.session_id_path,
        )
        if title and private_labels is not None:
            private_labels[key] = title
        rows.append({
            "key": key,
            "source": "codex",
            "project": project or None,
            "project_key": (
                None if unattributed
                else row_metadata.get("project_key") if row_metadata else None
            ),
            "started_at": started_at,
            "duration_min": duration_min,
            "last_activity": row.last_activity.astimezone(UTC).isoformat(),
            "cost_usd": row.cost_usd,
            "input_tokens": row.input_tokens,
            "cached_input_tokens": row.cached_input_tokens,
            "output_tokens": row.output_tokens,
            "reasoning_output_tokens": row.reasoning_output_tokens,
            "total_tokens": row.total_tokens,
            "models": tuple(row.models),
            "model_breakdowns": tuple(
                dict(item) for item in getattr(row, "model_breakdowns", ())
            ),
        })
    return {
        "rows": tuple(rows),
        "total_sessions": view.total_sessions,
        "total_cost_usd": view.total_cost_usd,
        "total_tokens": view.total_tokens,
    }


@dataclass(frozen=True)
class _CodexFiveHourWindow:
    """One listed Codex 5-hour window, spoken for by its elected limit (#1074).

    ``pool`` is ``None`` when an account-level limit speaks for the window;
    ``model_pools`` holds the other pools that share it, one percentage each.
    """

    root_key: str
    account_key: str
    start_at: dt.datetime
    resets_at: dt.datetime
    key: str
    resets_at_raw: str
    window_minutes: int
    current_percent: float | None
    pool: str | None
    model_pools: tuple[tuple[str, float | None], ...]
    superseded: bool = False

    def holds(self, pool: str | None) -> bool:
        return pool == self.pool or any(
            pool == name for name, _percent in self.model_pools)


def _codex_window_instant(raw: object) -> dt.datetime | None:
    try:
        value = dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return None if value.tzinfo is None else value.astimezone(UTC)


def _codex_eligible_five_hour_percents(
    observations: Iterable[object], now_utc: dt.datetime,
) -> dict[tuple[str, str, str, str, dt.datetime],
          tuple[float, str | None, dt.datetime]]:
    """The last eligible reading of each still-open 5-hour block (#1074).

    Keyed ``(root, limit key, slot, account, canonical reset)``; the value is
    that one reading's percentage, provider label and capture instant, which
    belong together: a later label must not reclassify an earlier reading.
    """
    result: dict = {}
    for history in build_history(
            observation for observation in observations
            if observation.identity.window_minutes == 300):
        # The list retains superseded rows too. Walk the interpreted order
        # once so their stored (possibly future) values cannot leak into
        # an as-of build just because they lost the current-window election.
        for reading in history.observations:
            if reading.captured_at > now_utc:
                break
            if reading.canonical_resets_at <= now_utc:
                continue
            identity = reading.identity
            result[(
                identity.source_root_key, identity.logical_limit_key,
                identity.observed_slot, identity.account_key,
                reading.canonical_resets_at.astimezone(UTC),
            )] = (float(reading.used_percent), identity.limit_name,
                  reading.captured_at)
    return result


def _codex_five_hour_windows(
    stats_conn: sqlite3.Connection,
    *,
    cycle: CodexCycleBoundary,
    now_utc: dt.datetime,
    account_key: str | None = None,
    decorated: bool = False,
    observations: Iterable[object] = (),
) -> tuple[_CodexFiveHourWindow, ...]:
    """The cycle's 5-hour windows, newest first, one per shared interval.

    #1074. Several limits can hold one physical window: the account's, and a
    separate model pool such as GPT-5.3-Codex-Spark. Every member of a window
    is read before `codex_five_hour_election_key` elects the one that speaks
    for it, because two members can share one opaque key and differ only in
    label or account. The elected member supplies the key, the percentage and
    the account together.

    A window still open at ``now_utc`` is read as of that clock, through the
    reading the quota summary uses (``observations``, already loaded by the
    build); the stored row holds the last reading whatever its capture time. A
    member first observed later is left out until the clock reaches it.

    The account joins the physical key only under ``decorated``: two accounts
    sharing one window are two windows (never-combine extends to accounts).

    #1108/#1222: the cycle's roots, its bounds, the account and the orphan mark
    all apply AHEAD of the ``LIMIT``, so nothing the list would discard can
    take the cap. A full page may end inside a reset, so the read goes on
    inside that one reset, by keyset, until a page is short: a listed window
    is always complete. `sqlite3.Error` propagates.
    """
    assert_projection_readable(stats_conn)
    cycle_roots = tuple(sorted({str(root) for root in cycle.source_root_keys}))
    if not cycle_roots:
        return ()
    account_clause, account_params = (
        ("", ()) if account_key is None else (
            "AND COALESCE(NULLIF(account_key, ''), ?) = ? ",
            (_lib_accounts.UNATTRIBUTED, account_key)))
    # Whole seconds, never narrower than the instants: `unixepoch` floors, and
    # the exact bound is re-checked below.
    selection = (
        "SELECT source_root_key, logical_limit_key, observed_slot, "
        "account_key, resets_at_utc, nominal_start_at_utc, window_minutes, "
        "limit_name, current_percent, first_observed_at_utc, "
        "last_observed_at_utc "
        "FROM quota_window_blocks WHERE source='codex' AND window_minutes=300 "
        "AND orphaned_at IS NULL "
        f"AND source_root_key IN ({','.join('?' for _ in cycle_roots)}) "
        f"{account_clause}"
        "AND unixepoch(nominal_start_at_utc) < ? "
        "AND unixepoch(resets_at_utc) >= ? ")
    order = (
        "ORDER BY resets_at_utc DESC, source_root_key, logical_limit_key, "
        "observed_slot, account_key LIMIT ?")
    params = (*cycle_roots, *account_params,
              math.ceil(cycle.resets_at.timestamp()),
              math.floor(cycle.start_at.timestamp()))
    page = stats_conn.execute(
        selection + order, (*params, SOURCE_HISTORY_LIMIT)).fetchall()
    rows = list(page)
    while len(page) == SOURCE_HISTORY_LIMIT:
        last = page[-1]
        page = stats_conn.execute(
            selection + "AND resets_at_utc = ? AND (source_root_key, "
            "logical_limit_key, observed_slot, account_key) > (?, ?, ?, ?) "
            + order,
            (*params, last[4], *last[:4], SOURCE_HISTORY_LIMIT)).fetchall()
        rows.extend(page)

    eligible = _codex_eligible_five_hour_percents(observations, now_utc)
    groups: dict[tuple, list[tuple]] = {}
    current: dict[tuple, dt.datetime] = {}
    aliases: dict[tuple, list[tuple]] = {}
    for (
        root_key, limit_key, observed_slot, member_account, resets_at_raw,
        start_raw, window_minutes, limit_name, percent, first_raw, last_raw,
    ) in rows:
        root_key = str(root_key)
        member_account = str(member_account or _lib_accounts.UNATTRIBUTED)
        start_at = _codex_window_instant(start_raw)
        resets_at = _codex_window_instant(resets_at_raw)
        if start_at is None or resets_at is None:
            continue
        if resets_at <= cycle.start_at or start_at >= cycle.resets_at:
            continue
        observed_at = _codex_window_instant(last_raw)
        if resets_at > now_utc:
            first_at = _codex_window_instant(first_raw)
            if first_at is not None and first_at > now_utc:
                continue
            live = eligible.get(
                (root_key, limit_key, observed_slot, member_account, resets_at))
            if live is not None:
                # The build's read is capped and can miss the value's first
                # reading, which the stored row of the same value still names.
                same_value = observed_at is not None and live[0] == percent
                percent, limit_name, live_at = live
                observed_at = min(live_at, observed_at) if same_value else live_at
        key = (root_key, start_at, resets_at, member_account if decorated else None)
        pool = codex_quota_row_pool(limit_key, limit_name)
        member = (
            codex_five_hour_election_key(limit_key, limit_name, percent, observed_at),
            pool, percent, member_account, limit_key, observed_slot, window_minutes,
            resets_at_raw)
        groups.setdefault(key, []).append(member)
        if start_at <= now_utc < resets_at:
            identity = (root_key, member_account, observed_slot, limit_key)
            current[identity] = max(current.get(identity, resets_at), resets_at)
        if pool is not None:
            aliases.setdefault((root_key, member_account, observed_slot, pool),
                               []).append((key, member))

    # Different spellings of one pool can have independently anchored resets.
    # Elect by reading time inside a jitter cluster, preserving the winner's
    # actual block key. Neither account windows nor unrelated pools coalesce.
    for members in aliases.values():
        for cluster in cluster_by_reset_jitter(
                members, reset_key=lambda item: item[0][2].timestamp()):
            if len({member[4] for _, member in cluster}) < 2:
                continue
            winner = min(cluster, key=lambda item: item[1][0])
            for key, member in cluster:
                if member is not winner[1]:
                    groups[key].remove(member)

    windows: list[_CodexFiveHourWindow] = []
    for (root_key, start_at, resets_at, _account), members in groups.items():
        if not members:
            continue
        # Stable, so members tied in the election keep the read order.
        members.sort(key=lambda member: member[0])
        (_rank, pool, percent, member_account, limit_key, observed_slot,
         window_minutes, resets_at_raw) = members[0]
        pools: dict[str, float | None] = {}
        for _rank, name, pool_percent, *_rest in members:
            if name is not None and name != pool:
                pools.setdefault(name, pool_percent)
        windows.append(_CodexFiveHourWindow(
            root_key=root_key, account_key=member_account,
            start_at=start_at, resets_at=resets_at,
            key=dashboard_resource_key(
                "block", "codex", root_key, limit_key, observed_slot,
                window_minutes, resets_at_raw),
            resets_at_raw=resets_at_raw, window_minutes=window_minutes,
            current_percent=percent, pool=pool,
            model_pools=tuple(sorted(pools.items())),
            superseded=(current.get(
                (root_key, member_account, observed_slot, limit_key), resets_at)
                > resets_at and resets_at > now_utc)))
    return tuple(windows)


def _own_codex_window_entries(
    windows: Sequence[_CodexFiveHourWindow], entries: Iterable[object],
) -> dict[str, list]:
    """Give every entry to at most one of one root's windows (#1074).

    Overlapping windows used to count the same spend once each. An entry goes
    to a window of its own limit first (its model's pool, or the account's for
    an ordinary model), then to an account-level window, then to any other
    listed window, so nothing inside a listed interval is lost.

    Inside a pass a window stops owning where the next one starts, and
    `partition_entries_by_owner` decides over those ends. Codex can reset a
    limit early while the stored window keeps its original end; the window
    that started later is the one in force. All of them last equally long, so
    no instant between two windows is left out.
    """
    owned: dict[str, list] = {window.key: [] for window in windows}

    def assign(values, candidates):
        ordered = sorted(
            candidates, key=lambda window: (window.start_at, window.key))
        following = [window.start_at for window in ordered[1:]]
        taken, left = partition_entries_by_owner(values, [
            OwnedWindow(
                key=window.key, start=window.start_at,
                reset=min((window.resets_at, *following[index:index + 1])))
            for index, window in enumerate(ordered)])
        for key, values in taken.items():
            owned[key].extend(values)
        return left

    by_model: dict[object, list] = {}
    for entry in entries:
        by_model.setdefault(getattr(entry, "model", None), []).append(entry)
    left: list = []
    for model, values in by_model.items():
        pool = codex_model_scoped_quota_pool(model)
        left.extend(assign(
            values, [window for window in windows if window.holds(pool)]))
    left = assign(left, [window for window in windows if window.pool is None])
    assign(left, windows)
    return owned


def _quota_wire(
    stats_conn: sqlite3.Connection,
    *,
    accounting_entries: Iterable[object] = (),
    cycle: CodexCycleBoundary | None = None,
    now_utc: dt.datetime | None = None,
    display_tz_name: str | None = None,
    account_key: str | None = None,
    decorated: bool = False,
    observations: Iterable[object] = (),
    windows: "tuple[_CodexFiveHourWindow, ...] | None" = None,
    claimed: Iterable[_CodexFiveHourWindow] = (),
) -> tuple[dict[str, object], ...]:
    """Build current-cycle Codex 5-hour activity rows from durable windows.

    The durable projection supplies the truthful native block boundaries. Cost,
    tokens, and model splits come from root-qualified accounting inside each
    half-open 300-minute interval. Weekly quota summaries are deliberately not
    activity blocks and never enter this wire.

    #1074: `_codex_five_hour_windows` elects the one limit that speaks for each
    window, and `_own_codex_window_entries` files each entry under one row, so
    the rows' costs add up to the real spend. A window stays listed when any
    supplied activity on its root falls inside it, even if it owns none of it.
    ``windows`` hands over a read the caller already made.

    #416 spec §5.2 (review F9): blocks were filtered by `source_root_key` and
    time ONLY, against a single `cycle` that is `cycles_all[0]` — the FIRST
    account's. Two accounts sharing one physical root therefore saw each other's
    5h blocks. `account_key` scopes both the durable block row and the
    accounting inside it to the block identity's account; `None` keeps the
    merged read. `decorated` (R8) serializes the block's own account so the
    client can label it; below two REAL accounts no key is added at all and
    ownership is by root alone, over every entry whatever its account.

    The decorated merged read (``account_key`` is `None`) prices a window from
    its own account's entries only. ``claimed`` are the windows the account
    children already publish: they are not listed again, and the entries inside
    them are counted there, not here.

    The account predicate here is STRICT and deliberately diverges from
    `_codex_five_hour_rows`, which widens the same table (#416 closeout F2).
    Both reads are selection reads, but the rule turns on the stamping
    mechanism, not on the verb: `_codex_five_hour_rows` asks "is this block
    inside the focused CYCLE" — a different physical-window group than the
    weekly key it is scoped by, so a still-`unattributed` 5h block genuinely
    belongs and must be admitted. This is a LISTING of the block rows
    themselves, keyed by the very column it filters, so widening would render
    one unattributed block twice, once under each real account.
    """
    if cycle is None or now_utc is None:
        return ()
    if windows is None:
        try:
            windows = _codex_five_hour_windows(
                stats_conn, cycle=cycle, now_utc=now_utc,
                account_key=account_key, decorated=decorated,
                observations=observations)
        except sqlite3.Error:
            _note_codex_read_failure("blocks", account_key)
            return ()
    by_account = decorated and account_key is None
    claimed_spans: dict[tuple[str, str], list[OwnedWindow]] = {}
    for window in claimed:
        claimed_spans.setdefault(
            (window.root_key, window.account_key), []).append(OwnedWindow(
                key=window.key, start=window.start_at, reset=window.resets_at))
    scopes: dict[tuple[str, str | None], list[_CodexFiveHourWindow]] = {}
    for window in windows:
        if any((window.start_at, window.resets_at) == (span.start, span.reset)
               for span in claimed_spans.get(
                   (window.root_key, window.account_key), ())):
            continue
        scopes.setdefault((
            window.root_key, window.account_key if by_account else None,
        ), []).append(window)
    by_root: dict[str, list] = {}
    for entry in accounting_entries:
        by_root.setdefault(
            str(getattr(entry, "source_root_key", "")), []).append(entry)
    activity = {
        root_key: sorted(entry.timestamp for entry in by_root.get(root_key, ()))
        for root_key in {root_key for root_key, _account in scopes}}
    owned: dict[tuple[str, str | None, str], list] = {}
    for (root_key, scope_account), scope_windows in scopes.items():
        values = by_root.get(root_key, ())
        if scope_account is not None:
            _counted, values = partition_entries_by_owner(
                (entry for entry in values
                 if str(getattr(entry, "account_key", None)
                        or _lib_accounts.UNATTRIBUTED) == scope_account),
                claimed_spans.get((root_key, scope_account), ()))
        for key, entries in _own_codex_window_entries(
                scope_windows, values).items():
            owned[(root_key, scope_account, key)] = entries
    display_tz = ZoneInfo(display_tz_name) if display_tz_name else None
    c = sys.modules["cctally"]
    wired: list[dict[str, object]] = []
    for window in windows:
        block_entries = owned.get((
            window.root_key, window.account_key if by_account else None,
            window.key))
        if block_entries is None:
            continue
        instants = activity[window.root_key]
        if (bisect.bisect_left(instants, window.start_at)
                == bisect.bisect_left(instants, window.resets_at)):
            continue
        by_model: dict[str, dict[str, object]] = {}
        for entry in block_entries:
            model = str(getattr(entry, "model", "") or "unknown")
            aggregate = by_model.setdefault(model, {
                "modelName": model,
                "inputTokens": 0,
                "cachedInputTokens": 0,
                "outputTokens": 0,
                "reasoningOutputTokens": 0,
                "totalTokens": 0,
                "costParts": [],
            })
            aggregate["inputTokens"] += int(getattr(entry, "input_tokens", 0))
            aggregate["cachedInputTokens"] += int(getattr(entry, "cached_input_tokens", 0))
            aggregate["outputTokens"] += int(getattr(entry, "output_tokens", 0))
            aggregate["reasoningOutputTokens"] += int(getattr(entry, "reasoning_output_tokens", 0))
            aggregate["totalTokens"] += int(getattr(entry, "total_tokens", 0))
            aggregate["costParts"].append(
                _lib_exact_sum.carried_float(getattr(entry, "cost_usd", 0.0)))
        breakdowns: list[dict[str, object]] = []
        for aggregate in by_model.values():
            cost = stable_sum(aggregate.pop("costParts"))
            breakdowns.append({**aggregate, "cost": cost})
        breakdowns.sort(key=lambda row: (-float(row["cost"]), str(row["modelName"])))
        cost_usd = stable_sum(float(row["cost"]) for row in breakdowns)
        wired.append({
            "key": window.key,
            "source": "codex",
            # R8: snake_case to match the sibling `quota.history[].account_key`
            # rows in this same subtree (#341 Task 4), NOT the camelCase
            # `accounts[].accountKey` hero-card surface.
            **({"account_key": window.account_key} if decorated else {}),
            "label": c.format_display_dt(
                window.start_at, display_tz, fmt="%H:%M %b %d", suffix=True,
            ),
            "window_minutes": window.window_minutes,
            "start_at": window.start_at.isoformat(),
            "end_at": window.resets_at.isoformat(),
            "resets_at": window.resets_at_raw,
            "current_percent": window.current_percent,
            **({"model_scoped": True, "model_pool": window.pool}
               if window.pool is not None else {}),
            **({"model_pools": tuple(
                {"model_pool": pool, "current_percent": percent}
                for pool, percent in window.model_pools)}
               if window.model_pools else {}),
            "orphaned": False,
            **({"superseded": True} if window.superseded else {}),
            "is_active": not window.superseded and window.start_at <= now_utc < window.resets_at,
            "cost_usd": cost_usd,
            "model_breakdowns": tuple(breakdowns),
        })
    return tuple(wired)


def _budget_wire(
    stats_conn: sqlite3.Connection, *, decorated: bool = False,
) -> tuple[dict[str, object], ...]:
    try:
        rows = stats_conn.execute(
            "SELECT period_start_at, period, threshold, budget_usd, spent_usd, "
            "consumption_pct, account_key FROM budget_milestones WHERE vendor='codex' "
            "ORDER BY period_start_at DESC, threshold DESC LIMIT ?",
            (SOURCE_HISTORY_LIMIT,),
        ).fetchall()
    except sqlite3.Error:
        return ()
    return tuple({
        "period_start_at": period_start_at,
        "period": period,
        "threshold": threshold,
        "budget_usd": budget_usd,
        "spent_usd": spent_usd,
        "consumption_pct": consumption_pct,
        # R8 (#416 §5.5): the per-account ladder needs the key to scope a child;
        # below two REAL accounts nothing is added.
        **({"account_key": str(account_key or _CODEX_VENDOR_WIDE_ACCOUNT)}
           if decorated else {}),
    } for period_start_at, period, threshold, budget_usd, spent_usd,
        consumption_pct, account_key in rows)


def _projected_budget_wire(
    stats_conn: sqlite3.Connection, *, decorated: bool = False,
) -> tuple[dict[str, object], ...]:
    try:
        rows = stats_conn.execute(
            "SELECT period, threshold, projected_value, denominator, crossed_at_utc, "
            "alerted_at, account_key "
            "FROM projected_milestones WHERE metric='codex_budget_usd' "
            "ORDER BY crossed_at_utc DESC, threshold DESC LIMIT ?",
            (SOURCE_HISTORY_LIMIT,),
        ).fetchall()
    except sqlite3.Error:
        return ()
    return tuple({
        "period": period,
        "threshold": threshold,
        "projected_value": projected_value,
        "denominator": denominator,
        "crossed_at": crossed_at,
        "alerted_at": alerted_at,
        **({"account_key": str(account_key or _CODEX_VENDOR_WIDE_ACCOUNT)}
           if decorated else {}),
    } for period, threshold, projected_value, denominator, crossed_at, alerted_at,
        account_key in rows)


def _configured_codex_budget_status(
    context: DashboardReadContext,
    entries: Iterable[object],
    *,
    cost_events: tuple[tuple[dt.datetime, float], ...] | None = None,
    account_key: str | None = None,
) -> dict[str, object] | None:
    """Compute the live configured Codex budget from the coordinated entries.

    Durable milestone rows are alert history, not the current budget status.
    This reuses the CLI's calendar-window and ``BudgetInputs``/status kernels
    while deliberately keeping the accounting read on the caller-owned cache
    snapshot.

    ``account_key`` (#416 §5.5) scopes the status to ONE account: the target is
    that account's own configured budget from ``budget.codex.accounts`` — never a
    share of the vendor amount, which would be an invented number. An account
    with no configured budget therefore has no budget status at all (``None``),
    exactly as an unconfigured vendor does; the merged vendor status stays on the
    parent. ``None`` keeps the merged behaviour and is byte-stable.

    #556 S5 §3.5: a VENDOR-WIDE read of a PER-ACCOUNT-ONLY configuration is the
    same "nothing to compute against" state. ``_validate_codex_budget_block``
    accepts a Codex block with no ``amount_usd`` when a non-empty ``accounts``
    map is present (``bin/_cctally_core.py:1350``), and this function used to
    call ``float(amount_usd)`` on that ``None`` with no exception boundary
    anywhere between here and ``_tui_build_source_bundle``'s
    ``source_build_failed`` handler — so one valid configuration destroyed the
    entire Codex provider's data.
    """
    config = context.codex_budget
    if config is None:
        return None
    amount_usd = config.get("amount_usd")
    if account_key is not None:
        per_account = config.get("accounts")
        if not isinstance(per_account, Mapping) or account_key not in per_account:
            return None
        amount_usd = per_account[account_key]
    if amount_usd is None:
        return None
    c = sys.modules["cctally"]
    period, start_at, end_at = _configured_codex_budget_window(context)

    resolved_events = cost_events if cost_events is not None else _codex_budget_cost_events(
        context, entries,
    )

    def _sum_cost(start: dt.datetime, end: dt.datetime) -> float:
        # stable_sum, not sum: this feeds the byte-compared budget wire, and
        # the built-in sum() switched to Neumaier compensated summation for
        # floats in CPython 3.12, so 3.11 renders a different figure.
        return stable_sum(
            cost for timestamp, cost in resolved_events if start <= timestamp < end
        )

    recent_start = max(start_at, context.now_utc - dt.timedelta(hours=24))
    # #556 S5 §3.1/§3.3: ONE producer of the wire status, shared with Claude.
    return c.budget_status_payload(
        period=period,
        window_start_at=start_at,
        window_end_at=end_at,
        target_usd=amount_usd,
        spent_usd=_sum_cost(start_at, context.now_utc),
        recent_24h_usd=_sum_cost(recent_start, context.now_utc),
        now=context.now_utc,
        alert_thresholds=config["alert_thresholds"],
    )


def _codex_budget_status_domain(
    context: DashboardReadContext,
    entries: Iterable[object],
    *,
    cost_events: tuple[tuple[dt.datetime, float], ...] | None = None,
    account_key: str | None = None,
) -> dict[str, object]:
    """The Codex budget domain's status half, with a LOCAL failure contract.

    #556 S5 §3.5. ``status`` stays required-and-nullable, which is the shape
    Codex's enclosing domain has always emitted and which this session does not
    normalise. What is new is the boundary: a computation that raises now
    degrades this one domain and names its reason, following the same
    ``{code, message, provider}`` shape the Claude half uses, instead of
    escaping into the provider-level handler and turning the whole Codex source
    into ``source_build_failed``.

    ``status_unavailable`` is additive and omitted when inapplicable, so the
    ordinary payload is byte-identical.

    #556 S5 Unit 2 review F1. A VENDOR-WIDE read of a per-account-only Codex
    configuration is a configured state, not an unset one, and returning a bare
    ``{"status": None}`` for it made the client render "No budget set." beside
    the command that sets one — to a user who has budgets set. It publishes the
    same ``not_configured.disposition`` the Claude half publishes, which the
    client already handles. #586 gives the genuinely-unset ACCOUNT-SCOPED read
    its own ``account_budget_unset`` disposition plus immutable account key, so
    the card can name ``budget.codex.accounts`` rather than the unrelated
    vendor-wide command.
    """
    config = context.codex_budget
    if account_key is not None:
        per_account = config.get("accounts") if isinstance(config, Mapping) else None
        if not isinstance(per_account, Mapping) or account_key not in per_account:
            return {
                "status": None,
                "not_configured": {
                    "disposition": "account_budget_unset",
                    "account_key": account_key,
                    # `config set` replaces this map wholesale. Preserve every
                    # sibling in the client-rendered example command (#586).
                    "configured_accounts": dict(per_account or {}),
                },
            }
    if (
        account_key is None
        and isinstance(config, Mapping)
        and config.get("amount_usd") is None
        and config.get("accounts")
    ):
        return {
            "status": None,
            "not_configured": {"disposition": "account_budgets_only"},
        }
    try:
        return {"status": _configured_codex_budget_status(
            context, entries, cost_events=cost_events, account_key=account_key,
        )}
    except Exception:
        _lib_log.get_logger("dashboard").error(
            "codex budget status could not be computed", exc_info=True,
        )
        return {"status": None,
                "status_unavailable": _codex_budget_status_unavailable()}


def _codex_budget_status_unavailable() -> dict[str, str]:
    """The withheld Codex budget status's cause (D2.17)."""
    return {
        "code": "budget_compute_failed",
        "message": "Codex's budget status could not be computed.",
        "provider": "codex",
    }


def _configured_codex_budget_window(
    context: DashboardReadContext,
) -> tuple[str, dt.datetime, dt.datetime]:
    """Resolve the configured Codex accounting window through the CLI kernel."""
    config = context.codex_budget
    if config is None:
        raise ValueError("Codex budget is not configured")
    c = sys.modules["cctally"]
    period = str(config["period"])
    tz = ZoneInfo(context.display_tz_name) if context.display_tz_name else None
    forecast = c._load_sibling("_cctally_forecast")
    start_at, end_at = forecast._resolve_calendar_window(
        period,
        context.now_utc,
        {"collector": {"week_start": context.week_start_name}},
        tz,
    )
    return period, start_at.astimezone(UTC), end_at.astimezone(UTC)


def _codex_account_admits(scope_key: str | None, row_key: object) -> bool:
    """Whether an account-scoped quota read admits ``row_key`` (#416 B2).

    One-directional widening, identical to ``_codex_five_hour_rows``
    (``bin/_cctally_milestone_history.py``): a REAL account admits its own rows
    plus the ``unattributed`` sentinel, because
    ``adopt_unidentified_observations`` resolves attribution PER physical-window
    group — a decorated install can legitimately carry the weekly window under a
    real account while its 5h windows are still unattributed, and strict
    equality would then correlate nothing. The widening is one-directional on
    purpose: an ``unattributed`` scope never picks up another account's
    identified rows, so no REAL account's number ever reaches another's row.

    ``scope_key is None`` is the merged read and admits everything.
    """
    if scope_key is None:
        return True
    key = str(row_key or _lib_accounts.UNATTRIBUTED)
    if scope_key == _lib_accounts.UNATTRIBUTED:
        return key == _lib_accounts.UNATTRIBUTED
    return key in (scope_key, _lib_accounts.UNATTRIBUTED)


def _quota_breakdown_capture_key(
    account_key: str | None,
    identity: QuotaWindowIdentity,
    resets_at: dt.datetime,
) -> tuple[object, ...]:
    return (
        account_key,
        identity.source_root_key,
        identity.logical_limit_key,
        identity.observed_slot,
        identity.window_minutes,
        identity.account_key,
        resets_at.astimezone(UTC).isoformat(),
    )


def _projected_quota_breakdown(
    context: DashboardReadContext, identity: object, resets_at: object,
    account_key: str | None,
) -> "tuple | None":
    """#862 §5.4 H9: one canonical block's crossings from the crossing
    projection under the build's matching Codex cut (exact sums), or None
    for the cold ``codex_quota_breakdown`` (no cut, the cut moved, or a
    ladder the projection cannot represent)."""
    import _cctally_read_model_query as rmq
    projected = rmq.read_through("codex", lambda cut: (
        _cctally_quota.projected_codex_quota_breakdown(
            cut, identity, resets_at, speed=context.speed,
            cache_conn=context.cache_conn, stats_conn=context.stats_conn,
            account_key=account_key)))
    return None if projected is rmq.MISS else projected


def _codex_correlated_five_hour(
    context: DashboardReadContext,
    identity: QuotaWindowIdentity,
    block: object,
    account_key: str | None,
    crossings: Iterable[object],
) -> tuple:
    """The five-hour readings that annotate one weekly block's crossings.

    The read is the root's whole week, uncapped, so it is skipped when the
    summary shows that no five-hour partition of the slot exists since the
    block began. Only the readings a crossing uses are returned: the result is
    retained in the capture and in every scope signature (#1222).

    #416 Slice 3A review F4: the load is bounded by root, slot and `limit_id`
    only, so under focus the crossing was once annotated with whichever
    account sorted last.
    """
    try:
        if not codex_five_hour_partition_since(
            context.cache_conn, source_root_key=identity.source_root_key,
            observed_slot=identity.observed_slot, since=block.nominal_start_at,
        ):
            return ()
        return codex_five_hour_readings_at_crossings(
            identity, (row.captured_at for row in crossings), (
                observation
                for observation in _cached_codex_quota_observations(
                    source_root_keys={identity.source_root_key},
                    cache_conn=context.cache_conn,
                    stats_conn=context.stats_conn,
                    stats_identity=context.stats_identity,
                    captured_at_or_after=block.nominal_start_at,
                )
                if _codex_account_admits(
                    account_key, observation.identity.account_key)
            ))
    except sqlite3.Error:
        return ()


def _codex_crossing_blocks(
    observations: "tuple[object, ...]", blocks: "tuple[object, ...]",
) -> "Mapping[tuple[object, dt.datetime], object]":
    """The blocks that observation-derived crossings are read from (#1222).

    A supplement proves one reading, not the ones between it and the capped
    rows, so crossings come from the other rows. ``blocks`` is the fold over
    all of them, reused when there is no supplement."""
    sampled = tuple(
        observation for observation in observations
        if not observation.supplement)
    if len(sampled) != len(observations):
        blocks = build_blocks(sampled)
    return {(block.identity, block.resets_at): block for block in blocks}


def _capture_quota_breakdown_evidence(
    context: DashboardReadContext,
    observations: Iterable[object],
) -> Mapping[tuple[object, ...], tuple[tuple, tuple]]:
    """Capture every fold-dependent weekly read from one cache generation.

    The account partitions and `build_blocks` fold are intentionally cheap and
    may run inside the pin: their only purpose is to enumerate the bounded
    identity set whose durable breakdown and 5h-correlation reads cannot be
    issued after rollback. Expensive row aggregation remains in
    `_quota_read_model` and consumes these values later.
    """
    values = tuple(observations)
    partitions: list[tuple[str | None, tuple[object, ...]]] = [(None, values)]
    account_keys = sorted({
        str(observation.identity.account_key) for observation in values
    })
    partitions.extend((key, tuple(
        observation for observation in values
        if str(observation.identity.account_key) == key
    )) for key in account_keys)
    captured: dict[tuple[object, ...], tuple[tuple, tuple]] = {}
    for account_key, partition in partitions:
        for block in build_blocks(partition):
            identity = block.identity
            if identity.window_minutes != 10_080 or block.resets_at <= context.now_utc:
                continue
            key = _quota_breakdown_capture_key(
                account_key, identity, block.resets_at)
            try:
                canonical_rows = _projected_quota_breakdown(
                    context, identity, block.resets_at, account_key)
                if canonical_rows is None:
                    canonical_rows = codex_quota_breakdown(
                        identity,
                        block.resets_at,
                        speed=context.speed,
                        cache_conn=context.cache_conn,
                        stats_conn=context.stats_conn,
                        account_key=account_key,
                        arithmetic=_cctally_quota.DASHBOARD_CROSSING_ARITHMETIC,
                    )
            except sqlite3.Error:
                _note_codex_read_failure("milestones", account_key)
                canonical_rows = ()
            correlated_five_hour = (
                _codex_correlated_five_hour(
                    context, identity, block, account_key, canonical_rows)
                if canonical_rows else ())
            captured[key] = (tuple(canonical_rows), correlated_five_hour)
    return MappingProxyType(captured)


def _quota_read_model(
    context: DashboardReadContext,
    observations: Iterable[object],
    *,
    accounting_entries: Iterable[object] = (),
    account_key: str | None = None,
    decorated: bool,
    captured_breakdowns: "Mapping[tuple[object, ...], tuple[tuple, tuple]] | None" = None,
    weekly_cycle: "CodexCycleBoundary | None" = None,
    publish_weekly_selection: bool = False,
) -> dict[str, object]:
    """Use S2's pure history/block/forecast kernels over cache evidence.

    ``account_key`` (#416 Slice 3A review B2/F4) scopes the two reads this
    function reaches that the observation partition does NOT already cover: the
    durable milestone breakdown (``codex_quota_breakdown``, whose accounting and
    block-start reads filter by root and time only) and the 5h correlation load
    below. ``None`` keeps the merged parent read, byte-stable.

    The key passed on is POST-fold — it names a registry account or an
    ``obs_partition`` bucket, and ``load_codex_quota_observations`` applies
    ``adopt_unidentified_observations`` before returning — while
    ``codex_quota_breakdown``'s block-start boundary reads the PRE-fold
    ``quota_window_snapshots``. That read widens (#416 closeout F1); its
    accounting read stays strict so the children keep partitioning the parent's
    spend. Neither is elected here — the kernel settles both.

    ``weekly_cycle`` (#1222) is the scope's own resolved cycle; its window and
    crossings are kept first under the caps. ``publish_weekly_selection`` is
    for a scope with one cycle: it names the winner whenever the live weekly
    rows alone do not, so no client chooses one for itself.
    """
    quota_observations = tuple(observations)
    cost_entries = tuple(accounting_entries)
    histories = build_history(quota_observations)
    blocks = build_blocks(quota_observations)
    crossing_blocks = _codex_crossing_blocks(quota_observations, blocks)
    winner_identity = (
        weekly_cycle.quota_identity if weekly_cycle is not None else None)
    winner_index: int | None = None
    winner_milestones: set[int] = set()
    milestone_rows: list[dict[str, object]] = []
    # #429 §4.2: one candidate unit per identity — (ordinal, history row, active
    # projection or None) — so the cap retains PAIRS instead of capping the two
    # lists independently and in different orders.
    candidates: list[tuple[int, dict[str, object], dict[str, object] | None]] = []
    # R8 (#341 Task 4): the per-account `account_key` is serialized onto each
    # history row ONLY when the Codex provider has >1 REAL account, so the
    # dashboard client can scope per-account quota rows instead of merging them.
    # A <=1-real-account install (all fixtures) stays byte-identical (no key
    # added). #350 removed the original consumer, `_clock_cycle_validity`: the
    # idle clock no longer re-derives weekly-cycle validity at all, because this
    # public history view is LOSSY — capped at `SOURCE_HISTORY_LIMIT` and without
    # `logical_limit_key` — so it cannot resolve the cycle authoritatively. Build
    # time owns resolution; a `clock_data` decision deadline forces the rebuild.
    #
    # #429 §4.4: the caller owns this gate. Re-querying here, per parent AND per
    # child, let a transient failure emit decorated scopes whose quota rows were
    # silently unstamped — and the active-row helper cannot project a field the
    # history row never carried.
    _codex_decorated = decorated
    for history in histories:
        identity = history.identity
        key_parts = (
            identity.source_root_key,
            identity.logical_limit_key,
            identity.observed_slot,
            identity.window_minutes,
        )
        baseline = select_baseline(history.observations, context.now_utc)
        freshness = quota_freshness(history.physical_observations, context.now_utc)
        forecast = forecast_quota(history.physical_observations, context.now_utc)
        # #373: a window outside account-level standard quota (a separate model
        # pool such as GPT-5.3-Codex-Spark) stays LISTED — a legitimate
        # independent pool must remain visible — but is excluded from every
        # account-level aggregate below. `baseline` is the label authority when
        # one exists (spec §7.1).
        model_scoped = codex_history_is_model_scoped(history, baseline=baseline)
        row = {
            "key": dashboard_resource_key("quota", "codex", *key_parts),
            "source": "codex",
            **({"model_scoped": True} if model_scoped else {}),
            **({"account_key": identity.account_key} if _codex_decorated else {}),
            "label": _native_limit_label(identity.limit_name, identity.window_minutes),
            "observed_slot": identity.observed_slot,
            "window_minutes": identity.window_minutes,
            "current_percent": baseline.used_percent if baseline is not None else None,
            "captured_at": (
                freshness.captured_at.astimezone(UTC).isoformat()
                if freshness.captured_at is not None else None
            ),
            "freshness": freshness.state,
            "stale_after_seconds": freshness.stale_after_seconds,
            "forecast": {
                "status": forecast.status,
                "current_percent": forecast.current_percent,
                "rate_percent_per_hour": forecast.rate_percent_per_hour,
                "projected_percent": forecast.projected_percent,
                "resets_at": forecast.resets_at.astimezone(UTC).isoformat() if forecast.resets_at else None,
                "remaining_seconds": forecast.remaining_seconds,
                "sample_count": forecast.sample_count,
                "sample_span_seconds": forecast.sample_span_seconds,
                "confidence": forecast.confidence,
            },
        }
        if winner_identity is not None and identity == winner_identity:
            winner_index = len(candidates)
        candidates.append((
            len(candidates),
            row,
            _active_row_from_history(row, now_utc=context.now_utc),
        ))
    # Decided over every candidate, before the cap below can hide one.
    weekly_selection: dict[str, object] = {}
    if publish_weekly_selection:
        live_weekly = sum(
            active is not None
            and row["window_minutes"] == ACCOUNT_WEEKLY_WINDOW_MINUTES
            for _, row, active in candidates)
        if winner_index is None:
            if live_weekly:
                weekly_selection["current_weekly_key"] = None
        else:
            _, winner_row, _ = candidates[winner_index]
            if live_weekly > 1:
                weekly_selection["current_weekly_key"] = winner_row["key"]
            # `key` carries no account, so a sibling's row, live or closed,
            # can share it.
            if sum(row["key"] == winner_row["key"]
                   for _, row, _ in candidates) > 1:
                winner_row["current_weekly"] = True
                candidates[winner_index] = (
                    winner_index, winner_row,
                    _active_row_from_history(
                        winner_row, now_utc=context.now_utc))
    for block in blocks:
        identity = block.identity
        block_parts = (
            identity.source_root_key,
            identity.logical_limit_key,
            identity.observed_slot,
            identity.window_minutes,
            block.resets_at.astimezone(UTC).isoformat(),
        )
        quota_key = dashboard_resource_key(
            "quota", "codex", identity.source_root_key,
            identity.logical_limit_key, identity.observed_slot,
            identity.window_minutes,
        )
        block_cost_entries = tuple(
            entry for entry in cost_entries
            if str(getattr(entry, "source_root_key", "")) == identity.source_root_key
            and block.nominal_start_at
            <= getattr(entry, "timestamp").astimezone(UTC)
            < block.resets_at
        )
        canonical_rows = ()
        correlated_five_hour = ()
        if identity.window_minutes == 10_080 and block.resets_at > context.now_utc:
            if captured_breakdowns is not None:
                canonical_rows, correlated_five_hour = captured_breakdowns.get(
                    _quota_breakdown_capture_key(
                        account_key, identity, block.resets_at),
                    ((), ()),
                )
            else:
                try:
                    canonical_rows = _projected_quota_breakdown(
                        context, identity, block.resets_at, account_key)
                    if canonical_rows is None:
                        canonical_rows = codex_quota_breakdown(
                            identity,
                            block.resets_at,
                            speed=context.speed,
                            cache_conn=context.cache_conn,
                            stats_conn=context.stats_conn,
                            account_key=account_key,
                            arithmetic=(
                                _cctally_quota.DASHBOARD_CROSSING_ARITHMETIC),
                        )
                except sqlite3.Error:
                    # Older or partially migrated stores retain the bounded
                    # observation-derived fallback below.  A coherent current
                    # store always has the durable projection used by the CLI.
                    _note_codex_read_failure("milestones", account_key)
                    canonical_rows = ()
        if canonical_rows:
            if captured_breakdowns is None:
                correlated_five_hour = _codex_correlated_five_hour(
                    context, identity, block, account_key, canonical_rows)

            for row in canonical_rows:
                if (
                    identity == winner_identity
                    and block.resets_at == weekly_cycle.resets_at
                ):
                    winner_milestones.add(len(milestone_rows))
                milestone_rows.append({
                    "key": dashboard_resource_key(
                        "quota_milestone", "codex", *block_parts,
                        row.percent, row.captured_at.astimezone(UTC).isoformat(),
                    ),
                    "source": "codex",
                    "block_key": dashboard_resource_key("block", "codex", *block_parts),
                    "quota_key": quota_key,
                    "window_minutes": identity.window_minutes,
                    "resets_at": block.resets_at.astimezone(UTC).isoformat(),
                    "percent": row.percent,
                    "captured_at": row.captured_at.astimezone(UTC).isoformat(),
                    "cumulative_usd": row.cost_usd,
                    "marginal_usd": row.marginal_cost_usd,
                    "input_tokens": row.input_tokens,
                    "cached_input_tokens": row.cached_input_tokens,
                    "output_tokens": row.output_tokens,
                    "reasoning_output_tokens": row.reasoning_output_tokens,
                    "total_tokens": row.total_tokens,
                    "five_hour_percent": codex_five_hour_percent_at_crossing(
                        identity, row.captured_at, correlated_five_hour,
                    ),
                })
            continue

        previous_cumulative = 0.0
        crossing_block = crossing_blocks.get((identity, block.resets_at))
        for milestone in (
            percent_milestones(crossing_block)
            if crossing_block is not None else ()
        ):
            cumulative_usd = stable_sum(
                _lib_exact_sum.carried_float(getattr(entry, "cost_usd", 0.0))
                for entry in block_cost_entries
                if getattr(entry, "timestamp").astimezone(UTC) <= milestone.captured_at
            )
            if (
                identity == winner_identity
                and block.resets_at == weekly_cycle.resets_at
            ):
                winner_milestones.add(len(milestone_rows))
            milestone_rows.append({
                "key": dashboard_resource_key(
                    "quota_milestone", "codex", *block_parts,
                    milestone.percent, milestone.captured_at.astimezone(UTC).isoformat(),
                ),
                "source": "codex",
                "block_key": dashboard_resource_key("block", "codex", *block_parts),
                "quota_key": quota_key,
                "window_minutes": identity.window_minutes,
                "resets_at": block.resets_at.astimezone(UTC).isoformat(),
                "percent": milestone.percent,
                "captured_at": milestone.captured_at.astimezone(UTC).isoformat(),
                "cumulative_usd": cumulative_usd,
                "marginal_usd": max(0.0, cumulative_usd - previous_cumulative),
            })
            previous_cumulative = cumulative_usd
    # Active account identities are presentation-critical. Independent
    # model-scoped pools are also legitimate provider facts, so reserve the
    # remaining cap space for their newest captures before inactive account
    # history. Opaque resource-key order is only a stable tie-breaker.
    #
    # #429 §4.2 — retention decides ONCE per (history, active) unit, then each
    # list is emitted in its own established order: histories in retention
    # order, actives in identity order. Emitting both in a single order would
    # reorder active rows below the cap and move bytes for every install.
    active_keys = {
        str(active["key"]) for _, _, active in candidates if active is not None
    }

    def _history_order_key(unit):
        _, row, _ = unit
        key = str(row["key"])
        if key in active_keys:
            return (0, 0.0, key)
        if _codex_history_row_is_model_scoped(row):
            captured_at = row.get("captured_at")
            try:
                captured_epoch = dt.datetime.fromisoformat(
                    str(captured_at).replace("Z", "+00:00")
                ).timestamp()
            except (TypeError, ValueError):
                captured_epoch = float("-inf")
            return (1, -captured_epoch, key)
        return (2, 0.0, key)

    # #1222: the cap keeps the winner first, then units with their OWN active
    # row (a closed sibling can share a live row's key). Only membership: the
    # rows are emitted in the order above, so nothing below the cap moves.
    def _history_retention_key(unit):
        index, _, active = unit
        return (
            index != winner_index, active is None, _history_order_key(unit))

    retained = sorted(
        sorted(candidates, key=_history_retention_key)[:SOURCE_HISTORY_LIMIT],
        key=lambda unit: (_history_order_key(unit), unit[0]))
    history_rows = [row for _, row, _ in retained]
    active_rows = [
        active
        for _, _, active in sorted(retained, key=lambda unit: unit[0])
        if active is not None
    ]
    latest_percent = max(
        (float(row["current_percent"]) for row in active_rows), default=None,
    )
    active_freshness = (
        "fresh" if active_rows and all(row["freshness"] == "fresh" for row in active_rows)
        else ("unavailable" if not active_rows else "stale")
    )
    newest_first = sorted(
        range(len(milestone_rows)),
        key=lambda index: str(milestone_rows[index]["captured_at"]),
        reverse=True)
    # Stable, so recency still decides inside each group; membership is all
    # this takes, and the output keeps the newest-first order.
    kept = set(sorted(
        newest_first, key=lambda index: index not in winner_milestones,
    )[:SOURCE_HISTORY_LIMIT])
    milestone_rows = [
        milestone_rows[index] for index in newest_first if index in kept]
    return {
        **weekly_selection,
        "summary": {
            "window_count": len(blocks),
            "active_window_count": len(active_rows),
            "latest_percent": latest_percent,
            "freshness": active_freshness,
            "active": tuple(active_rows),
        },
        "histories": tuple(history_rows),
        "milestones": tuple(milestone_rows),
    }


def _clock_freshness(
    captured_at: object,
    stale_after: object,
    now_utc: dt.datetime,
) -> str:
    if not isinstance(captured_at, str) or not isinstance(stale_after, int):
        return "unavailable"
    try:
        captured = dt.datetime.fromisoformat(captured_at.replace("Z", "+00:00")).astimezone(UTC)
    except (TypeError, ValueError):
        return "unavailable"
    age_seconds = int((now_utc - captured).total_seconds())
    if age_seconds < -300:
        return "future"
    return "stale" if age_seconds > stale_after else "fresh"


def _clock_cycle_expired(cycle: object, now_utc: dt.datetime) -> bool:
    """Whether a retained hero cycle has already reset (#350 spec §3.3).

    The one invariant the idle clock still enforces on frozen evidence: a cycle
    whose ``resets_at`` is at or before ``now_utc`` cannot bound current
    accounting. Fails CLOSED on an unparseable or absent boundary, matching the
    prior behavior where malformed evidence yielded no valid boundary.
    """
    if not isinstance(cycle, Mapping):
        return True
    try:
        resets_at = dt.datetime.fromisoformat(
            str(cycle.get("resets_at")).replace("Z", "+00:00")
        )
    except (TypeError, ValueError):
        return True
    if resets_at.tzinfo is None or resets_at.utcoffset() is None:
        return True
    return resets_at.astimezone(UTC) <= now_utc


def _refresh_budget_status_clock(
    status: Mapping[str, object] | None,
    now_utc: dt.datetime,
    *,
    cost_events: object = (),
    recent_24h_usd: float | None = None,
) -> dict[str, object] | None:
    """Re-run only the pure pace kernel from already-published budget facts.

    ``recent_24h_usd`` (Claude, #862 T9; a projected Codex generation, T10)
    is the rolling spend already read at ``now_utc`` from the read-model
    projections; ``cost_events`` is then unused."""
    if status is None:
        return None
    try:
        c = sys.modules["cctally"]
        start_at = dt.datetime.fromisoformat(
            str(status["window_start_at"]).replace("Z", "+00:00")
        ).astimezone(UTC)
        end_at = dt.datetime.fromisoformat(
            str(status["window_end_at"]).replace("Z", "+00:00")
        ).astimezone(UTC)
        recent_start = max(start_at, now_utc - dt.timedelta(hours=24))
        # stable_sum, not sum: same byte-compared budget wire as the producer
        # above, and the same CPython 3.12 sum() change applies.
        if recent_24h_usd is None:
            recent_24h_usd = stable_sum(
                float(cost) for timestamp, cost in cost_events
                if isinstance(timestamp, dt.datetime)
                and start_at <= timestamp.astimezone(UTC) < now_utc
                and timestamp.astimezone(UTC) >= recent_start
            )
        inputs = c.BudgetInputs(
            target_usd=float(status["budget_usd"]),
            spent_usd=float(status["spent_usd"]),
            recent_24h_usd=recent_24h_usd,
            week_start_at=start_at,
            week_end_at=end_at,
            now=now_utc,
            alert_thresholds=tuple(int(value) for value in status["alert_thresholds"]),
        )
        refreshed = c.compute_budget_status(inputs)
    except (KeyError, TypeError, ValueError, OverflowError):
        return dict(status)
    return {
        **dict(status),
        "recent_24h_usd": inputs.recent_24h_usd,
        "remaining_usd": refreshed.remaining_usd,
        "consumption_pct": refreshed.consumption_pct,
        "verdict": refreshed.verdict,
        "low_confidence": refreshed.low_confidence,
        "pace": {
            "daily_usd": refreshed.daily_pace_usd,
            "projected_low_usd": refreshed.projected_eow_low_usd,
            "projected_high_usd": refreshed.projected_eow_high_usd,
            "week_avg_projection_usd": refreshed.week_avg_projection_usd,
        },
    }


def _scoped_quota_identity(row: Mapping[str, object]) -> tuple[str, str]:
    """#429 §3.1. `dashboard_resource_key` carries no account, and two accounts
    sharing one $CODEX_HOME root emit the same key, so bare key is not an
    identity under decoration. `"unattributed"` is a legitimate account here."""
    return (str(row.get("account_key") or ""), str(row.get("key")))


def _reclock_quota_block(block: object, now_utc: dt.datetime) -> object:
    """``block`` with its activity at ``now_utc``: the same object when that
    did not change, or when the row states no usable bounds."""
    if not isinstance(block, Mapping) or "is_active" not in block:
        return block
    try:
        start_at, end_at = (
            dt.datetime.fromisoformat(str(block.get(name)))
            for name in ("start_at", "end_at"))
        is_active = not block.get("superseded") and start_at <= now_utc < end_at
    except (TypeError, ValueError):
        return block
    if is_active == block["is_active"]:
        return block
    return {**block, "is_active": is_active}


def _reclock_quota_domain(
    quota: Mapping[str, object], *, now_utc: dt.datetime,
) -> dict[str, object]:
    """Re-evaluate a quota domain's row freshness and summary against ``now``.

    #429 §4.3. Replaces ONLY `histories`, `summary` and an ended or started
    block's `is_active` (#1222); `milestones`, `cycle_index` and every other
    key are carried through untouched, because the per-account scopes carry
    them and a scope that lost them would render empty.

    Emits TUPLES, matching what `_quota_read_model` publishes. Publication
    freezes lists into tuples anyway, so this is byte-identical on the wire —
    but it is what lets the caller detect an unchanged domain by comparing the
    result against the frozen original. A list would never compare equal to the
    tuple it was frozen from (``[] != ()``), the caller would report a change on
    every tick, and the retain/degrade paths that assert the EXACT prior ``data``
    object is handed back would break.
    """
    refreshed = dict(quota)
    refreshed_histories: list[dict[str, object]] = []
    active_rows: list[dict[str, object]] = []
    for raw_history in quota.get("histories", ()):
        if not isinstance(raw_history, Mapping):
            continue
        history = dict(raw_history)
        # #350 spec §3.9: this is a PER-ROW value and must never shadow the
        # envelope-level `freshness`. It used to, so after the loop the
        # envelope held the LAST retained history row's freshness — often an
        # inactive row, and with a single weekly history the active weekly
        # one, which silently marked the whole provider stale on an idle
        # stale crossing and tripped idle eligibility on its own.
        row_freshness = _clock_freshness(
            history.get("captured_at"), history.get("stale_after_seconds"), now_utc,
        )
        history["freshness"] = row_freshness
        forecast = history.get("forecast")
        if isinstance(forecast, Mapping):
            forecast = dict(forecast)
            resets_at = forecast.get("resets_at")
            try:
                reset = dt.datetime.fromisoformat(
                    str(resets_at).replace("Z", "+00:00")
                ).astimezone(UTC)
            except (TypeError, ValueError):
                reset = None
            remaining = max(0, int((reset - now_utc).total_seconds())) if reset else None
            forecast["remaining_seconds"] = remaining
            sample_count = int(forecast.get("sample_count") or 0)
            if row_freshness == "future":
                forecast["status"] = "future"
            elif row_freshness == "stale":
                forecast["status"] = "stale"
            elif sample_count == 0:
                forecast["status"] = "insufficient-history"
            else:
                forecast["status"] = "ok"
            rate = forecast.get("rate_percent_per_hour")
            current = forecast.get("current_percent")
            if (
                isinstance(rate, (int, float)) and not isinstance(rate, bool)
                and isinstance(current, (int, float)) and not isinstance(current, bool)
                and remaining is not None
            ):
                forecast["projected_percent"] = min(
                    100.0, max(float(current), float(current) + float(rate) * remaining / 3600),
                )
            history["forecast"] = forecast
        # Called unconditionally, exactly as the build calls it. The helper
        # already returns None for a row without a usable forecast, and keeping
        # a caller-side `isinstance(forecast, Mapping)` guard here would put a
        # fragment of the predicate back on the caller — the split #429 exists
        # to remove.
        active = _active_row_from_history(history, now_utc=now_utc)
        if active is not None:
            active_rows.append(active)
        refreshed_histories.append(history)
    summary = dict(quota.get("summary") or {})
    prior_active = summary.get("active")
    if isinstance(prior_active, (tuple, list)):
        # #429 §3.1: scoped identity, not bare key — two decorated rows can
        # share one key and would collapse into a single map entry.
        active_order = {
            _scoped_quota_identity(row): index
            for index, row in enumerate(prior_active)
            if isinstance(row, Mapping)
        }
        active_rows.sort(
            key=lambda row: active_order.get(
                _scoped_quota_identity(row), len(active_order)),
        )
    summary.update({
        "active_window_count": len(active_rows),
        "latest_percent": max(
            (float(row["current_percent"]) for row in active_rows), default=None),
        "freshness": (
            "fresh" if active_rows and all(row["freshness"] == "fresh" for row in active_rows)
            else ("unavailable" if not active_rows else "stale")
        ),
        "active": tuple(active_rows),
    })
    refreshed["histories"] = tuple(refreshed_histories)
    refreshed["summary"] = summary
    if quota.get("blocks"):
        refreshed["blocks"] = tuple(
            _reclock_quota_block(block, now_utc) for block in quota["blocks"])
    return refreshed


def _codex_recent_24h_usd(
    status: Mapping[str, object], now_utc: dt.datetime, *, speed: str,
    account_key: "str | None", root_scope: object | None,
) -> float:
    """A projected Codex budget's rolling-24 h spend at ``now_utc`` (#862
    §5.4, *Rolling budgets without retained events*): the entries in
    ``[max(start, now - 24h), min(now, end))`` priced at ``speed``, summed
    exactly and rounded with the producer's ``fsum`` semantics.

    Read over the build's matching cut when one is installed, else over a
    cut captured in one short query session; with no matching cut (the
    projector behind) the same session reads the trailing day's base rows,
    the cold sum."""
    import _cctally_read_model_query as query
    import _cctally_store_access
    import _lib_read_models as rm
    start_at = dt.datetime.fromisoformat(
        str(status["window_start_at"]).replace("Z", "+00:00")).astimezone(UTC)
    end_at = dt.datetime.fromisoformat(
        str(status["window_end_at"]).replace("Z", "+00:00")).astimezone(UTC)
    recent_start = max(start_at, now_utc - dt.timedelta(hours=24))
    stop = max(recent_start, min(now_utc, end_at))

    def spend(cut, conn=None):
        return query.codex_budget_spend(
            cut, recent_start, stop, speed=speed, account=account_key,
            root_scope=root_scope, conn=conn).value("fsum")

    projected = query.read_through("codex", spend)
    if projected is not query.MISS:
        return projected
    with _cctally_store_access.QueryService.session("cache") as session:
        cut = query.capture_cut(session, ("codex",))
        if cut is not None:
            return spend(cut, session.conn)
        _require_codex_service_tier(session.conn, speed=speed)
        lo, hi = rm.outward_text_bounds(query.to_us(recent_start),
                                        query.to_us(stop))
        sql = ("SELECT source_root_key, source_path, timestamp_utc, model,"
               " input_tokens, cached_input_tokens, output_tokens,"
               " reasoning_output_tokens, service_tier FROM codex_session_entries"
               " WHERE timestamp_utc >= ? AND timestamp_utc <= ?")
        extra, params = query._account_sql(account_key)
        rows = tuple(session.conn.execute(sql + extra, (lo, hi, *params)))
    c = sys.modules["cctally"]
    costs = []
    for root, path, stamp, model, inp, cached, out, reasoning, tier in rows:
        ts_us = rm.try_parse_ts_us(stamp)
        if ts_us is None or not (
                query.to_us(recent_start) <= ts_us < query.to_us(stop)):
            continue
        if not query.codex_admitted(root_scope, root,
                                    rm.path_absolute(path)):
            continue
        costs.append(c._calculate_codex_entry_cost(
            str(model), int(inp), int(cached), int(out), int(reasoning),
            speed=codex_entry_speed(speed, tier)))
    return stable_sum(costs)


#: `_reclock_projected_codex_budget`'s answer when the trailing day cannot
#: be read: the budget publishes `status_unavailable` (D2.17), never the
#: build instant's rolling spend as if it were current.
_CODEX_BUDGET_RECLOCK_FAILED = object()


def _reclocked_codex_budget_domain(
    budget: Mapping[str, object], reclocked: object,
) -> dict[str, object]:
    if reclocked is _CODEX_BUDGET_RECLOCK_FAILED:
        return {**dict(budget), "status": None,
                "status_unavailable": _codex_budget_status_unavailable()}
    return {**dict(budget), "status": reclocked}


def _reclock_projected_codex_budget(
    status: "Mapping[str, object] | None", now_utc: dt.datetime, *,
    state: SourceDashboardState, account_key: "str | None",
) -> "dict[str, object] | None | object":
    """``_refresh_budget_status_clock`` for a projected generation (#862
    T10), whose trailing day is read from the projections, not retained
    events. At the build's own instant the published status already is the
    answer (same-instant identity). ``_CODEX_BUDGET_RECLOCK_FAILED`` when
    the trailing day cannot be read."""
    if status is None:
        return None
    if state.last_success_at == now_utc:
        return dict(status)
    clock = state.clock_data if isinstance(state.clock_data, Mapping) else {}
    info = clock.get(_CODEX_BUDGET_PROJECTED_KEY) or {}
    try:
        recent = _codex_recent_24h_usd(
            status, now_utc, speed=str(info.get("speed") or "auto"),
            account_key=account_key,
            root_scope=clock.get("codex_root_scope"))
    except Exception:
        _lib_log.get_logger("dashboard").error(
            "codex budget rolling spend could not be reclocked",
            exc_info=True)
        return _CODEX_BUDGET_RECLOCK_FAILED
    return _refresh_budget_status_clock(status, now_utc, recent_24h_usd=recent)


@_owner_cache_section
def refresh_codex_source_clock(
    state: SourceDashboardState,
    *,
    now_utc: dt.datetime,
) -> SourceDashboardState:
    """Refresh idle-only freshness/pace from frozen facts without provider I/O."""
    if state.source != "codex" or not isinstance(state.data, Mapping):
        return state
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError("now_utc must be timezone-aware")
    now_utc = now_utc.astimezone(UTC)
    # Structural copy only: untouched period/session/project branches remain
    # the exact frozen objects from the prior publication.  Idle refresh must
    # not walk or re-freeze the provider's heavy read model.
    data = dict(state.data)
    quota = data.get("quota")
    quota_changed = False
    cycle_changed = False
    capabilities = state.capabilities
    warnings = state.warnings
    availability = state.availability
    freshness = state.freshness
    domain_freshness = dict(state.domain_freshness or {})
    if isinstance(quota, Mapping):
        reclocked = _reclock_quota_domain(quota, now_utc=now_utc)
        quota_changed = reclocked != quota
        quota = reclocked
        data["quota"] = quota
        # Only account-level active histories reach the summary; the shared
        # model-scoped predicate excludes foreign pools. An unavailable active
        # set is a capability/data-availability fact, not invented staleness,
        # so only the exact stale verdict moves this axis. #429 §4.3 keeps this
        # deriving from the TOP-LEVEL summary only — the #350 §3.9 rule that a
        # row-level freshness value never touches `state.freshness` extends to
        # the per-account scopes clocked below.
        domain_freshness["quota"] = (
            "stale" if quota["summary"]["freshness"] == "stale" else "fresh"
        )
    projected_budget = isinstance(state.clock_data, Mapping) and bool(
        state.clock_data.get(_CODEX_BUDGET_PROJECTED_KEY))
    # #429 §4.3: the per-account scopes are independent evidence domains and
    # were never clocked at all, so a focused account read frozen freshness
    # forever. The published state is recursively frozen (`MappingProxyType`),
    # so nothing may be mutated in place — copy outward: the scopes mapping,
    # then the scope, then only that scope's `quota`.
    scopes = data.get("account_scopes")
    scopes_changed = False
    if isinstance(scopes, Mapping):
        # #556 S5 §3.8: each child's budget reclocks from ITS OWN retained event
        # tuple, never the vendor-wide one — the accounts hold different spend,
        # so borrowing the parent's events would publish another account's
        # trailing-24h rate under this account's card.
        child_budget_events = (
            state.clock_data.get("codex_budget_cost_events_by_account", {})
            if isinstance(state.clock_data, Mapping) else {}
        )
        rebuilt_scopes = dict(scopes)
        for scope_key, scope in scopes.items():
            if not isinstance(scope, Mapping):
                continue
            rebuilt_scope: dict[str, object] | None = None
            scope_quota = scope.get("quota")
            if isinstance(scope_quota, Mapping):
                reclocked_scope_quota = _reclock_quota_domain(
                    scope_quota, now_utc=now_utc)
                if reclocked_scope_quota != scope_quota:
                    rebuilt_scope = dict(scope)
                    rebuilt_scope["quota"] = reclocked_scope_quota
            # #556 S5 §3.8: the child budget status was computed at build and
            # then never advanced, while the quota beside it was. Focused cards
            # read this object, so an unclocked one is a knowingly stale number
            # on the surface a user is looking straight at.
            scope_budget = scope.get("budget")
            if isinstance(scope_budget, Mapping) and isinstance(
                scope_budget.get("status"), Mapping,
            ):
                reclocked_child_budget = (
                    _reclock_projected_codex_budget(
                        scope_budget["status"], now_utc, state=state,
                        account_key=str(scope_key))
                    if projected_budget else _refresh_budget_status_clock(
                        scope_budget["status"],
                        now_utc,
                        cost_events=child_budget_events.get(scope_key, ()),
                    ))
                if (
                    reclocked_child_budget is not None
                    and reclocked_child_budget != scope_budget["status"]
                ):
                    if rebuilt_scope is None:
                        rebuilt_scope = dict(scope)
                    rebuilt_scope["budget"] = _reclocked_codex_budget_domain(
                        scope_budget, reclocked_child_budget)
            if rebuilt_scope is None:
                continue
            rebuilt_scopes[scope_key] = rebuilt_scope
            scopes_changed = True
        if scopes_changed:
            data["account_scopes"] = rebuilt_scopes
    budget_domain = data.get("budget")
    budget_changed = False
    refreshed_budget = None
    if isinstance(budget_domain, Mapping):
        budget_domain = dict(budget_domain)
        parent_status = (
            budget_domain.get("status")
            if isinstance(budget_domain.get("status"), Mapping) else None)
        refreshed_budget = (
            _reclock_projected_codex_budget(
                parent_status, now_utc, state=state, account_key=None)
            if projected_budget else _refresh_budget_status_clock(
                parent_status,
                now_utc,
                cost_events=(
                    state.clock_data.get("codex_budget_cost_events", ())
                    if isinstance(state.clock_data, Mapping) else ()
                ),
            ))
        if refreshed_budget is not None:
            budget_domain = _reclocked_codex_budget_domain(
                budget_domain, refreshed_budget)
            data["budget"] = budget_domain
            budget_changed = True
    # #429 §4.5: all three hero mutations compose on ONE copy, in a stated
    # order. Three independent `dict(hero)` copies let the last write win, which
    # is how `hero["quota"]` stayed frozen at its build-time value while
    # `quota["summary"]` advanced.
    hero = data.get("hero")
    if isinstance(hero, Mapping):
        hero = dict(hero)
        # 1. quota first — `_clock_cycle_expired` reads `hero["cycle"]`, never
        #    `hero["quota"]`, so replacing quota cannot affect the predicate.
        if isinstance(quota, Mapping):
            hero["quota"] = quota["summary"]
        # 2. cycle expiry, with its capability/warning consequences.
        #    #350 spec §3.3: the clock no longer RE-DERIVES cycle validity. Its
        #    public-history view is lossy (capped, no `logical_limit_key`, no
        #    `quota_identity`), so it cannot resolve the cycle correctly — and
        #    per §2.2 it cannot simply trust the old verdict forever either,
        #    because resolution is time-dependent on frozen evidence. Build time
        #    owns resolution and records a decision deadline in `clock_data`; the
        #    tick rebuilds authoritatively at the crossing. All the clock keeps
        #    is this cheap invariant guard: a cycle that has already RESET cannot
        #    bound current accounting, so it degrades exactly as before. Expiry
        #    is also deadline candidate #1, so the two paths are disjoint
        #    belt-and-suspenders rather than a single mechanism.
        hero_capability = state.capabilities.get("hero")
        if (
            isinstance(hero.get("cycle"), Mapping)
            and hero_capability is not None
            and hero_capability.status == "supported"
            and _clock_cycle_expired(hero.get("cycle"), now_utc)
        ):
            for field in (
                "cost_usd", "input_tokens", "cached_input_tokens", "output_tokens",
                "reasoning_output_tokens", "total_tokens", "cycle",
            ):
                hero[field] = None
            refreshed_capabilities = dict(state.capabilities)
            refreshed_capabilities["hero"] = CapabilityRecord(
                "unavailable", "missing-or-conflicting-native-cycle",
            )
            capabilities = refreshed_capabilities
            warnings = tuple(
                warning for warning in state.warnings
                if warning.code != "codex_cycle_unavailable"
            ) + (SourceDashboardWarning(
                "codex_cycle_unavailable",
                "Codex native reset cycle is unavailable.",
                "hero",
            ),)
            availability = "partial"
            # #556 S1 §4.1: an EXPIRED boundary is exactly the state the
            # accounting axis reports as stale. Build time can never see it
            # (`_resolve_codex_weekly_cycle` retains only boundaries containing
            # `now`), so this clock is the only writer of that value.
            domain_freshness["hero"] = "stale"
            cycle_changed = True
        # 3. budget last
        if refreshed_budget is not None:
            # The hero carries the parent status itself (None when withheld).
            hero["budget"] = (
                None if refreshed_budget is _CODEX_BUDGET_RECLOCK_FAILED
                else refreshed_budget)
        data["hero"] = hero
    if not (quota_changed or budget_changed or cycle_changed or scopes_changed):
        return state
    refreshed_state = SourceDashboardState(
        source=state.source,
        availability=availability,
        freshness=freshness,
        warnings=warnings,
        data_version=state.data_version,
        last_success_at=state.last_success_at,
        capabilities=capabilities,
        data=data,
        domain_freshness=domain_freshness,
        clock_data=state.clock_data,
        # #556 S1 §3.8: this constructor lists every field explicitly, so an
        # omission silently drops the authoritative account count and makes the
        # combined figure fail closed on an idle tick that changed nothing else.
        account_scope=state.account_scope,
        combined_accounting=state.combined_accounting,
        private_session_labels=state.private_session_labels,
        # #556 S2 §3.6: the aggregate carrier travels with the rows it
        # describes. This clock refreshes presentation axes only and publishes
        # the SAME rows, so it must carry the range that bounded them —
        # dropping it here would withhold the aggregate on any idle tick whose
        # clock moved.
        aggregate_scope=state.aggregate_scope,
        # #769 S6 / #753: this constructor lists every field explicitly, so an
        # omission drops the retained hero cohort on the first idle tick that
        # moved a clock — and the next incoherent build would then render
        # Pending on a process that had published a coherent hero.
        hero_cohort=state.hero_cohort,
        # #834 S2 (#828, #829): this clock publishes the SAME rows over
        # refreshed presentation axes, so it carries the health result that
        # described those rows. Re-deriving it here would need provider I/O
        # the idle path must not perform, and dropping it would report the
        # metadata health as unknown on the first idle tick.
        metadata_health=state.metadata_health,
        # #1179: the same rows, so the same reads are missing from them.
        panel_read_failures=state.panel_read_failures,
    )
    return state if refreshed_state == state else refreshed_state


def _alerts_wire(
    stats_conn: sqlite3.Connection, *, decorated: bool = False,
) -> tuple[dict[str, object], ...]:
    """Return only safe, source-owned Codex alert context in newest-first order.

    #416 spec §5.4 (review F14): the underlying tables all carry an account key —
    including the vendor-wide ``*`` rows — but this wire neither selected nor
    emitted it, so removing the `alerts-unfiltered-note` disclaimer badge without
    this would silently show one account another's alerts. `account_key` is now
    selected on all three legs and serialized under decoration (R8: below two
    REAL accounts no key is added, so the envelope is byte-identical).

    Vendor-wide ``*`` rows keep that literal key rather than being dropped or
    reassigned: a vendor-wide budget crossing is not attributable to one account,
    so it stays visible under focus and the client labels it as vendor-wide.
    """
    rows: list[dict[str, object]] = []
    if decorated:
        import _cctally_account

        account_labels = _cctally_account.display_label_map(stats_conn, "codex")
        account_labels.update({"*": "All accounts", "unattributed": "Unattributed"})
    else:
        account_labels = {}

    def _account(value: object) -> dict[str, object]:
        if not decorated:
            return {}

        key = str(value or _CODEX_VENDOR_WIDE_ACCOUNT)
        label = account_labels.get(key)
        if label is None:
            label = _cctally_account.account_label(stats_conn, key)
        return {
            # Retained as the internal account-scope selector used by the
            # source-state builder; the camel fields are the public #345 wire.
            "account_key": key,
            "accountKey": key,
            "accountLabel": label,
        }

    # #556 S3 §2.1/§2.4: the firing instant is what this wire filters on, what
    # the panel orders by and what it prints, so it is what every leg selects,
    # orders by and publishes. Two legs previously ordered, truncated and
    # published the CROSSING instant instead, which is a different moment: a
    # row that fired most recently but crossed longest ago was dropped at the
    # LIMIT and never reached the panel at all. `created_at` stays as an
    # equal-valued compatibility alias for a client reading a pre-v7 envelope.
    # #869 F14: the full instant, so a same-second pair keeps its newer row.
    canon = alerted_at_order_key_sql()
    unreadable: tuple = ()

    def _readable(table: str) -> str:
        return exclude_unreadable(unreadable, table)

    def _instants(raw: object) -> dict[str, str]:
        value = canonical_alerted_at(raw)
        return {"alerted_at": value, "created_at": value}

    try:
        unreadable = unreadable_alert_times(stats_conn)
        for period, threshold, consumption_pct, crossed_at, alerted_at, account_key in stats_conn.execute(
            "SELECT period, threshold, consumption_pct, crossed_at_utc, alerted_at, account_key "
            "FROM budget_milestones WHERE vendor='codex' AND alerted_at IS NOT NULL"
            f"{_readable('budget_milestones')} "
            f"ORDER BY {canon} DESC, threshold DESC LIMIT ?",
            (SOURCE_HISTORY_LIMIT,),
        ):
            rows.append({
                # The resource key keeps the crossing instant it has always
                # carried: it is an opaque identity, and re-keying every
                # historical Codex alert row is not this session's change.
                "key": dashboard_resource_key("alert", "codex", "codex_budget", period, threshold, crossed_at),
                "source": "codex",
                "axis": "codex_budget", "period": period, "threshold": threshold,
                "value": consumption_pct, **_instants(alerted_at),
                **_account(account_key),
            })
        for period, threshold, projected_value, crossed_at, alerted_at, account_key in stats_conn.execute(
            "SELECT period, threshold, projected_value, crossed_at_utc, alerted_at, account_key "
            "FROM projected_milestones WHERE metric='codex_budget_usd' AND alerted_at IS NOT NULL"
            f"{_readable('projected_milestones')} "
            f"ORDER BY {canon} DESC, threshold DESC LIMIT ?",
            (SOURCE_HISTORY_LIMIT,),
        ):
            rows.append({
                "key": dashboard_resource_key("alert", "codex", "projected", period, threshold, crossed_at),
                "source": "codex",
                "axis": "projected", "period": period, "threshold": threshold,
                "value": projected_value, **_instants(alerted_at),
                **_account(account_key),
            })
        for (root_key, logical_key, observed_slot, window_minutes, resets_at,
             threshold, severity, created_at, alerted_at, account_key) in stats_conn.execute(
            "SELECT source_root_key, logical_limit_key, observed_slot, window_minutes, resets_at_utc, "
            "threshold, severity, created_at_utc, alerted_at, account_key FROM quota_threshold_events "
            "WHERE source='codex' AND disposition='alerted' AND orphaned_at IS NULL"
            f"{_readable('quota_threshold_events')} "
            f"ORDER BY {canon} DESC, source_root_key, logical_limit_key, observed_slot, threshold "
            "LIMIT ?",
            (SOURCE_HISTORY_LIMIT,),
        ):
            rows.append({
                "key": dashboard_resource_key(
                    "alert", "codex", "quota", root_key, logical_key, observed_slot,
                    window_minutes, resets_at, threshold, created_at,
                ),
                "source": "codex",
                "axis": "quota", "threshold": threshold, "severity": severity,
                **_instants(alerted_at),
                **_account(account_key),
            })
    except sqlite3.Error:
        _note_codex_read_failure("alerts")
        return ()
    return tuple(sorted(
        rows,
        key=lambda item: alerted_at_order_key(item["alerted_at"]),
        reverse=True,
    )[:SOURCE_HISTORY_LIMIT])


_CODEX_PROJECT_LABEL_CACHE: dict[object, dict[str, object]] = _ObservedDict()

#: Bumped when `assign_collision_safe_project_labels` changes what it produces
#: for the same population. It joins the accounting population signature so a
#: retained label set is invalidated by an algorithm change as well as by a
#: data change.
_CODEX_PROJECT_LABEL_ALGORITHM_VERSION = "collision-safe-labels-v1"


def _codex_visible_population_name(
    signature: tuple | None,
    token: int | None,
    visible_start: dt.datetime,
) -> tuple | None:
    """#872: the exact in-process name of one VISIBLE Codex population.

    The carrier signature alone repeats across a cleared state (its
    generation leg restarts at one, #857), and it names the CARRIER window,
    which a configured budget widens below the visible lower bound. The
    never-reused provenance token closes the first gap and the visible lower
    bound the second. `None` — no signature (no ledger) or no token (metadata
    incomplete) — names nothing, so it can be neither a hit nor a base.
    """
    if signature is None or token is None:
        return None
    return (
        *signature, ("provenance", int(token)),
        ("visible-start", visible_start),
    )


def _codex_project_label_signature(base: tuple | None) -> tuple | None:
    """Extend one accounting population name with the labelling algorithm's.

    The accounting carrier names the population; the label caches also depend
    on HOW labels are assigned, so a change to
    `assign_collision_safe_project_labels` has to invalidate every retained
    label set even though not one row moved. Appending the algorithm version is
    what makes that true, and it is a separate function from the reader below
    so a caller holding its own build's signature can extend that one rather
    than re-reading a process-wide global.
    """
    if base is None:
        return None
    return (*base, _CODEX_PROJECT_LABEL_ALGORITHM_VERSION)


def _codex_project_population_signature() -> tuple | None:
    """The identity the project and label caches compare instead of scanning.

    Test-facing since #872: a build names its population from its OWN capture
    (`_codex_visible_population_name`), never from this process-wide reading.

    `None` means the accounting carrier could not establish an identity, and
    every consumer must then prove its hit the old way rather than assume one.
    """
    return _codex_project_label_signature(
        _lib_snapshot_cache.current_codex_population_signature())


def _label_pair_counts(entries: Iterable[object]) -> dict[tuple[str, str], int]:
    counts: dict[tuple[str, str], int] = {}
    for entry in entries:
        pair = (str(entry.project_key), str(entry.project_label))
        counts[pair] = counts.get(pair, 0) + 1
    return counts


def _cached_project_labeled_entries(
    entries: tuple[object, ...], cache_key: object | None,
    *,
    population_signature: tuple | None = None,
    changed_old: Iterable[object] = (),
    changed_new: Iterable[object] = (),
) -> tuple[object, ...]:
    """Reuse per-scope display-label annotation for unchanged accounting rows.

    A CLEAN HIT VISITS NO ROW. Proving the hit used to mean building a
    `frozenset` of every entry's `(project_key, project_label)` pair and then
    iterating every entry again to assemble the answer, so the nominal reuse
    path cost the whole population on every tick — 891,584 pairs visited across
    one run on the sealed 222,888-row measurement corpus. When the accounting
    carrier can name the population, comparing that name answers the same
    question without touching a row, and the labelled tuple it produced last
    time is still the right answer.

    Without a signature the old proof stands. `None` is "cannot establish an
    identity", and the fail-safe for that is to look.
    """
    state = _CODEX_PROJECT_LABEL_CACHE.get(cache_key)
    if (
        cache_key is not None
        and population_signature is not None
        and state is not None
        and state.get("population_signature") == population_signature
    ):
        labelled = state.get("labeled")
        if labelled is not None:
            # A hit that rewrites nothing must still say it was used, or the
            # bucket ages while it is in constant use and is evicted first.
            _CODEX_PROJECT_LABEL_CACHE.touch(cache_key)
            return labelled
    if cache_key is None or any(
        not int(getattr(entry, "cache_entry_id", 0) or 0) for entry in entries
    ):
        return tuple(assign_collision_safe_project_labels(entries))
    if (
        population_signature is not None
        and state is not None
        and (changed_old or changed_new)
        and isinstance(state.get("label_counts"), dict)
    ):
        # The delta lists say exactly which pairs left and which arrived, so
        # the multiset moves in time proportional to the change rather than to
        # the population.
        counts = dict(state["label_counts"])
        for entry in changed_old:
            pair = (str(entry.project_key), str(entry.project_label))
            remaining = counts.get(pair, 0) - 1
            if remaining > 0:
                counts[pair] = remaining
            else:
                counts.pop(pair, None)
        for entry in changed_new:
            pair = (str(entry.project_key), str(entry.project_label))
            counts[pair] = counts.get(pair, 0) + 1
    else:
        counts = _label_pair_counts(entries)
    pairs = frozenset(counts)
    if state is None or state.get("pairs") != pairs:
        labeled = tuple(assign_collision_safe_project_labels(entries))
    else:
        labels = state["labels"]
        prior = state["entries"]
        labeled = tuple(
            prior[int(entry.cache_entry_id)][1]
            if (
                int(entry.cache_entry_id) in prior
                and prior[int(entry.cache_entry_id)][0] == entry
            ) else replace(
                entry, display_label=labels[str(entry.project_key)],
            )
            for entry in entries
        )
    _CODEX_PROJECT_LABEL_CACHE[cache_key] = {
        "pairs": pairs,
        "label_counts": counts,
        "population_signature": population_signature,
        "labeled": labeled,
        "labels": {
            str(entry.project_key): entry.display_label for entry in labeled
        },
        "entries": {
            int(entry.cache_entry_id): (raw, entry)
            for raw, entry in zip(entries, labeled)
        },
    }
    return labeled


def _projects_wire(
    context: DashboardReadContext,
    _quota_observations: Iterable[object],
    entries: Iterable[object],
    *,
    accounting_end: dt.datetime,
    cache_key: object | None = None,
    population_signature: tuple | None = None,
    changed_old: Iterable[object] = (),
    changed_new: Iterable[object] = (),
) -> dict[str, object]:
    """Adapt S3's already-qualified attribution result without re-formulas."""
    qualified_entries = _cached_project_labeled_entries(
        tuple(entries), cache_key,
        population_signature=population_signature,
        changed_old=changed_old, changed_new=changed_new,
    )
    result = build_codex_project_result(
        qualified_entries,
        range_start=context.range_start,
        range_end=accounting_end,
        as_of=context.now_utc,
    )
    data = result.data
    if data is None:
        return {"rows": (), "total_cost_usd": 0.0, "total_tokens": 0}
    return {
        "rows": tuple({
            "key": dashboard_resource_key("project", "codex", row.project_key),
            "source": "codex",
            "label": row.display_label,
            "session_count": row.session_count,
            "first_seen": row.first_seen.astimezone(UTC).isoformat(),
            "last_seen": row.last_seen.astimezone(UTC).isoformat(),
            "cost_usd": row.totals.cost_usd,
            "input_tokens": row.totals.input_tokens,
            "cached_input_tokens": row.totals.cached_input_tokens,
            "output_tokens": row.totals.output_tokens,
            "reasoning_output_tokens": row.totals.reasoning_output_tokens,
            "total_tokens": row.totals.total_tokens,
        } for row in data.projects),
        "total_cost_usd": data.totals.cost_usd,
        "total_tokens": data.totals.total_tokens,
    }


_CODEX_PROJECT_WIRE_CACHE: dict[object, tuple] = _ObservedDict()


def _cached_projects_wire(
    context: DashboardReadContext,
    quota_observations: Iterable[object],
    entries: Iterable[object],
    *,
    changed_old: Iterable[object],
    changed_new: Iterable[object],
    accounting_end: dt.datetime,
    cache_key: object,
    semantic_signature: object,
    population_signature: tuple | None = None,
) -> dict[str, object]:
    """Reuse the project wire only under a name that identifies the population.

    The name is `(semantic_signature, population_signature)`, where the
    population half is the visible population's #872 name (provenance token
    and visible start included). An equal name therefore means an unchanged
    population, so a hit returns the retained value as it stands. A miss
    rebuilds through `_projects_wire`, whose label cache advances by the delta
    when G1 has kept the layer coherent. `None` names nothing: no reuse.

    The former group splice applied a delta onto retained groups under a
    matching key and read labels from the label cache's state. With a sound
    name it was reachable only through a reused name or the signature-less
    pair-set key, and there it raised or double-counted (#872 D3).
    """
    values = tuple(entries)
    if population_signature is None:
        _CODEX_PROJECT_WIRE_CACHE.pop(cache_key, None)
        return _projects_wire(
            context, quota_observations, values,
            accounting_end=accounting_end, cache_key=cache_key,
            population_signature=None,
            changed_old=changed_old, changed_new=changed_new,
        )
    signature = (semantic_signature, population_signature)
    state = _CODEX_PROJECT_WIRE_CACHE.get(cache_key)
    if state is not None and state[0] == signature:
        _CODEX_PROJECT_WIRE_CACHE.touch(cache_key)
        return state[1]
    value = _projects_wire(
        context, quota_observations, values,
        accounting_end=accounting_end, cache_key=cache_key,
        population_signature=population_signature,
        changed_old=changed_old, changed_new=changed_new,
    )
    _CODEX_PROJECT_WIRE_CACHE[cache_key] = (signature, value)
    return value


def _partial_projects_wire(
    entries: Iterable[object],
    by_accounting_identity: "Mapping[tuple[str, str, str], Mapping[str, object]]",
) -> dict[str, object]:
    """Aggregate the qualified subset when older accounting metadata is mixed.

    #845 §4.4: the lookup is by ACCOUNTING IDENTITY, not by path. One rollout
    path can host a healthy conversation and a malformed one, and a path-keyed
    map would publish one decision for both. An entry the identity map leaves
    unattributed — refused or malformed — carries a ``None`` item and is
    omitted here, where the Projects-domain warning covers it. Every other
    entry keeps the project key the healthy fold publishes for it.
    """
    # #862 §5.3a: inside a build each project, model and session cost is an
    # exact sum rounded once (``_lib_exact_sum.money_*``), else a left fold.
    import _lib_exact_sum
    _zero, _add, _value = (_lib_exact_sum.money_zero, _lib_exact_sum.money_add,
                           _lib_exact_sum.money_value)
    groups: dict[tuple[str, str], dict[str, object]] = {}
    for entry in entries:
        accounting_identity = _codex_accounting_identity(entry)
        identity = (accounting_identity[0], accounting_identity[2])
        row_metadata = by_accounting_identity.get(accounting_identity)
        project_key = str(row_metadata.get("project_key") or "").strip() if row_metadata else ""
        project_label = str(row_metadata.get("project_label") or "").strip() if row_metadata else ""
        if not project_key or not project_label:
            continue
        group_key = (identity[0], project_key)
        group = groups.setdefault(group_key, {
            "project_key": project_key,
            "label": project_label,
            "sessions": set(),
            "first_seen": getattr(entry, "timestamp"),
            "last_seen": getattr(entry, "timestamp"),
            "cost_usd": _zero(),
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_output_tokens": 0,
            "total_tokens": 0,
            "models": {},
            "session_rows": {},
        })
        timestamp = getattr(entry, "timestamp")
        group["first_seen"] = min(group["first_seen"], timestamp)
        group["last_seen"] = max(group["last_seen"], timestamp)
        group["sessions"].add(identity)
        for field in (
            "cost_usd", "input_tokens", "cached_input_tokens", "output_tokens",
            "reasoning_output_tokens", "total_tokens",
        ):
            if field == "cost_usd":
                group[field] = _add(group[field], getattr(entry, field))
            else:
                group[field] += getattr(entry, field)
        model = str(getattr(entry, "model", "") or "unknown")
        model_totals = group["models"].setdefault(model, {
            "model": model, "cost_usd": _zero(), "input_tokens": 0,
            "cached_input_tokens": 0, "output_tokens": 0,
            "reasoning_output_tokens": 0, "total_tokens": 0,
        })
        session_totals = group["session_rows"].setdefault(identity, {
            # A persisted Codex task title is transcript-derived content. The
            # partial project projection is shared across every dashboard
            # client, so retain only a non-sensitive generic label here.
            "label": "Session",
            "last_activity": timestamp.astimezone(UTC).isoformat(),
            "cost_usd": _zero(), "input_tokens": 0, "cached_input_tokens": 0,
            "output_tokens": 0, "reasoning_output_tokens": 0, "total_tokens": 0,
        })
        if timestamp.astimezone(UTC).isoformat() > session_totals["last_activity"]:
            session_totals["last_activity"] = timestamp.astimezone(UTC).isoformat()
        for field in (
            "cost_usd", "input_tokens", "cached_input_tokens", "output_tokens",
            "reasoning_output_tokens", "total_tokens",
        ):
            value = getattr(entry, field)
            if field == "cost_usd":
                model_totals[field] = _add(model_totals[field], value)
                session_totals[field] = _add(session_totals[field], value)
            else:
                model_totals[field] += value
                session_totals[field] += value

    label_map = collision_safe_project_label_map(
        (f"{root_key}\0{project_key}", str(group["label"]))
        for (root_key, project_key), group in groups.items()
    )
    for group in groups.values():
        group["cost_usd"] = _value(group["cost_usd"])
        for nested in (*group["models"].values(),
                       *group["session_rows"].values()):
            nested["cost_usd"] = _value(nested["cost_usd"])
    rows = []
    for (root_key, _project_key), group in groups.items():
        internal_identity = f"{root_key}\0{group['project_key']}"
        rows.append({
            "key": dashboard_resource_key("project", "codex", root_key, group["project_key"]),
            "source": "codex",
            "label": label_map[internal_identity],
            "session_count": len(group["sessions"]),
            "first_seen": group["first_seen"].astimezone(UTC).isoformat(),
            "last_seen": group["last_seen"].astimezone(UTC).isoformat(),
            "cost_usd": group["cost_usd"],
            "input_tokens": group["input_tokens"],
            "cached_input_tokens": group["cached_input_tokens"],
            "output_tokens": group["output_tokens"],
            "reasoning_output_tokens": group["reasoning_output_tokens"],
            "total_tokens": group["total_tokens"],
            "models": tuple(sorted(
                group["models"].values(),
                key=lambda item: (-float(item["cost_usd"]), str(item["model"])),
            )),
            "sessions": tuple(sorted(
                group["session_rows"].values(),
                key=lambda item: str(item["last_activity"]), reverse=True,
            )),
        })
    rows.sort(key=lambda row: (-float(row["cost_usd"]), str(row["label"]), str(row["key"])))
    return {
        "rows": tuple(rows),
        "total_cost_usd": stable_sum(float(row["cost_usd"]) for row in rows),
        "total_tokens": sum(int(row["total_tokens"]) for row in rows),
    }


_CODEX_ENTRY_ADAPTER_CACHE: dict[int, tuple[object, CodexEntry]] = _ObservedDict()


def _codex_entries_from_accounting(entries: Iterable[object]) -> list[CodexEntry]:
    """Adapt coordinated accounting rows for the shipped non-project kernels."""
    converted: list[CodexEntry] = []
    for entry in entries:
        cache_entry_id = int(getattr(entry, "cache_entry_id", 0) or 0)
        cached = _CODEX_ENTRY_ADAPTER_CACHE.get(cache_entry_id)
        if cache_entry_id and cached is not None and cached[0] == entry:
            _CODEX_ENTRY_ADAPTER_CACHE.touch(cache_entry_id)
            converted.append(cached[1])
            continue
        source_path = str(getattr(entry, "source_path", "") or "")
        session_id = str(getattr(entry, "session_id", "") or "")
        if not source_path or not session_id:
            raise SourceCapabilityUnavailable("Codex accounting lacks session identity")
        value = CodexEntry(
            timestamp=getattr(entry, "timestamp"),
            session_id=session_id,
            model=str(getattr(entry, "model")),
            input_tokens=int(getattr(entry, "input_tokens")),
            cached_input_tokens=int(getattr(entry, "cached_input_tokens")),
            output_tokens=int(getattr(entry, "output_tokens")),
            reasoning_output_tokens=int(getattr(entry, "reasoning_output_tokens")),
            total_tokens=int(getattr(entry, "total_tokens")),
            source_path=source_path,
            cost_usd=(
                _lib_exact_sum.carried_float(entry.cost_usd)
                if getattr(entry, "cost_usd", None) is not None else None
            ),
            cache_entry_id=cache_entry_id,
            service_tier=getattr(entry, "service_tier", None),
            source_root_key=str(getattr(entry, "source_root_key", "") or ""),
            conversation_key=str(getattr(entry, "conversation_key", "") or ""),
        )
        converted.append(value)
        if cache_entry_id:
            _CODEX_ENTRY_ADAPTER_CACHE[cache_entry_id] = (entry, value)
    return converted


def _codex_entries_from_qualified(entries: Iterable[object]) -> list[CodexEntry]:
    """Compatibility name retained for the source-detail reader."""
    return _codex_entries_from_accounting(entries)


def _build_codex_native_weekly_view(
    stats_conn: sqlite3.Connection,
    entries: Iterable[object],
    *,
    source_root_keys: Iterable[str],
    active_cycle: CodexCycleBoundary | None,
    now_utc: dt.datetime,
    display_tz_name: str | None,
    speed: str,
    account_key: str | None = None,
    include_account_keys: bool = False,
) -> CodexWeeklyView:
    """Aggregate Codex cost into observed native quota-cycle segments.

    ``account_key`` scopes the durable boundary read to one account (#416
    Slice 3A review B1); ``None`` is the merged parent read. The additive
    ownership axis is emitted only when ``include_account_keys`` is true.
    """
    periods = _codex_weekly_periods(
        stats_conn,
        source_root_keys=source_root_keys,
        active_cycle=active_cycle,
        account_key=account_key,
    )
    converted: list[CodexEntry] = []
    bucket_by_entry: dict[int, str] = {}
    display_tz = ZoneInfo(display_tz_name) if display_tz_name else None
    labels: dict[str, str] = {}
    periods_by_bucket: dict[str, CodexWeeklyPeriod] = {}
    for entry in entries:
        if codex_model_scoped_quota_pool(getattr(entry, "model", None)) is not None:
            continue
        timestamp = getattr(entry, "timestamp").astimezone(UTC)
        root_key = str(getattr(entry, "source_root_key", "") or "")
        period = next((
            candidate for candidate in periods
            if root_key in candidate.source_root_keys
            and candidate.start_at <= timestamp < candidate.end_at
        ), None)
        if period is None:
            continue
        converted_entry = _codex_entries_from_accounting((entry,))[0]
        bucket = period.start_at.isoformat()
        converted.append(converted_entry)
        bucket_by_entry[id(converted_entry)] = bucket
        local_start = (
            period.start_at.astimezone(display_tz)
            if display_tz is not None else period.start_at.astimezone()
        )
        labels[bucket] = local_start.strftime("%m-%d %H:%M")
        periods_by_bucket[bucket] = period

    rows = _aggregate_codex_buckets(
        converted,
        key_fn=lambda entry: bucket_by_entry[id(entry)],
        speed=speed,
    )
    display_rows = tuple(
        replace(
            row,
            bucket=labels[row.bucket],
            period_start_at=periods_by_bucket[row.bucket].start_at,
            period_end_at=periods_by_bucket[row.bucket].end_at,
            used_pct=periods_by_bucket[row.bucket].used_percent,
            dollar_per_pct=(
                row.cost_usd / periods_by_bucket[row.bucket].used_percent
                if periods_by_bucket[row.bucket].used_percent is not None
                and periods_by_bucket[row.bucket].used_percent > 0
                else None
            ),
            account_keys=(
                periods_by_bucket[row.bucket].account_keys
                if include_account_keys else ()
            ),
        )
        for row in rows
    )
    return CodexWeeklyView(
        rows=display_rows,
        total_cost_usd=stable_sum(row.cost_usd for row in display_rows),
        total_tokens=sum(row.total_tokens for row in display_rows),
        period_start=(periods[0].start_at if periods else None),
        period_end=now_utc,
        # A DISPLAY LABEL, deliberately not resolved here (#503 S2 review
        # F9). It can be an abbreviation such as `EDT`, which
        # `period_civil_dates` cannot load — but this value is the
        # dashboard envelope's, and the envelope's shape is pinned by
        # oracle tests. Resolution happens at the two SHARE boundaries
        # that turn it into a `PeriodSpec.display_tz`:
        # `_cctally_dashboard_share._share_resolved_display_tz` and
        # `_cctally_codex._build_codex_share_snapshot`, both of which
        # call `resolve_display_tz_name` unconditionally.
        display_tz_label=display_tz_name or str(dt.datetime.now().astimezone().tzinfo),
    )


_CODEX_WEEKLY_VIEW_CACHE: dict[object, tuple] = _ObservedDict()


def _codex_weekly_period_for_entry(
    entry: object, periods: Iterable[CodexWeeklyPeriod],
) -> CodexWeeklyPeriod | None:
    if codex_model_scoped_quota_pool(getattr(entry, "model", None)) is not None:
        return None
    timestamp = getattr(entry, "timestamp").astimezone(UTC)
    root_key = str(getattr(entry, "source_root_key", "") or "")
    return next((
        period for period in periods
        if root_key in period.source_root_keys
        and period.start_at <= timestamp < period.end_at
    ), None)


def _cached_codex_native_weekly_view(
    stats_conn: sqlite3.Connection,
    entries: Iterable[object],
    *,
    changed_old: Iterable[object],
    changed_new: Iterable[object],
    cache_key: object,
    semantic_signature: object,
    source_root_keys: Iterable[str],
    active_cycle: CodexCycleBoundary | None,
    now_utc: dt.datetime,
    display_tz_name: str | None,
    speed: str,
    account_key: str | None = None,
    include_account_keys: bool = False,
) -> CodexWeeklyView:
    """Rebuild only native quota periods touched by accounting changes."""
    values = tuple(entries)
    roots = tuple(source_root_keys)
    periods = _codex_weekly_periods(
        stats_conn,
        source_root_keys=roots,
        active_cycle=active_cycle,
        account_key=account_key,
    )
    signature = (
        semantic_signature, periods, roots, display_tz_name, speed,
        account_key, include_account_keys,
    )
    state = _CODEX_WEEKLY_VIEW_CACHE.get(cache_key)
    _CODEX_WEEKLY_VIEW_CACHE.touch(cache_key)
    if state is None or state[0] != signature:
        view = _build_codex_native_weekly_view(
            stats_conn, values, source_root_keys=roots,
            active_cycle=active_cycle, now_utc=now_utc,
            display_tz_name=display_tz_name, speed=speed,
            account_key=account_key, include_account_keys=include_account_keys,
        )
        groups: dict[dt.datetime, list[object]] = {}
        for entry in values:
            period = _codex_weekly_period_for_entry(entry, periods)
            if period is not None:
                groups.setdefault(period.start_at, []).append(entry)
        _CODEX_WEEKLY_VIEW_CACHE[cache_key] = (
            signature, view,
            {key: tuple(group) for key, group in groups.items()},
        )
        return view

    affected = {
        period.start_at
        for entry in (*tuple(changed_old), *tuple(changed_new))
        if (period := _codex_weekly_period_for_entry(entry, periods)) is not None
    }
    if not affected:
        return state[1]

    prior = state[1]
    old_ids = {
        int(getattr(entry, "cache_entry_id", 0) or 0)
        for entry in changed_old
    }
    groups = dict(state[2])
    for start_at in affected:
        groups[start_at] = tuple(
            entry for entry in groups.get(start_at, ())
            if int(getattr(entry, "cache_entry_id", 0) or 0) not in old_ids
        )
    for entry in changed_new:
        period = _codex_weekly_period_for_entry(entry, periods)
        if period is not None:
            groups[period.start_at] = (*groups.get(period.start_at, ()), entry)
    for start_at in affected:
        if groups.get(start_at):
            groups[start_at] = tuple(sorted(
                groups[start_at], key=_codex_incremental_entry_order,
            ))
        else:
            groups.pop(start_at, None)
    replacements: dict[dt.datetime, object] = {}
    for start_at in affected:
        partial = _build_codex_native_weekly_view(
            stats_conn,
            groups.get(start_at, ()),
            source_root_keys=roots, active_cycle=active_cycle,
            now_utc=now_utc, display_tz_name=display_tz_name, speed=speed,
            account_key=account_key, include_account_keys=include_account_keys,
        )
        row = next((
            row for row in partial.rows
            if getattr(row, "period_start_at", None) == start_at
        ), None)
        if row is not None:
            replacements[start_at] = row
    rows = tuple(sorted(
        (
            *(row for row in prior.rows
              if getattr(row, "period_start_at", None) not in affected),
            *replacements.values(),
        ),
        key=lambda row: row.period_start_at,
    ))
    view = replace(
        prior,
        rows=rows,
        total_cost_usd=stable_sum(row.cost_usd for row in rows),
        total_tokens=sum(row.total_tokens for row in rows),
        period_start=(periods[0].start_at if periods else None),
        period_end=now_utc,
    )
    _CODEX_WEEKLY_VIEW_CACHE[cache_key] = (signature, view, groups)
    return view


def _codex_account_five_hour_percent(
    observations: Iterable[object],
    now_utc: dt.datetime,
) -> dict[str, float]:
    """Per-account current five-hour (300-minute) used-percent (#341 Task 4).

    Account key -> the highest active-window used-percent among that account's
    fresh sibling 300-minute windows. Used to render the per-account hero card's
    5h bar; account-blind physical breakdown readers are untouched.
    """
    result: dict[str, float] = {}
    for history in build_history(tuple(observations)):
        if history.identity.window_minutes != 300:
            continue
        # #373: the retained `codex_bengalfox` 5h rows are on the PRIMARY slot —
        # the same slot this account aggregate reads — so a foreign pool at 95%
        # would win the max outright over the real account window.
        baseline = select_baseline(history.observations, now_utc)
        if codex_history_is_model_scoped(history, baseline=baseline):
            continue
        # #428: the anchor — a 5h window whose raw reset has passed but whose
        # canonical anchor has not is still live and still owns its percent.
        if baseline is None or baseline.canonical_resets_at <= now_utc:
            continue
        acct = history.identity.account_key
        pct = float(baseline.used_percent)
        if acct not in result or pct > result[acct]:
            result[acct] = pct
    return result


def _codex_accounts_wire(
    context: DashboardReadContext,
    *,
    quota_observations: Iterable[object],
    cycles: list["CodexCycleBoundary"],
    accounting_start: dt.datetime,
    accounting_end: dt.datetime,
    population: tuple[object, ...],
    population_by_account: "Mapping[str, tuple[object, ...]] | None" = None,
    account_versions: "Mapping[str, int] | None" = None,
    population_signature: object | None = None,
) -> tuple[
    list[dict[str, object]], list[dict[str, object]], dict[str, object]
]:
    """Return cards, hero cycles, and their server-only spend certificate.

    ``population`` is the merged, encounter-ordered accounting read every card
    is derived from (#583 S5 change 2). This function issues no accounting SQL
    of its own. It walks the population ONCE, partitioning it by account in
    encounter order, and then range-filters each card's own partition, so
    neither the read count nor the in-memory work grows with the account count.
    The caller loads it over a range that starts no later than any card's own
    range, which on the share path is EARLIER than the published accounting
    range.

    Caller must gate on ``provider_is_decorated(stats_conn, "codex")`` — this
    builds nothing for a <=1-real-account install (the whole surface is absent,
    so the envelope stays byte-identical, spec R8). Each account carries
    ``{accountKey, label, plan, active, weeklyPercent, fiveHourPercent, resetsAt,
    spendUsd, inputTokens, cachedInputTokens, outputTokens,
    reasoningOutputTokens, totalTokens, unattributed?, spendWindow?}``;
    ``hero_cycles_wire`` is the thin per-account cycle-boundary list the hero
    renders (``cycles[]``).
    """
    import _cctally_account
    active_keys = _cctally_account.resolve_active_account_keys()
    five_hour = _codex_account_five_hour_percent(quota_observations, context.now_utc)
    cycle_by_account: dict[str, "CodexCycleBoundary"] = {}
    for cyc in cycles:
        acct = (
            cyc.quota_identity.account_key if cyc.quota_identity is not None
            else _lib_accounts.UNATTRIBUTED
        )
        cycle_by_account.setdefault(acct, cyc)
    # Registry accounts (real, deterministically ordered) + the unattributed
    # sentinel when it has any retained accounting (it renders dimmed, totals
    # only). Registry rows never include the sentinel.
    reg = _cctally_account.load_accounts(context.stats_conn, "codex")
    plan_by_key = {r["account_key"]: r.get("plan_type") for r in reg}
    ordered_keys = [r["account_key"] for r in reg]
    # #564: a card with no live cycle is read over ONE native cycle width
    # ending at `now`, never the whole accounting range. The decorated hero is
    # the sum of these cards under a week label, so an addend spanning the full
    # ~30-day range put spend that label does not cover into the headline.
    #
    # The start comes from `now_utc`, NOT `accounting_end`: the latter is
    # `now + 1us`, an adapter that lets an inclusive-now surface call a
    # half-open reader, so subtracting the width from it would drop a row
    # landing exactly on the boundary while keeping one landing at `now`.
    fallback_start = max(
        accounting_start,
        context.now_utc - dt.timedelta(minutes=ACCOUNT_WEEKLY_WINDOW_MINUTES),
    )
    fallback_window = {
        "kind": "trailing-cycle",
        "startAt": fallback_start.astimezone(UTC).isoformat(),
        "endAt": context.now_utc.astimezone(UTC).isoformat(),
    }
    # ONE encounter-ordered pass over the population, in place of one pass per
    # card (#583 S5 spec §2.2). `_codex_partition_by_account` applies the same
    # `or UNATTRIBUTED` normalization each card's filter used to apply itself,
    # so the buckets are the sets those filters selected from, and it preserves
    # encounter order, which `_aggregate_codex_buckets` depends on for a
    # bucket's first-seen model order.
    by_account = (
        dict(population_by_account)
        if population_by_account is not None
        else _codex_partition_by_account(population)
    )

    def _slice(
        account_key: str,
        start: dt.datetime,
        end: dt.datetime,
        source_root_keys: Iterable[str] | None = None,
    ) -> tuple[object, ...]:
        """One card's rows, range-filtered from that account's partition.

        The predicates match the reader these filters replaced, member for
        member: half-open ``[start, end)`` on a UTC-normalized timestamp, the
        reserved sentinel standing for a NULL stamp, and a root set that selects
        nothing when it is supplied empty. Encounter order is the partition's,
        which is the population's, which is the reader's ``ORDER BY`` over a
        wider range, so a bucket's first-seen model order is unchanged.

        Two comparisons are nevertheless not the SAME comparison, and both are
        equivalent only because ingest cannot write the row that separates them.
        Stated here so the next reader does not have to re-derive it, and
        asserted at the producer by
        ``test_ingest_writes_only_canonical_account_and_timestamp_values``.

        1. The replaced per-card query passed ``account_key=<key>`` to
           ``load_cached_rooted_codex_accounting_entries``, whose sentinel
           predicate is ``account_key IS NULL OR account_key = 'unattributed'``.
           A row stored as the EMPTY STRING matched neither that nor any real
           account's ``account_key = ?``, so it appeared on no card at all,
           while the reader maps ``''`` to the sentinel and this filter
           therefore includes it. No shipped writer emits it: the three
           statements that set this column (`bin/_cctally_cache.py` -- the
           ingest insert, the window spend-adoption update and the attribution
           restore) each write NULL or a resolved 32-hex account key, and the
           ingest value comes from ``codex_file_accounts.account_key``, itself
           written only by two statements with the same two outcomes. Measured:
           zero empty strings among 163,424 rows of the maintainer's store.
           Note also that every OTHER account-partitioned surface already files
           such a row under the sentinel -- ``_codex_partition_by_account``
           applies the identical ``or _lib_accounts.UNATTRIBUTED`` -- so the
           card query was the sole outlier rather than the rule.
        2. The reader bounds ``timestamp_utc`` by comparing ISO TEXT inside
           SQLite; this filter compares parsed UTC datetimes. For the canonical
           ``...+00:00`` spelling the two orders coincide, including against a
           bound carrying microseconds, because ``+`` sorts before ``.``. They
           diverge only for a stamp carrying a different valid offset, and a
           NAIVE stamp is not a divergence at all: ``_parse_timestamp`` refuses
           it, so such a row fails the whole read on the old path and the new
           one alike. Codex ingest writes
           ``entry.timestamp.astimezone(UTC).isoformat()``, always ``+00:00``.
           Measured: 163,424 of 163,424 rows canonical.
        """
        roots = (
            None if source_root_keys is None
            else {key for key in source_root_keys
                  if isinstance(key, str) and key}
        )
        if roots is not None and not roots:
            return ()
        return tuple(
            row for row in by_account.get(account_key, ())
            if start <= row.timestamp < end
            and (roots is None or row.source_root_key in roots)
        )

    # Include unattributed last iff it has cycle/5h/spend evidence.
    unattributed_rows = _slice(
        _lib_accounts.UNATTRIBUTED, accounting_start, accounting_end)
    # Existence is decided over the accounting range so a sentinel holding only
    # older spend keeps its card; the totals below cover the bounded window, so
    # a resolved $0.00 is an honest empty state rather than an absence (#564).
    # The bounded set is a strict subset of the rows already loaded above, so it
    # is derived in memory rather than re-queried on every publish. `timestamp`
    # is normalized to UTC by the reader and the upper bound is already applied,
    # so the two predicates coincide.
    unattributed_window_rows = tuple(
        row for row in unattributed_rows if row.timestamp >= fallback_start
    )
    if (
        unattributed_rows
        or _lib_accounts.UNATTRIBUTED in cycle_by_account
        or _lib_accounts.UNATTRIBUTED in five_hour
    ):
        ordered_keys.append(_lib_accounts.UNATTRIBUTED)
    # #416 §6: population-aware labels, so two Codex accounts that auto-label to
    # one email do not render two identical chips. Collision-only (D5): a
    # non-colliding label is untouched.
    _codex_label_map = _cctally_account.display_label_map(
        context.stats_conn, "codex")

    def _totals(
        account_key: str,
        rows: tuple[object, ...],
        window_signature: object,
    ) -> dict[str, object]:
        row_membership = (
            len(rows),
            None if not rows else int(
                getattr(rows[0], "cache_entry_id", 0) or 0),
            None if not rows else int(
                getattr(rows[-1], "cache_entry_id", 0) or 0),
        )
        signature = (
            population_signature,
            int(account_versions.get(account_key, 0)),
            window_signature,
            row_membership,
            context.display_tz_name,
            context.speed,
        ) if account_versions is not None and population_signature is not None else None
        cached = _CODEX_ACCOUNT_CARD_TOTALS_CACHE.get(account_key)
        _CODEX_ACCOUNT_CARD_TOTALS_CACHE.touch(account_key)
        if signature is not None and cached is not None and cached[0] == signature:
            return cached[1]
        entries = _codex_entries_from_accounting(rows)
        cost = build_codex_daily_view(
            entries, now_utc=context.now_utc, tz_name=context.display_tz_name,
            speed=context.speed,
        ).total_cost_usd if entries else 0.0
        value = {
            "spendUsd": cost,
            "inputTokens": sum(e.input_tokens for e in entries),
            "cachedInputTokens": sum(e.cached_input_tokens for e in entries),
            "outputTokens": sum(e.output_tokens for e in entries),
            "reasoningOutputTokens": sum(e.reasoning_output_tokens for e in entries),
            "totalTokens": sum(e.total_tokens for e in entries),
        }
        if signature is not None:
            global _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS
            admitted = (
                account_key in _CODEX_ACCOUNT_CARD_TOTALS_CACHE
                or (
                    len(_CODEX_ACCOUNT_CARD_TOTALS_CACHE) + 1
                ) * _CODEX_ACCOUNT_CARD_TOTAL_ESTIMATED_BYTES
                <= _CODEX_ACCOUNT_CARD_TOTALS_MAX_BYTES
            )
            if admitted:
                _CODEX_ACCOUNT_CARD_TOTALS_CACHE[account_key] = (signature, value)
            else:
                _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS += 1
        return value

    accounts_wire: list[dict[str, object]] = []
    hero_cycles_wire: list[dict[str, object]] = []
    contributions: list[dict[str, object]] = []
    for key in ordered_keys:
        cyc = cycle_by_account.get(key)
        is_unattributed = key == _lib_accounts.UNATTRIBUTED
        if cyc is not None and not is_unattributed:
            cycle_end = min(accounting_end, cyc.resets_at)
            rows = _slice(
                key, cyc.start_at, cycle_end,
                source_root_keys=cyc.source_root_keys,
            )
            totals = _totals(key, rows, (
                "cycle", cyc.start_at, cyc.resets_at,
                tuple(cyc.source_root_keys)))
        elif is_unattributed:
            totals = _totals(
                key, unattributed_window_rows,
                ("fallback",),
            )
        else:
            # A real account without a live weekly cycle: totals over ONE
            # native cycle width ending now, so this card can be summed into a
            # week-labelled headline without overstating it (#564). No bars or
            # reset, because there is no live cycle to describe.
            rows = _slice(key, fallback_start, accounting_end)
            totals = _totals(
                key, rows, ("fallback",))
        card: dict[str, object] = {
            "accountKey": key,
            "label": _codex_label_map.get(key) or _cctally_account.account_label(context.stats_conn, key),
            "plan": plan_by_key.get(key),
            "active": key in active_keys,
            "weeklyPercent": (
                None if is_unattributed or cyc is None else cyc.used_percent
            ),
            "fiveHourPercent": (None if is_unattributed else five_hour.get(key)),
            "resetsAt": (
                None if is_unattributed or cyc is None
                else cyc.resets_at.astimezone(UTC).isoformat()
            ),
            **totals,
        }
        if is_unattributed:
            card["unattributed"] = True
        elif cyc is not None and cyc.evidence_stale:
            # #360 / #416 closeout: freshness belongs to the account whose
            # resolved cycle supplied the card. The aggregate hero marker
            # cannot speak for a fresh sibling, and staleness is disclosure
            # only — the retained percentage, reset and spend remain useful.
            card["cycleFreshness"] = "stale"
        if is_unattributed or cyc is None:
            # The card's totals came from the bounded fallback rather than a
            # live cycle, so it publishes the exact window it covers. The client
            # reads this key and never infers the case from a null `resetsAt`,
            # which is true of several unrelated states (#564 D3).
            card["spendWindow"] = fallback_window
        accounts_wire.append(card)
        if cyc is not None and not is_unattributed:
            contribution_period = {
                "kind": "native_7_day_cycle",
                "start_at": cyc.start_at.astimezone(UTC).isoformat(),
                "end_at": cyc.resets_at.astimezone(UTC).isoformat(),
            }
        else:
            contribution_period = {
                "kind": "trailing_7_day_cycle",
                "start_at": fallback_start.astimezone(UTC).isoformat(),
                "end_at": context.now_utc.astimezone(UTC).isoformat(),
            }
        contributions.append({
            "account_key": key,
            "cost_usd": totals["spendUsd"],
            "period": contribution_period,
        })
        if cyc is not None and not is_unattributed:
            hero_cycles_wire.append({
                "accountKey": key,
                "window_minutes": cyc.window_minutes,
                "start_at": cyc.start_at.astimezone(UTC).isoformat(),
                "resets_at": cyc.resets_at.astimezone(UTC).isoformat(),
                "used_percent": cyc.used_percent,
                "cost_usd": totals["spendUsd"],
                "total_tokens": totals["totalTokens"],
            })
    for stale_key in set(_CODEX_ACCOUNT_CARD_TOTALS_CACHE) - set(ordered_keys):
        _CODEX_ACCOUNT_CARD_TOTALS_CACHE.pop(stale_key, None)
    return accounts_wire, hero_cycles_wire, {
        "scope": "account_cycles",
        "status": "certified",
        "contributions": tuple(contributions),
    }


_CODEX_ACCOUNT_CARD_TOTALS_CACHE: dict[
    str, tuple[object, dict[str, object]]
] = _ObservedDict()


def _codex_partition_by_account(
    entries: Iterable[object],
) -> dict[str, tuple[object, ...]]:
    """Partition already-loaded Codex accounting rows by their stamped account.

    #416 spec §5.2/§5.3 (review F9/F10). The account axis is added by splitting
    rows that are ALREADY in memory and re-running the SHIPPED builders per
    partition — not by threading an account through `CodexEntry`,
    `QualifiedCodexEntry`'s grouping keys, or the shared aggregator kernels. Two
    consequences, both load-bearing:

    * the merged parent is byte-identical BY CONSTRUCTION, because the parent's
      code path is literally unchanged; and
    * `_aggregate_codex_buckets` accumulates in encounter order and preserves
      first-seen model order plus merged `model_breakdowns`, so ENCOUNTER ORDER
      IS PRESERVED within each partition here. Sorting, or partitioning through
      a set, would move a bucket's `models` order for free.

    `NULL ≡ unattributed` — a row with no stamp lands in the reserved sentinel
    bucket, which stays selectable because after D1 it holds the bulk of Codex
    history.
    """
    buckets: dict[str, list[object]] = {}
    for entry in entries:
        key = str(
            getattr(entry, "account_key", "") or _lib_accounts.UNATTRIBUTED)
        buckets.setdefault(key, []).append(entry)
    return {key: tuple(values) for key, values in buckets.items()}


def _codex_fold_visible_rows(
    entries: Iterable[object],
) -> "tuple[list[CodexEntry], dict[str, tuple[object, ...]], dict[str, tuple[CodexEntry, ...]]]":
    """One encounter-ordered pass producing the parent's and each account's rows.

    #566 §5.1 item 2. Each visible row is adapted to a ``CodexEntry`` exactly
    once and then routed into the merged "All" list and into its owning
    account's list, instead of the parent converting the whole population and
    every child re-converting its own slice.

    This removes exactly the four whole-population re-adaptations the children
    performed, worth about 0.4s of a profiled tick on the maintainer's store.
    It does NOT reduce the 191,225 total calls to
    ``_codex_entries_from_accounting`` that a build makes: 191,220 of them come
    from ``_build_codex_native_weekly_view``, which adapts one entry at a time
    per scope, and this fold does not touch that site.

    Encounter order is preserved in every output, and the ordering matters:
    ``_aggregate_codex_buckets`` accumulates in encounter order and preserves
    first-seen model order, so routing through a set, or sorting, would move a
    bucket's ``models`` order for free. Adaptation is
    1:1 and order-preserving, so each account's list is byte-identical to
    adapting that account's rows on their own — which is what makes the fold a
    reuse of work rather than a change to any builder's arithmetic. The
    shipped builders still run per scope, so the merged parent stays
    byte-identical BY CONSTRUCTION (#416 §5.2 review F9/F10).
    """
    rows = tuple(entries)
    all_entries = _codex_entries_from_accounting(rows)
    rows_by_account: dict[str, list[object]] = {}
    entries_by_account: dict[str, list[CodexEntry]] = {}
    for row, converted in zip(rows, all_entries):
        key = str(
            getattr(row, "account_key", "") or _lib_accounts.UNATTRIBUTED)
        rows_by_account.setdefault(key, []).append(row)
        entries_by_account.setdefault(key, []).append(converted)
    return (
        all_entries,
        {key: tuple(values) for key, values in rows_by_account.items()},
        {key: tuple(values) for key, values in entries_by_account.items()},
    )


_CODEX_VISIBLE_POPULATION_MAX_BYTES = 128 * 1024 * 1024
#: #872 (review F7): every per-account visible version comes from this
#: allocator, which nothing rewinds. `_CODEX_ACCOUNT_CARD_TOTALS_CACHE` keys
#: card totals on these versions, and the two caches are evicted
#: independently; a reconstruction that restarted at one would re-issue a
#: version a surviving card-total entry still holds and serve its old spend.
_CODEX_VISIBLE_ACCOUNT_VERSIONS = itertools.count(1)
_CODEX_VISIBLE_POPULATION_CACHE: dict[str, object] = _ObservedDict()
_CODEX_ACCOUNT_CARD_TOTALS_MAX_BYTES = 256 * 1024
_CODEX_ACCOUNT_CARD_TOTAL_ESTIMATED_BYTES = 1024
_CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS = 0


def _codex_population_order_key(entry: object) -> tuple[object, ...]:
    """The accounting carrier's canonical encounter order (#582)."""
    return (
        getattr(entry, "timestamp"),
        str(getattr(entry, "source_root_key", "")),
        str(getattr(entry, "conversation_key", "")),
        int(getattr(entry, "cache_entry_id", 0) or 0),
    )


def _codex_visible_population_estimated_bytes(
    rows: Iterable[object], entries: Iterable[CodexEntry], account_count: int,
) -> int:
    """Conservative retained-reference estimate for the one-generation memo.

    Strings and immutable row values are already retained by the accounting
    carrier or shared by the adapter cache.  This estimate charges both object
    shells, four dict/tuple references per row, and per-account container
    overhead.  It is deliberately stable and cheap enough to compute only on a
    cold population; its role is a hard admission bound, not heap profiling.
    """
    row_values = tuple(rows)
    adapted_values = tuple(entries)
    return (
        sum(sys.getsizeof(row) for row in row_values)
        + sum(sys.getsizeof(entry) for entry in adapted_values)
        + (len(row_values) * 8 * 4)
        + (int(account_count) * 1024)
        + 4096
    )


def codex_visible_population_cache_stats() -> Mapping[str, object]:
    """Observed size/fallback counters for both new source caches."""
    return MappingProxyType({
        "estimatedBytes": int(
            _CODEX_VISIBLE_POPULATION_CACHE.get("estimated_bytes", 0)),
        "maxBytes": _CODEX_VISIBLE_POPULATION_MAX_BYTES,
        "entryCount": int(
            _CODEX_VISIBLE_POPULATION_CACHE.get("entry_count", 0)),
        "fallbackCount": int(
            _CODEX_VISIBLE_POPULATION_CACHE.get("fallback_count", 0)),
        "accountCardEstimatedBytes": (
            len(_CODEX_ACCOUNT_CARD_TOTALS_CACHE)
            * _CODEX_ACCOUNT_CARD_TOTAL_ESTIMATED_BYTES
        ),
        "accountCardMaxBytes": _CODEX_ACCOUNT_CARD_TOTALS_MAX_BYTES,
        "accountCardEntryCount": len(_CODEX_ACCOUNT_CARD_TOTALS_CACHE),
        "accountCardFallbackCount": _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS,
    })


def _cached_codex_visible_rows(
    rows: tuple[object, ...],
    *,
    changed_old: tuple[object, ...],
    changed_new: tuple[object, ...],
    semantic_signature: object,
) -> "tuple[Sequence[CodexEntry], dict[str, tuple[object, ...]], dict[str, tuple[CodexEntry, ...]], dict[str, int]]":
    """Reuse the immutable visible population, updating only dirty accounts.

    The durable accounting ledger supplies exact old/new path populations.  A
    clean generation therefore returns the prior fold without visiting a row;
    a dirty generation adapts only ``changed_new`` and rebuilds only accounts
    named by either side of that delta.  The merged encounter order is restored
    from the authoritative accounting tuple by integer-id lookup, so downstream
    floating-point accumulation order remains byte-identical.

    Rows without a durable positive id and populations above the byte budget
    take the cold path and are not retained.  Both are complete invalidations,
    never partial reuse.
    """
    state = _CODEX_VISIBLE_POPULATION_CACHE
    prior_fallbacks = int(state.get("fallback_count", 0))
    reusable = (
        state.get("signature") == semantic_signature
        and isinstance(state.get("rows_by_id"), dict)
        and isinstance(state.get("entries_by_id"), dict)
        and all(int(getattr(row, "cache_entry_id", 0) or 0) > 0 for row in rows)
        and all(int(getattr(row, "cache_entry_id", 0) or 0) > 0
                for row in (*changed_old, *changed_new))
    )
    if reusable and not changed_old and not changed_new:
        state.touch("entries")
        return (
            # The RETAINED TUPLE, not a copy of it. `list(state["entries"])`
            # here rebuilt a 222,932-element list on every clean tick on the
            # measurement corpus, and no consumer mutates what this returns.
            # The three per-account maps beside it are keyed by account, so
            # copying them costs a handful of slots and keeps the state's own
            # mappings out of a caller's hands.
            state["entries"],
            dict(state["rows_by_account"]),
            dict(state["entries_by_account"]),
            dict(state["account_versions"]),
        )

    if not reusable:
        entries, rows_by_account, entries_by_account = _codex_fold_visible_rows(rows)
        estimated_bytes = _codex_visible_population_estimated_bytes(
            rows, entries, len(rows_by_account))
        if (
            estimated_bytes > _CODEX_VISIBLE_POPULATION_MAX_BYTES
            or any(int(getattr(row, "cache_entry_id", 0) or 0) <= 0 for row in rows)
        ):
            state.clear()
            state.update({
                "fallback_count": prior_fallbacks + 1,
                "estimated_bytes": 0,
                "entry_count": 0,
            })
            return entries, rows_by_account, entries_by_account, {}
        entry_by_id = {
            int(getattr(row, "cache_entry_id")): entry
            for row, entry in zip(rows, entries)
        }
        state.clear()
        state.update({
            "signature": semantic_signature,
            "entries": tuple(entries),
            "rows_by_id": {
                int(getattr(row, "cache_entry_id")): row for row in rows
            },
            "entries_by_id": entry_by_id,
            "rows_by_account": dict(rows_by_account),
            "entries_by_account": dict(entries_by_account),
            "account_versions": {
                key: next(_CODEX_VISIBLE_ACCOUNT_VERSIONS)
                for key in rows_by_account},
            "estimated_bytes": estimated_bytes,
            "entry_count": len(rows),
            "account_count": len(rows_by_account),
            "fallback_count": prior_fallbacks,
        })
        return entries, rows_by_account, entries_by_account, dict(
            state["account_versions"])

    rows_by_id = dict(state["rows_by_id"])
    entries_by_id = dict(state["entries_by_id"])
    rows_by_account = dict(state["rows_by_account"])
    entries_by_account = dict(state["entries_by_account"])
    account_versions = dict(state["account_versions"])
    estimated_bytes = int(state.get("estimated_bytes", 0))
    prior_account_count = int(state.get("account_count", len(rows_by_account)))
    affected: set[str] = set()
    old_ids: set[int] = set()
    for row in changed_old:
        row_id = int(getattr(row, "cache_entry_id"))
        old_ids.add(row_id)
        affected.add(str(
            getattr(row, "account_key", "") or _lib_accounts.UNATTRIBUTED))
        prior_entry = entries_by_id.get(row_id)
        estimated_bytes -= (
            sys.getsizeof(row)
            + (0 if prior_entry is None else sys.getsizeof(prior_entry))
            + (8 * 4)
        )
        rows_by_id.pop(row_id, None)
        entries_by_id.pop(row_id, None)
    converted_new = _codex_entries_from_accounting(changed_new)
    for row, converted in zip(changed_new, converted_new):
        row_id = int(getattr(row, "cache_entry_id"))
        key = str(
            getattr(row, "account_key", "") or _lib_accounts.UNATTRIBUTED)
        affected.add(key)
        estimated_bytes += (
            sys.getsizeof(row) + sys.getsizeof(converted) + (8 * 4)
        )
        rows_by_id[row_id] = row
        entries_by_id[row_id] = converted

    for key in affected:
        retained_rows = [
            row for row in rows_by_account.get(key, ())
            if int(getattr(row, "cache_entry_id")) not in old_ids
        ]
        retained_entries = {
            int(getattr(entry, "cache_entry_id")): entry
            for entry in entries_by_account.get(key, ())
            if int(getattr(entry, "cache_entry_id")) not in old_ids
        }
        for row, converted in zip(changed_new, converted_new):
            if str(getattr(row, "account_key", "") or
                   _lib_accounts.UNATTRIBUTED) == key:
                retained_rows.append(row)
                retained_entries[int(getattr(row, "cache_entry_id"))] = converted
        retained_rows.sort(key=_codex_population_order_key)
        if retained_rows:
            rows_by_account[key] = tuple(retained_rows)
            entries_by_account[key] = tuple(
                retained_entries[int(getattr(row, "cache_entry_id"))]
                for row in retained_rows
            )
        else:
            rows_by_account.pop(key, None)
            entries_by_account.pop(key, None)
        account_versions[key] = next(_CODEX_VISIBLE_ACCOUNT_VERSIONS)

    try:
        entries = tuple(
            entries_by_id[int(getattr(row, "cache_entry_id"))] for row in rows
        )
    except KeyError:
        # An inconsistent delta must fail closed to the exact cold fold.
        state.clear()
        return _cached_codex_visible_rows(
            rows,
            changed_old=rows,
            changed_new=rows,
            semantic_signature=semantic_signature,
        )
    estimated_bytes += max(0, len(rows_by_account) - prior_account_count) * 1024
    estimated_bytes = max(0, estimated_bytes)
    if estimated_bytes > _CODEX_VISIBLE_POPULATION_MAX_BYTES:
        state.clear()
        state.update({
            "fallback_count": prior_fallbacks + 1,
            "estimated_bytes": 0,
            "entry_count": 0,
        })
    else:
        state.clear()
        state.update({
            "signature": semantic_signature,
            "entries": entries,
            "rows_by_id": rows_by_id,
            "entries_by_id": entries_by_id,
            "rows_by_account": rows_by_account,
            "entries_by_account": entries_by_account,
            "account_versions": account_versions,
            "estimated_bytes": estimated_bytes,
            "entry_count": len(rows),
            "account_count": len(rows_by_account),
            "fallback_count": prior_fallbacks,
        })
    return entries, rows_by_account, entries_by_account, account_versions


_CODEX_ACCOUNT_SCOPE_CACHE: dict[
    str, tuple[object, dict[str, object]]
] = _ObservedDict()


@dataclass(frozen=True)
class _CodexDerivedCoherence:
    """#872: the population every delta-advanced derived Codex cache reflects.

    `name` is the visible-population name the whole derived layer was last
    advanced to, or `None` when that cannot be stated; `account_keys` is
    every account whose per-account derived state was built since the last
    discard. ONE immutable value under ONE key, so the two are written,
    journaled, charged and evicted together and can never disagree.
    """

    name: tuple | None
    account_keys: frozenset


_CODEX_DERIVED_COHERENCE_KEY = "state"
_CODEX_DERIVED_COHERENCE: dict[str, _CodexDerivedCoherence] = _ObservedDict()


def _codex_derived_coherence() -> _CodexDerivedCoherence:
    """The current record; an absent or evicted slot names nothing."""
    record = _CODEX_DERIVED_COHERENCE.get(_CODEX_DERIVED_COHERENCE_KEY)
    if isinstance(record, _CodexDerivedCoherence):
        return record
    return _CodexDerivedCoherence(None, frozenset())


def _clear_derived_view_cache(cache, *, keep_retained: bool) -> None:
    """Clear one derived view cache, keeping its retained projection
    store (#862 §1 F3.9 Q9) when ``keep_retained``."""
    if not keep_retained or _RETAINED_PROJECTION_KEY not in cache:
        cache.clear()
        return
    for key in tuple(cache):
        if key != _RETAINED_PROJECTION_KEY:
            del cache[key]


@_owner_cache_section
def reset_codex_account_scope_cache(*, keep_counters: bool = False,
                                    keep_retained: bool = False) -> None:
    """Discard every delta-advanced derived Codex cache and the #872 record.

    The complete derived reset: a test/process reset, the metadata-incomplete
    fold's reset, and — with `keep_counters=True` — #872's G1 discard, which
    runs in production on every base mismatch. G1 must not zero the
    cumulative fallback counters `bin/cctally-snapshot-measure` reads (the
    card-totals fallbacks and the visible population's `fallback_count`), so
    it keeps them; the caches themselves are discarded either way.

    `keep_retained` keeps the retained projected report and session stores
    (#862 §1 F3.9 Q9). They hold no delta-advanced state, certify every reuse
    against the build's own population, and are what a projected build
    reuses across publications, so neither G1's discard nor the covered
    build's exit retires them; every other caller discards them too.
    """
    global _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS
    visible_fallbacks = int(
        _CODEX_VISIBLE_POPULATION_CACHE.get("fallback_count", 0) or 0)
    _CODEX_ACCOUNT_SCOPE_CACHE.clear()
    _CODEX_VISIBLE_POPULATION_CACHE.clear()
    if keep_counters and visible_fallbacks:
        # The over-size shape `_cached_codex_visible_rows` already writes:
        # counters only, nothing reusable.
        _CODEX_VISIBLE_POPULATION_CACHE.update({
            "fallback_count": visible_fallbacks,
            "estimated_bytes": 0,
            "entry_count": 0,
        })
    _CODEX_ACCOUNT_CARD_TOTALS_CACHE.clear()
    if not keep_counters:
        _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS = 0
    _CODEX_ENTRY_ADAPTER_CACHE.clear()
    _CODEX_PROJECT_LABEL_CACHE.clear()
    _CODEX_PERIOD_VIEW_CACHE.clear()
    _CODEX_WEEKLY_VIEW_CACHE.clear()
    _clear_derived_view_cache(_CODEX_CACHE_REPORT_ROWS,
                              keep_retained=keep_retained)
    _clear_derived_view_cache(_CODEX_SESSION_VIEW_CACHE,
                              keep_retained=keep_retained)
    _CODEX_PROJECT_WIRE_CACHE.clear()
    _CODEX_DERIVED_COHERENCE.clear()


def _codex_cycle_index_cost_inputs(context: "DashboardReadContext") -> dict:
    """The cost inputs every Codex cycle stamp names (#1050 spec 4.7): this
    read's cache handle and resolved speed, and — when the build computed it
    for its own signature — the `codex_stats_digest` that admits the index's
    process memo."""
    stats_identity = context.stats_identity
    return {
        "cache_conn": context.cache_conn,
        "speed": context.speed,
        "stats_digest": (
            stats_identity[0] if stats_identity is not None else None),
    }


def _codex_child_time_legs(
    account_observations: Iterable[object], now_utc: dt.datetime,
) -> tuple[int, int]:
    """The time-only legs of one focused child's signature (#888 S2 §5.4).

    A capped-selection deadline can rebuild the Codex source with this
    account's observations unchanged, yet its child would no longer render the
    same: a future-dated capture may have become baseline-eligible (V4), or
    one of its 5-hour blocks may have ended (W2). Both are monotone in time on
    an unchanged observation tuple, so two counts tell every such transition
    apart without putting the raw clock into the key:

    * how many observations are captured at or before ``now_utc`` (the
      resolver's ``captured_at <= now`` eligibility);
    * how many window boundaries ``now_utc`` has passed, over the account's
      observation windows: each nominal start ``start_at <= now_utc`` and each
      reset ``resets_at <= now_utc``, on exactly the boundaries
      ``_quota_wire``'s ``is_active = start_at <= now_utc < resets_at`` reads
      (``build_blocks``: the canonical anchor, and that minus the window).
    """
    now_utc = now_utc.astimezone(UTC)
    eligible = 0
    windows: set[tuple[dt.datetime, dt.datetime]] = set()
    for observation in account_observations:
        if observation.captured_at <= now_utc:
            eligible += 1
        resets_at = observation.canonical_resets_at.astimezone(UTC)
        windows.add((
            resets_at - dt.timedelta(
                minutes=observation.identity.window_minutes),
            resets_at,
        ))
    passed = sum(
        (start_at <= now_utc) + (resets_at <= now_utc)
        for start_at, resets_at in windows
    )
    return eligible, passed


def _codex_child_five_hour_rows(
    stats_conn: sqlite3.Connection, *, cycle: CodexCycleBoundary,
    account_key: str,
) -> tuple[tuple, ...]:
    """The stored 5-hour rows one account child is built from (#1074).

    A leg of the child's reuse signature: these rows can change while every
    other leg holds. The still-``unattributed`` ones are in it because the
    child's cycle index admits them (`_codex_five_hour_rows`). Every column
    that index or the 5-hour list reads is named, the table's unique key
    first, so the rows sort in Python and no two compare past it.
    """
    roots = tuple(sorted({str(root) for root in cycle.source_root_keys}))
    if not roots:
        return ()
    assert_projection_readable(stats_conn)
    return tuple(sorted(tuple(row) for row in stats_conn.execute(
        "SELECT source_root_key, account_key, logical_limit_key, "
        "observed_slot, window_minutes, resets_at_utc, nominal_start_at_utc, "
        "limit_id, limit_name, first_observed_at_utc, last_observed_at_utc, "
        "current_percent "
        "FROM quota_window_blocks WHERE source='codex' AND window_minutes=300 "
        "AND orphaned_at IS NULL "
        f"AND source_root_key IN ({','.join('?' for _ in roots)}) "
        "AND account_key IN (?, ?) "
        "AND unixepoch(nominal_start_at_utc) <= ? "
        "AND unixepoch(resets_at_utc) >= ?",
        (*roots, account_key, _lib_accounts.UNATTRIBUTED,
         math.ceil(cycle.resets_at.timestamp()),
         math.floor(cycle.start_at.timestamp())))))


def _codex_account_scopes_wire(
    context: DashboardReadContext,
    *,
    account_keys: Iterable[str],
    quota_observations: Iterable[object],
    cycle_by_account: Mapping[str, "CodexCycleBoundary"],
    visible_accounting_entries: Iterable[object],
    visible_rows_by_account: "Mapping[str, tuple[object, ...]] | None" = None,
    visible_entries_by_account: "Mapping[str, tuple[CodexEntry, ...]] | None" = None,
    #: #862 F3: the aggregate views' populations per account (a projected
    #: capture's compact rollup units); default the visible partitions.
    aggregate_rows_by_account: "Mapping[str, tuple[object, ...]] | None" = None,
    aggregate_entries_by_account: "Mapping[str, tuple[CodexEntry, ...]] | None" = None,
    #: Whether each child's cache report is handed only its own 14 days.
    cache_report_sliced: bool = False,
    active_roots: Iterable[str],
    accounting_end: dt.datetime,
    metadata_incomplete: bool,
    conversation_metadata: Mapping[tuple[str, str], Mapping[str, object]],
    #: #845 §4.4/§4.5. The per-conversation decisions of the partial
    #: generation, and whether the conversation-metadata read itself failed.
    #: Both default to the healthy shape so a direct caller that has neither
    #: keeps today's behaviour.
    conversation_identity_metadata: "Mapping[tuple[str, str, str], Mapping[str, object]]" = (
        MappingProxyType({})),
    conversation_metadata_failed: bool = False,
    #: §4.6 rule 1: a transient generation publishes NO Codex project rows on
    #: any child either, so a focused account cannot show rows the parent is
    #: withholding.
    metadata_transient: bool = False,
    alerts: Iterable[Mapping[str, object]],
    budget_milestones: Iterable[Mapping[str, object]],
    projected_budget_milestones: Iterable[Mapping[str, object]],
    budget_cost_events_by_account: Mapping[str, tuple[tuple[dt.datetime, float], ...]],
    private_session_labels: dict[str, str],
    hero_failure: bool = False,
    dirty_accounts: Iterable[str] = (),
    scope_signature: object | None = None,
    project_population_signature: tuple | None = None,
    changed_old_by_account: Mapping[str, tuple[CodexEntry, ...]] | None = None,
    changed_new_by_account: Mapping[str, tuple[CodexEntry, ...]] | None = None,
    changed_old_rows_by_account: Mapping[str, tuple[object, ...]] | None = None,
    changed_new_rows_by_account: Mapping[str, tuple[object, ...]] | None = None,
    captured_breakdowns: "Mapping[tuple[object, ...], tuple[tuple, tuple]] | None" = None,
    #: #862 §1 F3.9 Q9: a projected build's retention context; each child's
    #: report and sessions reuse the retained components under it.
    retention: "_CodexRetention | None" = None,
    #: #1074: receives every 5-hour window a child publishes a row for, the
    #: reused children's included, so the merged list neither repeats one nor
    #: counts its entries again.
    published_windows_out: "list[_CodexFiveHourWindow] | None" = None,
) -> dict[str, dict[str, object]]:
    """The per-account CHILDREN of the merged Codex read model (spec §5.3).

    Caller must gate on `provider_is_decorated(stats_conn, "codex")` — this
    builds nothing for a <=1-real-account install, so the whole surface is ABSENT
    rather than present-and-empty and the envelope stays byte-identical (R8).

    Each child mirrors the parent's own key shape (`periods` / `sessions` /
    `projects` / `cache_report` / `budget` / `quota` / `alerts`) so one client
    selector can return a structurally identical object for "All accounts" (the
    parent) and for a focused account (its child). Nothing is summed on the
    client: §5.3 established that scalar summation cannot reconstruct `models` /
    `model_breakdowns` and that weekly `used_pct` / `dollar_per_pct` are not
    additive at all.

    `is_empty` is the explicit empty state from §6 and acceptance criterion 2 —
    an account with no evidence renders blank rather than the PREVIOUS account's
    numbers, which is the literal reported symptom.

    Every read a child reaches that is NOT already covered by the in-memory
    partition is account-scoped explicitly (#416 Slice 3A review B1/B2/B3):
    `_codex_weekly_periods`, `_quota_wire`, `codex_quota_breakdown` (its block
    boundary AND its accounting), the 5h correlation load, and the cycle index.
    A read that filters by root, time or slot but not by account is the defect
    CLASS this section exists to close — `quota_window_blocks` and
    `quota_window_snapshots` both carry two rows when two accounts share one
    physical root.
    """
    visible = tuple(visible_accounting_entries)
    observations = tuple(quota_observations)
    # #566 §5.1 item 2: the caller folded the visible rows once and hands both
    # partitions down. Re-deriving them here is retained only for direct
    # callers (tests, the source-detail reader) that have no fold to share.
    if visible_rows_by_account is None or visible_entries_by_account is None:
        _all, visible_rows_by_account, visible_entries_by_account = (
            _codex_fold_visible_rows(visible)
        )
    partition = visible_rows_by_account
    entries_partition = visible_entries_by_account
    aggregate_partition = (
        partition if aggregate_rows_by_account is None
        else aggregate_rows_by_account)
    aggregate_entries_partition = (
        entries_partition if aggregate_entries_by_account is None
        else aggregate_entries_by_account)
    obs_partition: dict[str, list[object]] = {}
    for observation in observations:
        obs_partition.setdefault(
            observation.identity.account_key, []).append(observation)
    alert_rows = tuple(alerts)
    budget_rows = tuple(budget_milestones)
    projected_rows = tuple(projected_budget_milestones)
    roots = tuple(active_roots)
    dirty_account_keys = {str(key) for key in dirty_accounts}
    changed_old_by_account = changed_old_by_account or {}
    changed_new_by_account = changed_new_by_account or {}
    changed_old_rows_by_account = changed_old_rows_by_account or {}
    changed_new_rows_by_account = changed_new_rows_by_account or {}

    def _for_account(
        key: str, windows: "tuple[_CodexFiveHourWindow, ...]",
    ) -> dict[str, object]:
        rows = partition.get(key, ())
        account_observations = tuple(obs_partition.get(key, ()))
        entries = list(entries_partition.get(key, ()))
        aggregate_rows = aggregate_partition.get(key, ())
        aggregate_entries = list(aggregate_entries_partition.get(key, ()))
        cycle = cycle_by_account.get(key)
        sessions_view = (
            build_rooted_codex_session_view(
                rows, now_utc=context.now_utc,
                tz_name=context.display_tz_name, speed=context.speed,
            )
            if metadata_incomplete else _cached_codex_session_view(
                entries,
                changed_old=changed_old_rows_by_account.get(key, ()),
                changed_new=changed_new_rows_by_account.get(key, ()),
                cache_key=("account", key),
                semantic_signature=scope_signature,
                now_utc=context.now_utc,
                tz_name=context.display_tz_name, speed=context.speed,
                retention=retention,
            )
        )
        quota = _quota_read_model(
            context, account_observations, accounting_entries=aggregate_rows,
            account_key=key,
            # #429 §4.4: this wire is only ever reached under decoration — the
            # caller gates the whole `account_scopes` surface on it.
            decorated=True,
            captured_breakdowns=captured_breakdowns,
            weekly_cycle=cycle, publish_weekly_selection=True,
        )
        # Each decorated child owns the only honest cycle index for that
        # account. Reusing a merged parent index here would render account A's
        # milestone HISTORY on account B's hero. The index is derivable from
        # the child's own `CodexCycleBoundary` plus `stats_conn`; no cycle =>
        # `()`, an honest empty state, never another account's ledger.
        cycle_index: tuple = ()
        if cycle is not None and not hero_failure:
            try:
                cycle_index = tuple(
                    sys.modules["cctally"].build_codex_cycle_index(
                        context.stats_conn, identity=cycle,
                        now_utc=context.now_utc, account_key=key,
                        **_codex_cycle_index_cost_inputs(context),
                    )
                )
            except sqlite3.Error:
                _note_codex_read_failure("week-index", key)
                cycle_index = ()
        quota = {
            **quota,
            "blocks": _quota_wire(
                context.stats_conn, accounting_entries=aggregate_rows,
                cycle=cycle,
                now_utc=context.now_utc,
                display_tz_name=context.display_tz_name,
                account_key=key, decorated=True, windows=windows,
            ),
            "cycle_index": cycle_index,
        }
        return {
            # An account is empty when it owns neither accounting rows nor quota
            # evidence. Both axes matter: a brand-new account can carry a live
            # quota window with no spend yet, and a retired one the reverse.
            "is_empty": not rows and not account_observations,
            "periods": {
                "daily": _period_wire(_cached_codex_period_view(
                    aggregate_entries,
                    changed_old=changed_old_by_account.get(key, ()),
                    changed_new=changed_new_by_account.get(key, ()),
                    kind="daily", cache_key=("account", key),
                    semantic_signature=scope_signature,
                    now_utc=context.now_utc, tz_name=context.display_tz_name,
                    speed=context.speed,
                )),
                "monthly": _period_wire(_cached_codex_period_view(
                    aggregate_entries,
                    changed_old=changed_old_by_account.get(key, ()),
                    changed_new=changed_new_by_account.get(key, ()),
                    kind="monthly", cache_key=("account", key),
                    semantic_signature=scope_signature,
                    now_utc=context.now_utc, tz_name=context.display_tz_name,
                    speed=context.speed,
                )),
                "weekly": _period_wire(_cached_codex_native_weekly_view(
                    context.stats_conn, aggregate_rows,
                    changed_old=changed_old_rows_by_account.get(key, ()),
                    changed_new=changed_new_rows_by_account.get(key, ()),
                    cache_key=("account", key),
                    semantic_signature=scope_signature,
                    source_root_keys=roots,
                    active_cycle=cycle, now_utc=context.now_utc,
                    display_tz_name=context.display_tz_name, speed=context.speed,
                    account_key=key,
                )),
            },
            "sessions": _session_wire(
                sessions_view, metadata=conversation_metadata,
                private_labels=private_session_labels,
                # Each child computes the set over its OWN partition, so a
                # child whose entries carry no unattributed identity on a
                # shared path keeps that path's session project.
                unattributed_paths=(
                    codex_unattributed_paths(
                        rows, conversation_identity_metadata)
                    if metadata_incomplete else frozenset()
                ),
            ),
            "projects": (
                _partial_projects_wire((), {})
                if metadata_transient
                else _partial_projects_wire(rows, conversation_identity_metadata)
                if metadata_incomplete else _cached_projects_wire(
                    context, account_observations, rows,
                    changed_old=changed_old_rows_by_account.get(key, ()),
                    changed_new=changed_new_rows_by_account.get(key, ()),
                    accounting_end=accounting_end,
                    cache_key=("account", key),
                    semantic_signature=scope_signature,
                    population_signature=project_population_signature,
                )
            ),
            "cache_report": _codex_cache_report_wire(
                _codex_time_slice(rows, context.now_utc - dt.timedelta(days=14))
                if cache_report_sliced else rows,
                metadata=conversation_metadata,
                by_accounting_identity=(
                    conversation_identity_metadata if metadata_incomplete
                    else None),
                withhold_projects=conversation_metadata_failed,
                now_utc=context.now_utc,
                display_tz_name=context.display_tz_name, speed=context.speed,
                anomaly_threshold_pp=context.cache_report_anomaly_threshold_pp,
                cache_key=("account", key),
                changed_old=changed_old_rows_by_account.get(key, ()),
                changed_new=changed_new_rows_by_account.get(key, ()),
                semantic_signature=scope_signature,
                retention=retention,
            ),
            "budget": {
                **_codex_budget_status_domain(
                    context, aggregate_rows,
                    cost_events=budget_cost_events_by_account.get(key, ()),
                    account_key=key,
                ),
                "milestones": tuple(_codex_account_scoped_rows(budget_rows, key)),
                "projected": tuple(_codex_account_scoped_rows(projected_rows, key)),
            },
            "quota": quota,
            "alerts": {
                "rows": tuple(_codex_account_scoped_rows(alert_rows, key)),
                "actual_thresholds": context.codex_quota_actual_thresholds,
                "projected_thresholds": context.codex_quota_projected_thresholds,
            },
        }

    # #416 Slice 3A review B4. The requested key set comes from the stats
    # `accounts` REGISTRY (the hero cards) while the two partitions above key
    # off the DATA (`codex_session_entries.account_key` and each observation's
    # identity). Cache/stats drift — a stats rebuild that has not re-registered
    # an account, or a key stamped by a newer binary — therefore left rows in a
    # bucket with NO scope, so the union of the children was silently LESS than
    # the parent with no warning. Residual data keys become scopes of their own:
    # nothing is folded into `unattributed` (that would misattribute a KNOWN
    # key, which D1 forbids) and nothing is dropped. Such a scope has no hero
    # card, so it is simply not chip-selectable until the registry catches up —
    # a safe degrade, never a silent loss.
    #
    # #416 closeout F2: the durable projection is the THIRD axis. Those two
    # partitions cover only the rows this build loaded, and both loads are
    # bounded (`DASHBOARD_QUOTA_RECENT_DAYS` / `DASHBOARD_QUOTA_OBSERVATION_-
    # LIMIT`, and the visible accounting window) while `quota_window_blocks`
    # retains its account stamp indefinitely. A key that survives only there —
    # an older cycle, or a cache pruned behind a retained projection — was in no
    # bucket at all, which is B4's own failure on the axis B4 missed.
    ordered_keys = list(dict.fromkeys(str(key) for key in account_keys))
    residual_keys = sorted(
        (set(partition) | set(obs_partition) | _codex_block_account_keys(
            context.stats_conn, roots)) - set(ordered_keys)
    )
    result: dict[str, dict[str, object]] = {}
    live_keys = ordered_keys + residual_keys
    for key in live_keys:
        account_observations = tuple(obs_partition.get(key, ()))
        cycle = cycle_by_account.get(key)
        windows: tuple[_CodexFiveHourWindow, ...] = ()
        block_rows: object = ()
        if cycle is not None:
            try:
                windows = _codex_five_hour_windows(
                    context.stats_conn, cycle=cycle, now_utc=context.now_utc,
                    account_key=key, decorated=True,
                    observations=account_observations)
                block_rows = _codex_child_five_hour_rows(
                    context.stats_conn, cycle=cycle, account_key=key)
            except sqlite3.Error:
                _note_codex_read_failure("blocks", key)
                # Equal to no signature, so no earlier child is served either.
                block_rows = object()
        account_metadata = tuple(
            (identity, conversation_metadata.get(identity))
            for identity in sorted({
                (
                    str(getattr(row, "source_root_key", "")),
                    str(getattr(row, "source_path", "")),
                )
                for row in partition.get(key, ())
            })
        )
        signature = (
            scope_signature,
            account_observations,
            cycle,
            # #1074: the stored 5-hour rows, and what they elect at this clock.
            block_rows,
            windows,
            account_metadata,
            tuple(_codex_account_scoped_rows(alert_rows, key)),
            tuple(_codex_account_scoped_rows(budget_rows, key)),
            tuple(_codex_account_scoped_rows(projected_rows, key)),
            budget_cost_events_by_account.get(key, ()),
            context.codex_budget,
            context.codex_quota_actual_thresholds,
            context.codex_quota_projected_thresholds,
            context.cache_report_anomaly_threshold_pp,
            metadata_incomplete,
            hero_failure,
            # #888 S2 (spec §5.4, V4/W2): what time alone changes in this
            # child, counted rather than clocked, so a deadline rebuild that
            # leaves this account's rows unchanged still rebuilds a child
            # whose eligibility or block activity moved.
            _codex_child_time_legs(account_observations, context.now_utc),
            # #1222: a durable crossing can be written a tick after the
            # reading that caused it, with every other leg unchanged.
            tuple(
                item for item in (captured_breakdowns or {}).items()
                if item[0][0] == key),
        )
        cached = _CODEX_ACCOUNT_SCOPE_CACHE.get(key)
        _CODEX_ACCOUNT_SCOPE_CACHE.touch(key)
        if (
            scope_signature is not None
            and key not in dirty_account_keys
            and cached is not None
            and cached[0] == signature
        ):
            value = result[key] = cached[1]
        else:
            value = result[key] = _for_account(key, windows)
            # #1179: a child missing a failed read's rows is never served
            # again.
            if scope_signature is not None and key not in (
                    _CODEX_READ_FAILURES.get() or ()):
                _CODEX_ACCOUNT_SCOPE_CACHE[key] = (signature, value)
        if published_windows_out is not None:
            published = {row["key"] for row in value["quota"]["blocks"]}
            published_windows_out.extend(
                window for window in windows if window.key in published)
    for stale_key in set(_CODEX_ACCOUNT_SCOPE_CACHE) - set(live_keys):
        _CODEX_ACCOUNT_SCOPE_CACHE.pop(stale_key, None)
    return result


def _codex_block_account_keys(
    stats_conn: sqlite3.Connection, roots: Iterable[str],
) -> set[str]:
    """Every account stamped on a retained Codex block over ``roots`` (#416 F2).

    Scoped to the child-visible cycle roots, so an unrelated root's account
    cannot manufacture a scope. `quota_window_blocks.account_key` is NOT NULL
    DEFAULT `unattributed`, and the `or UNATTRIBUTED` is belt-and-suspenders for
    a store written before that default landed. A read failure degrades to the
    two in-memory axes rather than failing the whole child build.
    """
    root_keys = tuple(dict.fromkeys(str(root) for root in roots))
    if not root_keys:
        return set()
    placeholders = ",".join("?" for _ in root_keys)
    with _read_group(stats_conn):
        assert_projection_readable(stats_conn)
        try:
            rows = stats_conn.execute(
                "SELECT DISTINCT account_key FROM quota_window_blocks "
                "WHERE source='codex' AND orphaned_at IS NULL "
                f"AND source_root_key IN ({placeholders})",
                root_keys,
            ).fetchall()
        except sqlite3.Error:
            # The merged Blocks list is the union of the children's, so it is
            # what an undiscovered child is missing from.
            _note_codex_read_failure("blocks")
            return set()
    return {str(row[0] or _lib_accounts.UNATTRIBUTED) for row in rows}


def _codex_account_scoped_rows(
    rows: Iterable[Mapping[str, object]], account_key: str,
) -> list[Mapping[str, object]]:
    """Rows this account owns, PLUS the vendor-wide ``*`` rows (spec §5.4).

    A vendor-wide budget crossing is not attributable to one account, so hiding
    it under focus would silently drop a real alert. It stays visible and keeps
    its ``account_key == "*"`` so the client can label it as vendor-wide rather
    than as this account's.
    """
    return [
        row for row in rows
        if row.get("account_key") in (account_key, _CODEX_VENDOR_WIDE_ACCOUNT)
    ]


_CODEX_VENDOR_WIDE_ACCOUNT = "*"


def claude_account_roster(
    stats_conn: sqlite3.Connection,
) -> "tuple[tuple[str, str], ...]":
    """``(account_key, display label)`` of every Claude account the dashboard
    lists, in its order: the registry's, then the unattributed bucket iff it
    retained a usage or a cost snapshot. The one ordering the account cards
    and the per-account Current Week children (#960) share."""
    import _cctally_account
    keys = [r["account_key"]
            for r in _cctally_account.load_accounts(stats_conn, "claude")]
    if stats_conn.execute(
        "SELECT 1 FROM weekly_usage_snapshots WHERE account_key=? "
        "LIMIT 1",
        (_lib_accounts.UNATTRIBUTED,),
    ).fetchone() is not None or stats_conn.execute(
        "SELECT 1 FROM weekly_cost_snapshots WHERE account_key=? LIMIT 1",
        (_lib_accounts.UNATTRIBUTED,),
    ).fetchone() is not None:
        keys.append(_lib_accounts.UNATTRIBUTED)
    labels = _cctally_account.display_label_map(stats_conn, "claude")
    return tuple(
        (key, labels.get(key)
         or _cctally_account.account_label(stats_conn, key))
        for key in keys)


def _claude_accounts_wire(
    stats_conn: sqlite3.Connection,
    *,
    now_utc: dt.datetime,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Per-account Claude hero cards (#341 Task 4, Ruling C).

    Symmetric with ``_codex_accounts_wire``: the caller gates on
    ``provider_is_decorated(stats_conn, "claude")`` (>1 REAL account, R8), so a
    <=1-real-account install builds nothing and its envelope stays byte-identical
    on BOTH goldens. Each card carries
    ``{accountKey, label, plan, active, weeklyPercent, fiveHourPercent, resetsAt,
    spendUsd, unattributed?}`` drawn from the ALREADY-account-scoped stats
    snapshots (``weekly_usage_snapshots``/``weekly_cost_snapshots`` both hold
    ``account_key`` — Section 6 scope matrix), taking each account's latest
    captured row as its current-cycle state. spendUsd is the snapshotted weekly
    cost (the ``report`` semantics), account-scoped. The unattributed bucket
    renders last, dimmed/totals-only, iff it has any retained snapshot.
    """
    import _cctally_account
    active_keys = _cctally_account.resolve_active_account_keys()
    reg = _cctally_account.load_accounts(stats_conn, "claude")
    plan_by_key = {r["account_key"]: r.get("plan_type") for r in reg}

    def _latest_usage(key: str):
        # SPLIT PER AXIS (#769 S11, #824). This card publishes both axes, so
        # one row cannot serve it: the weekly figure comes from the latest
        # GENUINELY OBSERVED row and the five-hour figure from the latest row
        # of either kind, which is the held one whenever a weekly-clamped tick
        # carried a fresher five-hour reading.
        #
        # An earlier pass kept this held-inclusive, reasoning that a held row's
        # weekly value is the same account's latest genuine reading because the
        # fold copies it from a basis selected by account and week. That is
        # true of every row this binary writes, so the two queries agree in
        # production — but the browser gate rendered a divergent held row and
        # the card showed 91% beside a trend panel and an alert that both said
        # 63%, on one screen. The split is what stops that copy from being
        # load-bearing, which is the same reason every other weekly consumer
        # excludes held rows rather than trusting it.
        #
        # The five-hour figure is the account's newest five-hour READING
        # (#825/#832 spec 4.7 revision 7, the one shared selection): a retired
        # replica or a weekly-only reading can be the newest row and carries
        # no five-hour value, so "the latest row" is not the latest reading.
        weekly = stats_conn.execute(
            "SELECT weekly_percent, week_end_at "
            "FROM weekly_usage_snapshots WHERE account_key=? "
            "  AND weekly_observation_held = 0 "
            "ORDER BY captured_at_utc DESC LIMIT 1",
            (key,),
        ).fetchone()
        five_hour = latest_five_hour_reading(stats_conn, account_key=key)
        return (
            None if weekly is None else weekly[0],
            None if five_hour is None else five_hour.percent,
            None if weekly is None else weekly[1],
        )

    def _latest_cost(key: str):
        row = stats_conn.execute(
            "SELECT cost_usd, week_start_at, week_end_at "
            "FROM weekly_cost_snapshots WHERE account_key=? "
            "ORDER BY captured_at_utc DESC LIMIT 1",
            (key,),
        ).fetchone()
        if row is None or row[0] is None:
            return 0.0, None, "account_cost_unresolved"
        try:
            start = dt.datetime.fromisoformat(str(row[1]).replace("Z", "+00:00"))
            end = dt.datetime.fromisoformat(str(row[2]).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return float(row[0]), None, "account_cycle_unresolved"
        if (
            start.tzinfo is None or start.utcoffset() is None
            or end.tzinfo is None or end.utcoffset() is None
            or start >= end
        ):
            return float(row[0]), None, "account_cycle_unresolved"
        start_at = start.astimezone(UTC).isoformat().replace("+00:00", "Z")
        end_at = end.astimezone(UTC).isoformat().replace("+00:00", "Z")
        contribution = {
            "account_key": key,
            "cost_usd": float(row[0]),
            "period": {
                "kind": "subscription_week",
                "start_at": start_at,
                "end_at": end_at,
            },
        }
        return float(row[0]), contribution, None

    cards: list[dict[str, object]] = []
    contributions: list[dict[str, object]] = []
    unresolved_causes: set[str] = set()
    for key, label in claude_account_roster(stats_conn):
        is_unattributed = key == _lib_accounts.UNATTRIBUTED
        weekly_pct, five_hour_pct, resets_at = _latest_usage(key)
        spend_usd, contribution, unresolved_cause = _latest_cost(key)
        if contribution is None:
            unresolved_causes.add(
                unresolved_cause or "account_reconciliation_failed")
        else:
            contributions.append(contribution)
        card: dict[str, object] = {
            "accountKey": key,
            "label": label,
            "plan": plan_by_key.get(key),
            "active": key in active_keys,
            "weeklyPercent": None if is_unattributed else weekly_pct,
            "fiveHourPercent": None if is_unattributed else five_hour_pct,
            "resetsAt": None if is_unattributed else resets_at,
            "spendUsd": spend_usd,
        }
        if is_unattributed:
            card["unattributed"] = True
        if contribution is not None:
            period = contribution["period"]
            card["spendWindow"] = {
                "kind": "subscription-week",
                "startAt": period["start_at"],
                "endAt": period["end_at"],
            }
        cards.append(card)
    certificate: dict[str, object] = {
        "scope": "account_cycles",
        "status": "unresolved" if unresolved_causes else "certified",
        "contributions": tuple(contributions),
    }
    if unresolved_causes:
        certificate["cause"] = (
            "account_cost_unresolved"
            if "account_cost_unresolved" in unresolved_causes
            else "account_cycle_unresolved"
        )
    return cards, certificate


def _codex_ingest_backlog_wire(
    cache_conn: sqlite3.Connection,
) -> "dict[str, object] | None":
    """The hook's budgeted-ingest backlog, or ``None`` when there is none.

    Public #5 spec §5. Additive and OMITTED ENTIRELY at zero, so the normal
    payload stays byte-identical for every install whose Codex history is
    already ingested — which is nearly all of them, nearly all the time.

    It deliberately does NOT touch ``availability`` or ``freshness``. Those are
    read by a long and explicitly non-exhaustive list of gates, and degrading a
    shared signal for a domain-local condition is a failure this project has
    already hit; the client renders "history still loading" from this field
    without any shared axis moving.

    Any read or shape failure degrades to ``None``. The record is a health
    signal, not evidence, and a hand-edited one must never be able to fail the
    envelope build.
    """
    try:
        row = cache_conn.execute(
            "SELECT value FROM cache_meta WHERE key = ? LIMIT 1",
            ("codex_ingest_backlog",),
        ).fetchone()
    except sqlite3.DatabaseError:
        return None
    if not row or not row[0]:
        return None
    try:
        record = json.loads(str(row[0]))
        files = int(record["files"])
        pending_bytes = int(record["bytes"])
    except (ValueError, TypeError, KeyError):
        return None
    if files <= 0:
        return None
    since = record.get("since")
    return {
        "files": files,
        "bytes": pending_bytes,
        "since": None if since is None else str(since),
    }


def _codex_source_caches() -> tuple[dict, ...]:
    """Every process cache a Codex source build reuses across builds.

    ONE definition, so the set the build checkpoints and the set a cold
    reference discards cannot drift apart. A cold reference that discards only
    some of them compares two partly-warm builds and calls the second cold
    (#583 S5 criterion 10).
    """
    return (
        _CODEX_QUOTA_OBSERVATION_CACHE,
        _CODEX_PERIOD_VIEW_CACHE,
        _CODEX_CACHE_REPORT_ROWS,
        _CODEX_SESSION_VIEW_CACHE,
        _CODEX_PROJECT_LABEL_CACHE,
        _CODEX_PROJECT_WIRE_CACHE,
        _CODEX_ENTRY_ADAPTER_CACHE,
        _CODEX_VISIBLE_POPULATION_CACHE,
        _CODEX_ACCOUNT_CARD_TOTALS_CACHE,
        _CODEX_WEEKLY_VIEW_CACHE,
        _CODEX_ACCOUNT_SCOPE_CACHE,
        _CODEX_DERIVED_COHERENCE,
    )


# ── the retained-byte ownership graph (#769 S6 T2a, #716 Task B) ───────────
#
# The retained-size oracle counts a shared object identity ONCE across
# everything it walks. A sum of per-cache charges only agrees with that if each
# shared payload has exactly one cache carrying its charge, so the graph below
# names that cache for every payload the Codex source caches repeat.
#
# Three payload classes are shared, and each has one owner:
#
#   accounting rows (`QualifiedCodexEntry`, `RootedCodexAccountingEntry`) are
#     retained by `_lib_snapshot_cache._CODEX_ACCOUNTING_CACHE_STATE` and are
#     BORROWED by every cache here. That state is charged by the snapshot
#     cache's own accelerator, which is a separate owner with its own ceiling;
#     charging the rows here as well would count one population twice.
#
#   adapted `CodexEntry` values are OWNED by `_CODEX_ENTRY_ADAPTER_CACHE`,
#     which is where they are constructed and keyed by durable row id, and are
#     borrowed by the visible-population fold and every view built from it.
#
#   labelled row copies (`replace(row, display_label=...)`) are OWNED by
#     `_CODEX_PROJECT_LABEL_CACHE`. They are the same class as an accounting
#     row and cannot be told apart by type, so that owner names its borrowed
#     rows BY IDENTITY out of the entry it is charging.
#
# A cache whose charge is `None` is SELF-REPORTED: it already maintains an
# incremental byte estimate of its own, and a second charge computed here would
# be the same number derived twice. Those readers are named beside the owner.
#
# WHAT THE TOTAL IS, AND WHAT IT IS NOT. It is the sum of twelve DECLARED
# CHARGES. It is not a measurement of process memory, and
# `_CODEX_SOURCE_ACCELERATOR_MAX_BYTES` is not a cap on process memory: it is a
# budget over these charges, and the charges depart from the retained graph in
# both directions.
#
# UPWARD, and bounded. A charge is computed per entry, so two entries of the
# SAME owner that share an ordinary string — a model name, a session id, both
# of which the view models carry through by reference — pay for it twice, where
# one walk of the whole graph would pay once. The predicate is type-based and
# cannot see that a `str` belongs to a row. This direction errs toward evicting
# early, which is the safe direction for a budget. The three delta-advanced
# owners that retain the history (session, period and weekly views) are
# charged by component (`_IncrementalComponentCharge`, #862 §1 F3.3), so two
# rows of ONE entry that share such a string pay for it twice as well.
#
# DOWNWARD, and NOT bounded. FOUR owners are charged in CLOSED FORM rather
# than by a walk, deliberately, because walking them would make an ordinary
# tick proportional to the whole population again — which is the cost this
# tranche exists to remove. `_charge_adapter_entry` charges two shells and a
# float, `_charge_project_wire_entry` charges the group containers and not the
# rows inside them, and `_visible_population_owner_bytes` charges four
# references per indexed row rather than anything the fold reaches. Each is a
# reasoned decision and each understates. Nothing in this file bounds by how
# much, so a comparison of the total against the ceiling cannot be read as a
# statement about how much memory the caches hold.
#
# `CODEX_SOURCE_CHARGE_FIDELITY` below is what makes the split checkable, and
# `tests/test_source_cache_ownership.py` holds the WALKED owners to a two-sided
# band against one walk of their own cache — the upper half is what caught the
# adapter walking its row's strings once per row — while asserting only the
# upper bound for the three closed-form owners and asserting that the
# closed-form set is exactly the three named here.


def _is_codex_accounting_row(obj) -> bool:
    """Is this a payload the accounting carrier retains and charges?"""
    return isinstance(obj, (QualifiedCodexEntry, RootedCodexAccountingEntry))


def _is_borrowed_codex_payload(obj) -> bool:
    """Accounting rows and adapted entries, both charged by another owner."""
    return isinstance(
        obj,
        (QualifiedCodexEntry, RootedCodexAccountingEntry, CodexEntry),
    )


def _charge_borrowing_payloads(_key, value) -> int:
    """Charge one entry's own structure, never a payload another owner holds."""
    return retained_size_bytes(value, borrowed=_is_borrowed_codex_payload)


def _is_charge_component(obj) -> bool:
    """A retained component the delta-advanced caches carry forward by
    identity (#862 §1 F3.3): a rendered row or view (a dataclass instance)
    or a group container (a tuple or list of borrowed payloads, the session,
    period and weekly groups that hold every entry of the history). A
    replacement entry reuses the unchanged ones, so their charge is kept
    rather than walked again.

    The cache report is not charged by component: it retains the 14-day
    window, not the history, and its per-entry namespaces and per-day rows
    share their attribute names, model and project strings and small
    integers with one another, so charging them one by one paid those
    objects once per component (measured at 1.68 and 1.07 times a walk of
    the whole cache), past the bound the ownership graph holds a walked
    owner to. It keeps ``_charge_borrowing_payloads`` for its cold entries.
    Its retained projected store (#862 §1 F3.9 Q9) is charged by its own
    components instead (`_charge_cache_report_entry`): each account-day
    shard owns copies of the strings and amounts it holds, so no two
    components share what a component walk pays for."""
    kind = type(obj)
    if hasattr(kind, "__dataclass_fields__"):
        return not isinstance(obj, type)
    return _is_payload_group(obj)


def _is_payload_group(obj) -> bool:
    """A group container of borrowed payloads (a view cache's groups: every
    member is an accounting row or adapted entry, by construction)."""
    kind = type(obj)
    return ((kind is tuple or kind is list) and bool(obj)
            and _is_borrowed_codex_payload(obj[0]))


def _component_charge(value, *, known=None):
    """One entry's charge as components (#862 §1 F3.3), and its components.

    The charge is the entry's own structure down to its components, walked
    once (shared references counted once), plus each distinct component's
    own charge: the component walked on its own down to the components it
    holds, borrowed payloads excluded. An ordinary object two components
    share (a model name, a small integer) is therefore paid by each, the
    UPWARD residual the ownership graph already declares for two entries
    that share a string. ``known`` maps a component's id to its retained
    record ``[component, bytes, holders, nested ids]``; a known component's
    charge and nested components are read from it instead of walked, which
    is what makes a replacement cost its changed components only.

    Returns ``(bytes, {id: (component, bytes, nested ids)})`` over the
    entry's closure of components."""
    def collecting(into):
        def hook(obj) -> bool:
            if _is_borrowed_codex_payload(obj):
                return True
            if _is_charge_component(obj):
                into.setdefault(id(obj), obj)
                return True
            return False
        return hook

    found: dict[int, object] = {}
    total = retained_size_bytes(value, borrowed=collecting(found))
    closure: dict[int, tuple] = {}
    queue = list(found.items())
    while queue:
        object_id, component = queue.pop()
        if object_id in closure:
            continue
        record = None if known is None else known.get(object_id)
        if record is not None and record[0] is component:
            component_bytes, nested_ids = record[1], record[3]
            nested = [(nested_id, known[nested_id][0])
                      for nested_id in nested_ids]
        elif _is_payload_group(component):
            # Its members are borrowed, so its charge is its own shell and
            # references (the ``opaque`` seam's rule), in constant time: a
            # changed group of a long session is not walked member by
            # member.
            component_bytes = sys.getsizeof(component)
            nested, nested_ids = [], ()
        else:
            inner: dict[int, object] = {}
            component_bytes = retained_size_bytes(
                component, borrowed=collecting(inner))
            nested = list(inner.items())
            nested_ids = tuple(inner)
        closure[object_id] = (component, component_bytes, nested_ids)
        total += component_bytes
        queue.extend(nested)
    return total, closure


class _IncrementalComponentCharge:
    """The accelerator charge of a delta-advanced cache, kept incrementally
    (#862 §1 F3.3, D-TC3 Q3).

    ``_charge_borrowing_payloads`` walked every entry whole at every write.
    The session, period and weekly view caches replace an entry on every
    changed Codex version with a value that carries its unchanged rows
    and groups forward by identity, so that walk revisited every unchanged
    component (3.9 M walk steps per fold at current size). This charge is
    ``_component_charge``: the entry's own structure is walked, and each
    component is charged once, when it is first retained, and released when
    the last entry holding it is replaced or removed (its final release).
    Its records hold the component strongly, so an id is never reused while
    it is charged. Borrowed payloads stay their owner's; F1.5's legacy
    publication ledger is separate and unchanged.

    The mixin calls it as the owner's charge for an insertion or a
    replacement, which acquires the new value's components before it
    releases the old value's, and calls ``release`` when a key is removed
    and ``release_all`` when the cache is cleared."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        #: id -> [component, bytes, holders, nested ids]
        self._components: dict[int, list] = {}
        #: key -> the ids of its entry's components
        self._held: dict[object, tuple[int, ...]] = {}

    def __call__(self, key, value) -> int:
        with self._lock:
            try:
                total, closure = _component_charge(
                    value, known=self._components)
            except BaseException:
                self.release(key)
                raise
            for object_id, (component, component_bytes, nested_ids) in (
                    closure.items()):
                record = self._components.get(object_id)
                if record is None or record[0] is not component:
                    record = [component, component_bytes, 0, nested_ids]
                    self._components[object_id] = record
                record[2] += 1
            self._release_ids(self._held.get(key, ()))
            self._held[key] = tuple(closure)
            return total

    def _release_ids(self, ids) -> None:
        for object_id in ids:
            record = self._components.get(object_id)
            if record is None:
                continue
            record[2] -= 1
            if record[2] <= 0:
                del self._components[object_id]

    def release(self, key) -> None:
        with self._lock:
            self._release_ids(self._held.pop(key, ()))

    def release_all(self) -> None:
        with self._lock:
            self._held.clear()
            self._components.clear()

    def retained_components(self) -> "dict[int, tuple[object, int]]":
        """``{id: (component, holders)}``, for verification."""
        with self._lock:
            return {object_id: (record[0], record[2])
                    for object_id, record in self._components.items()}


class _SessionViewCharge(_IncrementalComponentCharge):
    """The session view owner's charge: the retained projected store's own
    component charge (#862 §1 F3.9 Q9), or a cold entry's incremental
    component charge."""

    def __call__(self, key, value) -> int:
        if isinstance(value, _RetainedSessions):
            self.release(key)
            return _retained_sessions_bytes(value)
        return super().__call__(key, value)


def _charge_adapter_entry(_key, value) -> int:
    """`(source_row, CodexEntry)` — the row is borrowed, the entry is owned.

    The charge is CLOSED FORM rather than a walk, and the reason is that the
    adapted entry shares every string it has with the row beside it: the
    adapter builds each field with `str(x)`, and `str` on a `str` returns the
    same object. Walking the entry would therefore charge the accounting
    carrier's strings to this cache once per adapted row — a systematic double
    charge proportional to the whole population, which is the failure this
    graph exists to prevent. What the entry actually owns is its own shell, the
    pair holding it, and the one float `float(entry.cost_usd)` constructs.
    """
    total = sys.getsizeof(value) + sys.getsizeof(value[1])
    cost = getattr(value[1], "cost_usd", None)
    if cost is not None:
        total += sys.getsizeof(cost)
    return total


def _charge_project_label_entry(_key, value) -> int:
    """Container shells, plus one shell and one label string per copy.

    A labelled copy is `replace(row, display_label=...)`, so every field except
    `display_label` is the SAME object as the borrowed row's. Charging it by a
    walk would descend into fields the accounting carrier owns; charging the
    copy's own shell and its one new string is both exact and constant per row.
    """
    total = sys.getsizeof(value)
    total += retained_size_bytes(
        value.get("pairs", frozenset()), borrowed=_is_borrowed_codex_payload)
    total += retained_size_bytes(
        value.get("labels", {}), borrowed=_is_borrowed_codex_payload)
    total += retained_size_bytes(
        value.get("label_counts") or {}, borrowed=_is_borrowed_codex_payload)
    total += retained_size_bytes(
        value.get("population_signature") or (),
        borrowed=_is_borrowed_codex_payload)
    # The labelled tuple holds the SAME copies the `entries` map does, so only
    # its own shell is owed here; charging its members would pay twice.
    total += sys.getsizeof(value.get("labeled") or ())
    entries = value.get("entries") or {}
    total += sys.getsizeof(entries)
    for _raw, labelled in entries.values():
        total += sys.getsizeof(labelled) + 8 * 2
        label = getattr(labelled, "display_label", None)
        if label is not None:
            total += sys.getsizeof(label)
    return total


def _charge_project_wire_entry(_key, value) -> int:
    """`(signature, wire)` — both owned; borrowed payloads are excluded."""
    signature, wire = value[0], value[1]
    return (
        sys.getsizeof(value)
        + retained_size_bytes(signature, borrowed=_is_borrowed_codex_payload)
        + retained_size_bytes(wire, borrowed=_is_borrowed_codex_payload)
    )


#: How faithfully each owner's declared charge tracks what one walk of that
#: owner's own cache would reach. `walked` means the charge descends the entry
#: and departs from a whole-graph walk only by the shared-string residual
#: described above. `closed-form` means the charge is a constant-per-entry
#: formula that DELIBERATELY UNDERSTATES, with no stated bound on the gap; the
#: value beside the name is why that trade was taken.
#:
#: The budget is compared against a sum that includes the three closed-form
#: owners, so the budget is a heuristic over declared charges rather than a cap
#: on memory. Adding a fourth closed-form owner without adding it here is a
#: test failure, which is the only reason this constant exists.
CODEX_SOURCE_CHARGE_FIDELITY = MappingProxyType({
    "quota_observations": "walked",
    "period_views": "walked",
    "cache_report_rows": "walked",
    "session_views": "walked",
    "project_labels": (
        "closed-form: the labelled copies' shells and their one new label "
        "string each, because a labelled copy is `replace(row, "
        "display_label=...)` and every other field is the borrowed row's own "
        "object"),
    "project_wire": "walked",
    "entry_adapters": (
        "closed-form: two object shells and one float, because the adapted "
        "entry shares every string with the row beside it and walking it "
        "would charge the accounting carrier's strings once per adapted row"),
    "visible_population": (
        "closed-form: four references per indexed row, one container per "
        "account and the state mapping, because every payload the fold "
        "indexes is charged by the owner that constructed it"),
    "account_card_totals": "walked",
    "weekly_views": "walked",
    "account_scopes": "walked",
    "derived_coherence": "walked",
})


@dataclass(frozen=True)
class _CodexCacheOwner:
    """One declared owner in the retained-byte graph."""

    name: str
    cache: object
    charge: object
    reader: object
    owns: str
    borrows: str
    #: Whether this owner's keys are independently rebuildable buckets. An
    #: indivisible owner is evicted whole, because its keys are the internal
    #: fields of one result rather than separate results.
    indivisible: bool = False
    #: Per-key byte reader for a SELF-REPORTED owner that keeps its own ledger
    #: beside the mapping. Without it every one of that owner's keys reported
    #: zero bytes to the eviction sort, so the byte weighting was meaningless
    #: there and `bucket_bytes > budget` could never fire for it.
    entry_reader: object = None
    #: The whole eviction, for an owner whose byte ledger lives beside the
    #: mapping under its own lock. Popping the key and adjusting the ledger in
    #: two steps crosses that lock's discipline; this runs both inside it.
    evict_fn: object = None

    def retained_bytes(self) -> int:
        if self.reader is not None:
            return int(self.reader())
        return int(getattr(self.cache, "retained_owner_bytes", 0))

    def entry_bytes(self, key) -> int:
        """This owner's charge for one key, however that owner keeps it."""
        if self.entry_reader is not None:
            return int(self.entry_reader(key))
        if self.reader is not None:
            # An indivisible self-reported owner is one bucket, so the whole
            # owner IS the entry the budget is deciding about.
            return self.retained_bytes()
        return int(getattr(self.cache, "_cache_entry_bytes", {}).get(key, 0))

    def evict(self, key) -> None:
        if self.evict_fn is not None:
            self.evict_fn(key)
            return
        self.cache.pop(key, None)

    def evict_all(self) -> int:
        removed = len(self.cache)
        for key in tuple(self.cache):
            self.evict(key)
        return removed


def _quota_observation_owner_bytes() -> int:
    with _CODEX_QUOTA_OBSERVATION_CACHE_LOCK:
        return int(_CODEX_QUOTA_OBSERVATION_CACHE_BYTES)


def _quota_observation_entry_bytes(key) -> int:
    """One memoized quota window's charge, out of the memo's own ledger."""
    with _CODEX_QUOTA_OBSERVATION_CACHE_LOCK:
        return int(_CODEX_QUOTA_OBSERVATION_CACHE_SIZES.get(key, 0))


def _quota_observation_evicted(key) -> None:
    """Evict one memoized window, mapping and byte ledger together.

    This memo predates the ownership graph and keeps its sizes beside the
    mapping rather than inside the mixin, so an eviction that only popped the
    key would leave its byte total standing and the budget would never come
    back inside the ceiling. BOTH steps run under the memo's own lock, because
    `_codex_quota_observations_memoized` does its `get`, `popitem` and
    `__setitem__` under that lock: popping outside it and adjusting the ledger
    inside it afterwards leaves a window in which a concurrent memo write sees
    a mapping and a byte total that disagree.
    """
    global _CODEX_QUOTA_OBSERVATION_CACHE_BYTES
    with _CODEX_QUOTA_OBSERVATION_CACHE_LOCK:
        _CODEX_QUOTA_OBSERVATION_CACHE.pop(key, None)
        _CODEX_QUOTA_OBSERVATION_CACHE_BYTES -= (
            _CODEX_QUOTA_OBSERVATION_CACHE_SIZES.pop(key, 0))
        if _CODEX_QUOTA_OBSERVATION_CACHE_BYTES < 0:
            _CODEX_QUOTA_OBSERVATION_CACHE_BYTES = 0


def _visible_population_owner_bytes() -> int:
    """The fold's OWN containers and references, never its borrowed payloads.

    `_codex_visible_population_estimated_bytes` is this cache's admission
    meter, and it deliberately charges the shell of every row and every adapted
    entry so that the 128 MiB cap it guards is a bound on the whole fold. Those
    shells are charged elsewhere in the ownership graph — the rows by the
    accounting carrier, the adapted entries by the adapter cache — so reusing
    that number here would pay for one population twice. The remaining terms of
    the same formula are exactly the fold's own share: four references per
    indexed row, one per-account container, and the state mapping itself.
    """
    state = _CODEX_VISIBLE_POPULATION_CACHE
    if state.get("signature") is None:
        return 0
    return (
        int(state.get("entry_count", 0)) * 8 * 4
        + int(state.get("account_count", 0)) * 1024
        + 4096
    )


def _declare_codex_source_cache_owners() -> tuple[_CodexCacheOwner, ...]:
    """Bind each cache to its charge, in the order `_codex_source_caches` lists.

    Declared as a function rather than as a literal so the binding happens
    after every cache object exists, and so the ordering assertion below is
    evaluated once at import: an owner list that has drifted from the
    checkpointed set is a desynchronised byte total, not a cosmetic mismatch.
    """
    owners = (
        _CodexCacheOwner(
            "quota_observations", _CODEX_QUOTA_OBSERVATION_CACHE, None,
            _quota_observation_owner_bytes,
            owns="the frozen quota observations it memoizes",
            borrows="nothing",
            entry_reader=_quota_observation_entry_bytes,
            evict_fn=_quota_observation_evicted,
        ),
        _CodexCacheOwner(
            "period_views", _CODEX_PERIOD_VIEW_CACHE,
            _IncrementalComponentCharge(), None,
            owns="the rendered daily/monthly view models",
            borrows="accounting rows and adapted entries",
        ),
        _CodexCacheOwner(
            "cache_report_rows", _CODEX_CACHE_REPORT_ROWS,
            _charge_cache_report_entry, None,
            owns="the rendered cache-report rows, and the retained projected "
                 "report's shards and days (#862 F3.9 Q9)",
            borrows="accounting rows and adapted entries",
        ),
        _CodexCacheOwner(
            "session_views", _CODEX_SESSION_VIEW_CACHE,
            _SessionViewCharge(), None,
            owns="the rendered session view models, and the retained "
                 "projected session groups (#862 F3.9 Q9)",
            borrows="accounting rows and adapted entries",
        ),
        _CodexCacheOwner(
            "project_labels", _CODEX_PROJECT_LABEL_CACHE,
            _charge_project_label_entry, None,
            owns="the labelled row copies and the label map",
            borrows="the raw accounting rows, named by identity",
        ),
        _CodexCacheOwner(
            "project_wire", _CODEX_PROJECT_WIRE_CACHE,
            _charge_project_wire_entry, None,
            owns="the rendered project wire and the population name it was "
                 "built for (#872 removed the retained group splice)",
            borrows="nothing; borrowed payloads are excluded from its charge",
        ),
        _CodexCacheOwner(
            "entry_adapters", _CODEX_ENTRY_ADAPTER_CACHE,
            _charge_adapter_entry, None,
            owns="the adapted CodexEntry values",
            borrows="the source accounting row beside each one",
        ),
        _CodexCacheOwner(
            "visible_population", _CODEX_VISIBLE_POPULATION_CACHE, None,
            _visible_population_owner_bytes,
            owns="the fold's own containers and references",
            borrows="every accounting row and adapted entry it indexes",
            # Its keys are the internal fields of ONE ordered population, not
            # separate results. See
            # `CODEX_VISIBLE_POPULATION_INDIVISIBLE_REASON`.
            indivisible=True,
        ),
        _CodexCacheOwner(
            "account_card_totals", _CODEX_ACCOUNT_CARD_TOTALS_CACHE,
            _charge_borrowing_payloads, None,
            owns="one finalized totals mapping per account",
            borrows="nothing, though the borrowing charge is used so a future "
                    "payload cannot silently be charged twice",
        ),
        _CodexCacheOwner(
            "weekly_views", _CODEX_WEEKLY_VIEW_CACHE,
            _IncrementalComponentCharge(), None,
            owns="the rendered native weekly view models",
            borrows="accounting rows and adapted entries",
        ),
        _CodexCacheOwner(
            "account_scopes", _CODEX_ACCOUNT_SCOPE_CACHE,
            _charge_borrowing_payloads, None,
            owns="the finalized per-account scope mappings",
            borrows="accounting rows and adapted entries",
        ),
        _CodexCacheOwner(
            "derived_coherence", _CODEX_DERIVED_COHERENCE,
            _charge_borrowing_payloads, None,
            owns="the one immutable record naming the population every "
                 "delta-advanced derived cache reflects",
            borrows="nothing",
        ),
    )
    caches = _codex_source_caches()
    if tuple(owner.cache for owner in owners) != caches:
        raise RuntimeError(
            "the retained-byte ownership graph does not describe the "
            "checkpointed cache set")
    for owner in owners:
        owner.cache._cache_owner_name = owner.name
        owner.cache._cache_owner_charge = owner.charge
    return owners


_CODEX_SOURCE_CACHE_OWNERS = _declare_codex_source_cache_owners()


def codex_source_retained_bytes() -> int:
    """The twelve Codex source caches' DECLARED CHARGES, summed.

    Read it as "what these caches say they cost", not as "how much memory
    these caches hold". THREE of the twelve are charged in closed form and
    understate without a stated bound — see `CODEX_SOURCE_CHARGE_FIDELITY` —
    so this figure is the input to a heuristic budget rather than a
    measurement of the retained graph.

    Maintained at mutation, so this is a read rather than a traversal. It
    replaced a background worker that walked two full container copies of the
    whole cache set once per generation: on the sealed 222,888-row measurement
    corpus that walk visited over eleven million objects across one run and
    never once completed a generation, so the only verdict it ever published
    was the over-budget sentinel that cleared every cache at once.
    """
    return sum(owner.retained_bytes() for owner in _CODEX_SOURCE_CACHE_OWNERS)


#: The budget the declared charges are held to. NOT a bound on process memory:
#: it is compared against `codex_source_retained_bytes()`, three of whose
#: twelve terms are closed-form under-charges with no stated bound on the gap.
#: See `CODEX_SOURCE_CHARGE_FIDELITY`.
_CODEX_SOURCE_ACCELERATOR_MAX_BYTES = 768 * 1024 * 1024
_CODEX_SOURCE_ACCELERATOR_MAX_ENTRIES = 500_000
_CODEX_SOURCE_ACCELERATOR_STATS_LOCK = threading.Lock()
_CODEX_SOURCE_ACCELERATOR_ESTIMATED_BYTES = 0
_CODEX_SOURCE_ACCELERATOR_ENTRY_COUNT = 0
_CODEX_SOURCE_ACCELERATOR_EVICTIONS = 0
_CODEX_SOURCE_ACCELERATOR_FALLBACKS = 0
_CODEX_SOURCE_ACCELERATOR_MEASURED_GENERATION = -1
_CODEX_SOURCE_ACCELERATOR_MEASUREMENT_ERRORS = 0
#: Entries refused at the write because one of them alone exceeds the whole
#: budget. Counted separately from `_CODEX_SOURCE_ACCELERATOR_FALLBACKS`, which
#: counts an admission pass that found an oversized bucket already resident.
_CODEX_SOURCE_ACCELERATOR_ADMISSION_REFUSALS = 0
#: Evict to this fraction of the budget rather than to the budget itself, so a
#: permanently above-budget population is not one entry over again on the very
#: next build and paying a full candidate pass over every resident key on every
#: tick. The margin buys the headroom that lets
#: `enforce_codex_source_accelerator_bounds` take its early return instead.
_CODEX_SOURCE_ACCELERATOR_LOW_WATER = 0.9
#: …and it applies ONLY above this many resident entries. The margin exists to
#: avoid an O(resident) pass per tick; below this the pass is already cheap, and
#: evicting past the budget there would discard buckets that fit for no gain —
#: which is a worse trade, not a smaller one.
_CODEX_SOURCE_ACCELERATOR_LOW_WATER_MIN_ENTRIES = 1024
_CODEX_SOURCE_MEMORY_COMPLETION_LOCK = None


def set_codex_source_memory_completion_lock(lock) -> None:
    """Retained no-op: there is no longer a background verifier to bind.

    The dashboard binds this at startup and unbinds it at shutdown. It existed
    to let a background retained-size walk evict an over-budget generation
    under the publisher's own lock without waiting for another tick. That walk
    is gone, so the completion it serialized no longer exists and the function
    stays only to keep the dashboard's startup and shutdown paths in shape.

    WHAT IS NOT SERIALIZED ANY MORE, stated rather than implied. Admission now
    runs inline at the end of whichever build finished, and there are two
    builders: the synchronized dashboard tick and the share render on an HTTP
    request thread (`bin/_cctally_dashboard_share.py`). So a share render's
    admission pass can evict entries a concurrent dashboard fold is about to
    read. The consequence is an unnecessary MISS and never a wrong answer —
    every miss rebuilds from the current immutable accounting generation — but
    it is a real behaviour difference from binding the publisher's lock, and
    "there is no completion to serialize" was true of the deleted worker rather
    than of the two builders.
    """


def shutdown_codex_source_memory_worker() -> None:
    """Retained no-op: see `set_codex_source_memory_completion_lock`.

    Shutdown used to have to cancel and join a walk that could be seconds from
    finishing. There is no thread to stop, so there is nothing that can fail to
    stop, and this raises nothing.
    """


def _mark_codex_source_accelerators_clean() -> None:
    global _CODEX_SOURCE_ACCELERATOR_DIRTY
    with _CODEX_SOURCE_ACCELERATOR_DIRTY_LOCK:
        _CODEX_SOURCE_ACCELERATOR_DIRTY = False


#: The one cap this tranche leaves all-or-nothing, and why. Recorded rather
#: than quietly segmented, because a partition that buys nothing is worse than
#: an admitted limit: it looks like degradation and behaves like a clear.
CODEX_VISIBLE_POPULATION_INDIVISIBLE_REASON = (
    "The visible-population fold's product is ONE ordered population, "
    "reconstructed by integer-id lookup over `entries_by_id` so that "
    "downstream floating-point accumulation order stays byte-identical. A "
    "partial index fails that lookup, and the fold already falls closed to a "
    "complete cold rebuild when it does, so evicting some accounts costs the "
    "same rebuild as clearing the state and loses the eviction bookkeeping as "
    "well. Segmenting it needs the fold restructured to produce per-account "
    "populations that compose, which is a change to what it emits rather than "
    "to how much of it is kept."
)


def _evict_codex_source_buckets(caches) -> tuple[int, bool]:
    """Evict byte-weighted least-recently-used buckets until within budget.

    Returns `(evicted_entries, saw_an_indivisible_oversized_bucket)`.

    Eleven of the twelve caches are keyed by stable semantic units —
    `("account", key)`, `("parent",)`, a project identity, a session identity,
    a physical row id, the #872 coherence record's single key — so those keys
    ARE the buckets and no new partition is needed. The visible population is
    declared indivisible and is evicted whole; see
    `CODEX_VISIBLE_POPULATION_INDIVISIBLE_REASON`.

    Cold buckets go first and everything else stays resident, which is what
    makes an above-cap steady state rebuild only what it lost. Clearing all
    the caches, which is what this replaced, made a population permanently
    above a cap rebuild and discard on every generation: measured on the sealed
    #786 v3 `current` corpus, one run cleared 222,932 entries at a stroke.

    A bucket that alone exceeds the whole budget cannot be split further and is
    computed WITHOUT admission: it is dropped and counted as a fallback, rather
    than sitting above the ceiling or taking the rest of the cache with it.
    """
    owners = _CODEX_SOURCE_CACHE_OWNERS
    budget = int(_CODEX_SOURCE_ACCELERATOR_MAX_BYTES)
    max_entries = int(_CODEX_SOURCE_ACCELERATOR_MAX_ENTRIES)
    total = int(codex_source_retained_bytes())
    count = sum(len(cache) for cache in caches)
    if total <= budget and count <= max_entries:
        return 0, False
    # Evict PAST the ceiling, to a low-water mark. Stopping exactly at the
    # budget leaves the next build one entry over it again, and every tick then
    # pays the candidate build below over every resident key — 222,932 of them
    # on the measurement corpus. Freeing headroom instead lets the early return
    # above answer the next several ticks for twelve integer reads.
    if count >= int(_CODEX_SOURCE_ACCELERATOR_LOW_WATER_MIN_ENTRIES):
        low_water = min(
            budget, int(budget * _CODEX_SOURCE_ACCELERATOR_LOW_WATER))
        low_water_entries = min(
            max_entries, int(max_entries * _CODEX_SOURCE_ACCELERATOR_LOW_WATER))
    else:
        low_water, low_water_entries = budget, max_entries

    candidates: list[tuple[int, int, int, object, int]] = []
    position = 0
    for index, owner in enumerate(owners):
        entries = owner.cache.eviction_candidates()
        if not entries:
            continue
        if owner.indivisible:
            # One bucket, weighted by the whole owner and aged by its MOST
            # recently used field. `min` was wrong: every field of this state
            # is written in one `update` and then only the reuse path touches
            # one of them, so aging the bucket by its coldest field reported
            # the write time forever and sorted a population in constant use
            # ahead of buckets nothing had read in hours.
            #
            # WHAT `max` COSTS, WHERE A READER WILL FIND IT. The clean-hit path
            # calls `state.touch("entries")` on EVERY reuse
            # (`_cached_codex_visible_rows`), so on a dashboard that keeps
            # reusing its population this bucket is the youngest thing in the
            # process on every tick and eviction pressure never reaches it.
            # That is the same owner the budget under-counts most — its charge
            # is four references per indexed row and nothing the fold reaches
            # (`CODEX_SOURCE_CHARGE_FIDELITY`). Both decisions are right on
            # their own: a bucket in constant use should not be evicted first,
            # and charging what the fold reaches would make an ordinary tick
            # proportional to the whole population. Together they mean the
            # owner with the largest under-charge is also the last one this
            # pass will ever reach, so freeing memory by lowering the budget
            # acts on the other eleven owners first.
            candidates.append((
                max(recency for recency, _key, _bytes in entries),
                index, position, _CACHE_MISSING, owner.retained_bytes(),
            ))
            position += 1
            continue
        # A charged owner's per-key figure IS the one the mixin just returned.
        # A self-reported owner keeps its ledger beside the mapping, and the
        # mixin reports zero for every one of its keys, so ask the owner —
        # otherwise the byte weighting is meaningless there and
        # `bucket_bytes > budget` can never fire for it.
        reads_its_own = owner.entry_reader is not None
        for recency, key, mixin_bytes in entries:
            candidates.append((
                recency, index, position, key,
                owner.entry_bytes(key) if reads_its_own else mixin_bytes,
            ))
            position += 1
    # Coldest first. The owner index and the enumeration position keep the
    # order total and stable when two buckets were stamped in the same tick.
    # The position replaced `repr(key)`, which formatted every resident key on
    # every over-budget tick to buy the same tie-break an integer already
    # provides.
    candidates.sort(key=lambda item: item[:3])

    evicted = 0
    oversized = False
    for _recency, index, _position, key, bucket_bytes in candidates:
        if total <= low_water and count <= low_water_entries:
            break
        owner = owners[index]
        if bucket_bytes > budget:
            oversized = True
        before_owner_bytes = owner.retained_bytes()
        if key is _CACHE_MISSING:
            removed = owner.evict_all()
        elif key in owner.cache:
            owner.evict(key)
            removed = 1
        else:
            continue
        evicted += removed
        count -= removed
        # Re-read ONE owner rather than summing all twelve after every single
        # eviction. A charged owner's total moves by exactly this bucket, and a
        # self-reported one answers for itself; either way the arithmetic below
        # is checked against a full re-read once, after the loop.
        total -= before_owner_bytes - owner.retained_bytes()

    # THE ONE CLEAR-ALL BRANCH THAT SURVIVES, and it is a backstop rather than
    # the ordinary path. The loop above tracks the total by owner delta, and a
    # self-reported owner reports what it holds rather than what it was
    # charged, so the arithmetic is checked against a full re-read once here.
    # Anything still over the ceiling after every candidate has been offered is
    # over it for a reason this pass cannot see, and the fail-closed answer is
    # the cold rebuild the caps always had. `CHANGELOG.md` names this branch
    # rather than claiming eviction replaced clearing outright.
    if int(codex_source_retained_bytes()) > budget:
        for owner in owners:
            if owner.cache:
                oversized = True
                evicted += owner.evict_all()
    return evicted, oversized


@_owner_cache_section
def enforce_codex_source_accelerator_bounds() -> None:
    """Apply byte and entry admission from the incrementally maintained total.

    The byte total is a sum of twelve integers each owner keeps current, so
    admission is a read. It used to be a background traversal of two full
    container copies of the whole cache set, once per generation, in a worker
    limited to a quarter of one core — which on the measurement corpus never
    finished a generation at all, so the caches were admitted against a byte
    figure that stayed at zero until the walk finally returned the over-budget
    sentinel and cleared every cache at once.

    Publication is unconditional now rather than gated on the dirty flag,
    because there is nothing left to schedule: an unchanged generation costs
    the same twelve reads and publishes the same number.
    """
    caches = _codex_source_caches()
    global _CODEX_SOURCE_ACCELERATOR_ESTIMATED_BYTES
    global _CODEX_SOURCE_ACCELERATOR_ENTRY_COUNT
    global _CODEX_SOURCE_ACCELERATOR_EVICTIONS
    global _CODEX_SOURCE_ACCELERATOR_FALLBACKS
    global _CODEX_SOURCE_ACCELERATOR_MEASURED_GENERATION
    with _CODEX_SOURCE_ACCELERATOR_STATS_LOCK:
        evicted, oversized = _evict_codex_source_buckets(caches)
        if evicted:
            _CODEX_SOURCE_ACCELERATOR_EVICTIONS += evicted
        if oversized:
            _CODEX_SOURCE_ACCELERATOR_FALLBACKS += 1
        _CODEX_SOURCE_ACCELERATOR_ESTIMATED_BYTES = int(
            codex_source_retained_bytes())
        _CODEX_SOURCE_ACCELERATOR_ENTRY_COUNT = sum(
            len(cache) for cache in caches)
    with _CODEX_SOURCE_ACCELERATOR_DIRTY_LOCK:
        _CODEX_SOURCE_ACCELERATOR_MEASURED_GENERATION = int(
            _CODEX_SOURCE_ACCELERATOR_GENERATION)
    _mark_codex_source_accelerators_clean()


def codex_source_accelerator_memory_stats() -> Mapping[str, int]:
    """Safe aggregate diagnostics for every source-build accelerator."""
    with _CODEX_SOURCE_ACCELERATOR_STATS_LOCK:
        return MappingProxyType({
            "estimatedBytes": int(_CODEX_SOURCE_ACCELERATOR_ESTIMATED_BYTES),
            "maxBytes": int(_CODEX_SOURCE_ACCELERATOR_MAX_BYTES),
            "entryCount": int(_CODEX_SOURCE_ACCELERATOR_ENTRY_COUNT),
            "maxEntries": int(_CODEX_SOURCE_ACCELERATOR_MAX_ENTRIES),
            "evictionCount": int(_CODEX_SOURCE_ACCELERATOR_EVICTIONS),
            "fallbackCount": int(_CODEX_SOURCE_ACCELERATOR_FALLBACKS),
            "admissionRefusalCount": int(
                _CODEX_SOURCE_ACCELERATOR_ADMISSION_REFUSALS),
            "measurementErrorCount": int(
                _CODEX_SOURCE_ACCELERATOR_MEASUREMENT_ERRORS),
            "measuredGeneration": int(
                _CODEX_SOURCE_ACCELERATOR_MEASURED_GENERATION),
            "currentGeneration": int(_CODEX_SOURCE_ACCELERATOR_GENERATION),
            "measurementPending": int(
                _CODEX_SOURCE_ACCELERATOR_MEASURED_GENERATION
                != _CODEX_SOURCE_ACCELERATOR_GENERATION
            ),
            # Retained at zero rather than removed: `/api/debug/backend`
            # publishes this key and a client that reads it must keep reading
            # something. There is no verifier thread to be alive.
            "workerAlive": 0,
        })


# ── the retained legacy source graph (#862 §1 Amendment F1, F1.5) ──────────
#
# A source state the legacy path built (an uncovered provider's cold build, or
# F1.3's per-provider fallback for a ready provider with no live publication)
# is retained by whatever holds the published snapshot: the delivery hub, the
# next build's prior, the serving layer's live publication. None of the
# declared cache owners above charges it, so at double size the ten-million
# block legacy Codex graph was invisible to owner accounting and R6's
# retained-owner gate was blind exactly while it mattered.
#
# THE OWNER is a reference-counted registry of the graph's CONTAINERS (a
# published state's mappings are frozen into ``MappingProxyType``s, which are
# what consecutive publications and derived copies share). Each
# HOLDER (a published state the legacy path built, and every copy a later tick
# derives from one, ``dataclasses.replace`` and ``dict(state.data)`` as the
# clock and account-scope refreshes do) is tracked by a weak reference and
# charged its own shell. Each container it reaches, down to
# ``_LEGACY_GRAPH_DEPTH`` levels below the state, is ONE registry entry,
# charged once however many holders or parent containers reach it, so a child
# two publications share is paid once, container overhead included; the
# containers at the last level are charged by one walk of everything under
# them. A container an accelerator retains (a cache value, or a container one
# or two levels inside one) and the accounting carrier's row types are that
# accelerator's charge: neither charged nor descended into.
#
# CHANGE COST. Registering a holder charges only what is not registered yet,
# so a derived copy pays for its own new shells (a new ``data`` dict over the
# same children costs that dict's shell), and only a legacy build's new
# containers are walked. A holder's release, when its weak reference fires,
# decrements what it reached and removes what no one reaches any more: the
# charge drops at the last reference and, when the provider's consumers switch
# to a projection, at its retirement (§5.9), with nothing walked. The registry
# holds the registered containers strongly until that release is applied, so
# an identity it names is never reused by a newer object while named.
#
# FIDELITY. Exact for containers; an atom (a string, a float) shared by two
# separately charged containers is paid by each (UPWARD and bounded, as the
# accelerators' shared strings are above). Temporary build allocations are not
# part of this charge: §5.11 measures them separately (the allocation
# high-water and the build's tracemalloc peak).
#
# Polling reads one tuple of integers; it never walks.

import weakref as _weakref
from collections import deque as _deque

_LEGACY_GRAPH_DEPTH = 3
_LEGACY_CONTAINERS = (dict, tuple, list, set, frozenset, Mapping)

_LEGACY_GRAPH_LOCK = threading.Lock()
#: Releases queued by weak-reference callbacks that found the lock held.
_LEGACY_GRAPH_PENDING: "_deque[int]" = _deque()
#: state id -> (weak reference, own bytes, registered child ids).
_LEGACY_GRAPH_HOLDERS: "dict[int, tuple]" = {}
#: container id -> [container, bytes, references, registered child ids].
_LEGACY_GRAPH_CHILDREN: "dict[int, list]" = {}
_LEGACY_GRAPH_BYTES = 0
_LEGACY_GRAPH_WALKS = 0
_LEGACY_GRAPH_RELEASES = 0
#: ``(estimated bytes, holders, containers, walks, releases)``, rebound whole
#: so a poll reads one consistent tuple without the lock.
_LEGACY_GRAPH_COUNTERS: "tuple[int, int, int, int, int]" = (0, 0, 0, 0, 0)


def _legacy_accelerator_ids() -> "set[int]":
    """Identities of the containers the accelerators retain: every cache
    value, and the containers one and two levels inside it."""
    roots = list(_codex_source_caches())
    snapshot_roots = getattr(_lib_snapshot_cache,
                             "_snapshot_accelerator_roots", None)
    if callable(snapshot_roots):
        try:
            roots.extend(snapshot_roots())
        except Exception:  # noqa: BLE001 -- a missing root borrows nothing.
            pass
    found: "set[int]" = set()

    def collect(obj, depth: int) -> None:
        if not isinstance(obj, _LEGACY_CONTAINERS) or id(obj) in found:
            return
        found.add(id(obj))
        if depth >= 2:
            return
        items = obj.values() if isinstance(obj, Mapping) else obj
        for item in tuple(items):
            collect(item, depth + 1)

    for root in roots:
        values = (root.values() if isinstance(root, Mapping)
                  else root if isinstance(root, _LEGACY_CONTAINERS) else ())
        for value in tuple(values):
            collect(value, 0)
    return found


class _LegacyCharge:
    """One registration's accelerator identities, read once and lazily."""

    __slots__ = ("_accelerated",)

    def __init__(self) -> None:
        self._accelerated = None

    def accelerated(self, obj) -> bool:
        if _is_borrowed_codex_payload(obj):
            return True
        if not isinstance(obj, _LEGACY_CONTAINERS):
            return False
        if self._accelerated is None:
            self._accelerated = _legacy_accelerator_ids()
        return id(obj) in self._accelerated

    def walk(self, value, borrowed) -> int:
        global _LEGACY_GRAPH_WALKS
        _LEGACY_GRAPH_WALKS += 1
        return int(retained_size_bytes(
            value, borrowed=lambda obj: borrowed(obj) or self.accelerated(obj)))

    @staticmethod
    def members(container) -> tuple:
        """The container members this owner may register on their own."""
        if isinstance(container, Mapping):
            items = tuple(itertools.chain.from_iterable(container.items()))
        else:
            items = tuple(container)
        return tuple(item for item in items
                     if isinstance(item, _LEGACY_CONTAINERS))

    def register_all(self, containers, depth: int) -> tuple:
        return tuple(key for key in (self.register(container, depth)
                                     for container in containers)
                     if key is not None)

    def register(self, container, depth: int) -> "int | None":
        """Reference ``container`` once more and return its key, charging
        it if it is new; None for an accelerator's container."""
        global _LEGACY_GRAPH_BYTES
        key = id(container)
        entry = _LEGACY_GRAPH_CHILDREN.get(key)
        if entry is not None:
            entry[2] += 1
            return key
        if self.accelerated(container):
            return None
        entry = [container, 0, 1, ()]
        _LEGACY_GRAPH_CHILDREN[key] = entry
        if depth >= _LEGACY_GRAPH_DEPTH:
            # The last level: everything under it in one walk, except the
            # containers already registered, which it references instead.
            reached: "list[int]" = []

            def registered(obj) -> bool:
                if obj is not container and id(obj) in _LEGACY_GRAPH_CHILDREN:
                    reached.append(id(obj))
                    return True
                return False

            entry[1] = self.walk(container, registered)
            for found in reached:
                _LEGACY_GRAPH_CHILDREN[found][2] += 1
            entry[3] = tuple(reached)
        else:
            # Its shell: everything it holds except its direct container
            # members, which are registered on their own. A container nested
            # inside a non-container member (a record's ``__dict__``) is part
            # of that member and charged here.
            members = self.members(container)
            direct = {id(member) for member in members}
            entry[1] = self.walk(container, lambda obj: obj is not container
                                 and id(obj) in direct)
            entry[3] = self.register_all(members, depth + 1)
        _LEGACY_GRAPH_BYTES += entry[1]
        return key


def _legacy_unreference(keys) -> None:
    """Drop one reference to each of ``keys`` (lock held)."""
    global _LEGACY_GRAPH_BYTES
    stack = list(keys)
    while stack:
        entry = _LEGACY_GRAPH_CHILDREN.get(stack.pop())
        if entry is None:
            continue
        entry[2] -= 1
        if entry[2] > 0:
            continue
        del _LEGACY_GRAPH_CHILDREN[id(entry[0])]
        _LEGACY_GRAPH_BYTES -= entry[1]
        stack.extend(entry[3])


def _legacy_publish_counters() -> None:
    global _LEGACY_GRAPH_COUNTERS
    _LEGACY_GRAPH_COUNTERS = (
        int(_LEGACY_GRAPH_BYTES), len(_LEGACY_GRAPH_HOLDERS),
        len(_LEGACY_GRAPH_CHILDREN), int(_LEGACY_GRAPH_WALKS),
        int(_LEGACY_GRAPH_RELEASES))


def _legacy_drain() -> None:
    """Apply every queued holder release (lock held)."""
    global _LEGACY_GRAPH_BYTES, _LEGACY_GRAPH_RELEASES
    while _LEGACY_GRAPH_PENDING:
        found = _LEGACY_GRAPH_HOLDERS.pop(_LEGACY_GRAPH_PENDING.popleft(),
                                          None)
        if found is None:
            continue
        _ref, own, keys = found
        _LEGACY_GRAPH_BYTES -= own
        _LEGACY_GRAPH_RELEASES += 1
        _legacy_unreference(keys)
    _legacy_publish_counters()


def _legacy_settle() -> None:
    """Drain queued releases whenever the registry is free. A release that
    arrives while another thread holds the lock is drained by that thread
    before it lets go, or by the loop here once it has."""
    while _LEGACY_GRAPH_PENDING:
        if not _LEGACY_GRAPH_LOCK.acquire(blocking=False):
            return
        try:
            _legacy_drain()
        finally:
            _LEGACY_GRAPH_LOCK.release()


def _legacy_released(state_id: int) -> None:
    _LEGACY_GRAPH_PENDING.append(state_id)
    try:
        _legacy_settle()
    except Exception:  # noqa: BLE001 -- a callback must never raise.
        pass


def _legacy_reaches_registered(state) -> bool:
    data = state.data
    if id(data) in _LEGACY_GRAPH_CHILDREN:
        return True
    values = data.values() if isinstance(data, Mapping) else ()
    return any(id(value) in _LEGACY_GRAPH_CHILDREN for value in values)


def _legacy_track(states, *, create: bool) -> None:
    global _LEGACY_GRAPH_BYTES
    states = tuple(state for state in states
                   if state is not None
                   and getattr(state, "data", None) is not None
                   and hasattr(state, "__dict__"))
    if not states:
        return
    with _LEGACY_GRAPH_LOCK:
        _legacy_drain()
        charge = _LegacyCharge()
        for state in states:
            if id(state) in _LEGACY_GRAPH_HOLDERS:
                continue
            if not create and not _legacy_reaches_registered(state):
                continue
            namespace = vars(state)
            members = charge.members(namespace)
            direct = {id(member) for member in members}
            own = charge.walk(state, lambda obj: id(obj) in direct)
            keys = charge.register_all(members, 1)
            _LEGACY_GRAPH_BYTES += own
            ref = _weakref.ref(state, lambda _r, s=id(state):
                               _legacy_released(s))
            _LEGACY_GRAPH_HOLDERS[id(state)] = (ref, own, keys)
        _legacy_drain()
    _legacy_settle()


def charge_legacy_source_states(states: "Iterable[Any]") -> None:
    """Charge the source states a legacy build just produced (#862 F1.5):
    each becomes a holder of the retained legacy graph, and what it reaches
    that is not registered yet is charged. Never called by a poll."""
    _legacy_track(states, create=True)


def note_source_states(states: "Iterable[Any]") -> None:
    """Record the published states that hold part of the charged legacy
    graph (a reused or re-clocked copy of a legacy state), so what they
    retain stays charged while they retain it. A state reaching nothing
    registered (a projected one) is ignored and walks nothing."""
    _legacy_track(states, create=False)


def legacy_source_graph_memory_stats() -> Mapping[str, int]:
    """The retained legacy source graph's counters; reads, never walks."""
    estimated, holders, containers, walks, releases = _LEGACY_GRAPH_COUNTERS
    return MappingProxyType({
        "estimatedBytes": int(estimated),
        # No admission: the graph is a publication, not a cache this owner
        # may evict, so it states no ceiling of its own.
        "maxBytes": 0,
        "entryCount": int(containers),
        "maxEntries": 0,
        "evictionCount": 0,
        "fallbackCount": 0,
        "holderCount": int(holders),
        "chargeWalkCount": int(walks),
        "releaseCount": int(releases),
    })


def reset_codex_source_caches() -> None:
    """Discard every reuse a Codex source build could draw on.

    The cold reference for a warm-versus-cold equality check: after this, the
    next build reconstructs from the databases alone. It covers the accounting
    cache state too, which lives in ``_lib_snapshot_cache`` rather than in a
    dict here and is the other half of what a build retains.
    """
    global _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS
    global _CODEX_SOURCE_ACCELERATOR_ESTIMATED_BYTES
    global _CODEX_SOURCE_ACCELERATOR_ENTRY_COUNT
    global _CODEX_SOURCE_ACCELERATOR_MEASURED_GENERATION
    reset_codex_quota_observation_cache()
    for cache in _codex_source_caches()[1:]:
        cache.clear()
    _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS = 0
    _lib_snapshot_cache.reset_codex_accounting_cache_state()
    with _CODEX_SOURCE_ACCELERATOR_STATS_LOCK:
        _CODEX_SOURCE_ACCELERATOR_ESTIMATED_BYTES = 0
        _CODEX_SOURCE_ACCELERATOR_ENTRY_COUNT = 0
    _mark_codex_source_accelerators_clean()
    _CODEX_SOURCE_ACCELERATOR_MEASURED_GENERATION = (
        _CODEX_SOURCE_ACCELERATOR_GENERATION)


# ── the per-build generation overlay (#769 S6 T2a, #716 Task B) ────────────

#: What a discard restores, enumerated rather than assumed. `capture` and its
#: restore covered these pieces; a piece added later and left out of this map
#: would survive a discard, which is a generation the build was supposed to
#: throw away still being served.
CODEX_SOURCE_OVERLAY_BUNDLE = MappingProxyType({
    "mappings": tuple(owner.name for owner in _CODEX_SOURCE_CACHE_OWNERS),
    "extra_state": (
        # The quota memo's size map, byte total, eviction and fallback
        # counters, and its key order.
        "quota_observation_cache_stats",
        # The account-card totals fallback counter.
        "account_card_totals_fallbacks",
        # `_lib_snapshot_cache`'s accounting population, cursor, generation and
        # signature — a handful of keys, so it stays a plain shallow copy.
        "snapshot_accounting_cache_state",
    ),
    # LRU ORDER is transactional state too: the quota memo is an OrderedDict
    # whose eviction order decides what survives the next admission. It is
    # covered by an EXPLICIT ORDER CHECKPOINT taken beside the byte ledger, not
    # by the journal.
    #
    # An earlier version of this entry claimed the journal covered it, on the
    # ground that re-assigning each key in reverse reinstates the order the
    # keys were in. That is false in both directions. Reverse replay reinstates
    # the order only when the build's removals were last-in-first-out, and this
    # memo evicts with `popitem(last=False)`, which takes the OLDEST key:
    #
    #     start     ['a', 'b', 'c']
    #     in-build  ['b', 'c', 'e']   # popitem(last=False) took 'a'
    #     replayed  ['b', 'c', 'a']   # not ['a', 'b', 'c']
    #
    # And `move_to_end` — which is how a memo HIT records itself — is
    # classified as reordering and journaled not at all, so a build that only
    # read the memo and was then discarded left it permanently reordered.
    # `_quota_observation_cache_checkpoint` remembers the order instead.
    "ordering": ("quota_observation_lru_order",),
    "not_rolled_back": (
        # A rolled-back build still HAPPENED. These count work the process did,
        # and a counter that forgot a discarded generation would under-report
        # it. The eviction and fallback counters are the exception and ARE
        # rolled back, because they describe what the caches currently hold.
        "codex_source_accelerator_generation",
        "codex_source_accelerator_measurement_errors",
    ),
})

#: Advanced by every build that publishes. A build records the value it started
#: from and refuses to publish if it has moved, which is the compare-and-swap
#: that keeps a share render and a dashboard tick from publishing into each
#: other's generation.
_CODEX_SOURCE_PUBLISH_EPOCH = 0
#: Reentrant: the #862 FIX5 fold gate's condition shares it, and a journal
#: opened under it takes it again.
_CODEX_SOURCE_PUBLISH_LOCK = threading.RLock()
#: #862 FIX3b (§5.8): the build journals currently open, in every thread.
_CODEX_SOURCE_OPEN_OVERLAYS = 0

# #862 FIX5 item 5 (§5.8): A REQUEST ROUTE'S CODEX FOLD NEVER OVERLAPS AN
# OWNER'S. FIX3b discarded a route's generation only while no other journal
# was open and the epoch had not moved, and otherwise PUBLISHED it under the
# compare-and-swap. A share overlapping an owner capture therefore either
# published its request-local generation into the owner's caches or made the
# owner's publication fail into a cold drop of all twelve. The derived caches
# consume the accounting carrier's DELTAS, so no journal can make two
# concurrent folds over one set of module-global caches each see its own
# generation; the folds are excluded instead.
#
# The gate counts OWNER SECTIONS (each open owner journal, and each owner-side
# cache mutation outside one: clock and title refreshes, the scope-cache
# release, admission's eviction) and ROUTE FOLDS (a route journal, opened only
# while nothing else is). A route waits until no owner section and no other
# route fold is active; an owner section waits until no route fold is active,
# and an OUTERMOST one also lets an already-waiting route go first, so a
# steady owner cannot starve a share. No deadlock: each side waits holding
# nothing the other needs. The wait releases the gate's lock; an owner section
# re-entered on its own thread (a nested section inside an open journal) never
# waits, since no route can be active while it holds the outer one; a route
# fold's own nested owner-side calls are part of the fold and never wait; and
# the owner closes an abandoned journal before it waits to open the next. A
# route's wait is bounded (`_CODEX_ROUTE_FOLD_WAIT_SECONDS`): an owner whose
# journal stays open that long refuses the share with `CodexSourceFoldBusy`
# rather than letting the two folds overlap. The owner's wait is bounded by
# one route fold, which reads only its own query session, and (FIX7 item 3)
# by the rest of its cut handle's pin lifetime when it holds one: on expiry
# it releases the handle and takes F1.3's fallback (`_enter_owner_section`).
_CODEX_SOURCE_FOLD_GATE = threading.Condition(_CODEX_SOURCE_PUBLISH_LOCK)
_CODEX_SOURCE_OWNER_SECTIONS = 0
_CODEX_SOURCE_ROUTE_FOLDS = 0
_CODEX_SOURCE_ROUTES_WAITING = 0
_CODEX_ROUTE_FOLD_WAIT_SECONDS = 60.0
_CODEX_SOURCE_GATE_THREAD = threading.local()


class CodexSourceFoldBusy(RuntimeError):
    """A route's Codex fold waited out the owner's open generation."""


def _in_route_fold() -> bool:
    """Whether this thread is folding Codex for a request route."""
    return bool(getattr(_CODEX_SOURCE_GATE_THREAD, "route_fold", False))


def _owner_section_admitted() -> bool:
    return _CODEX_SOURCE_ROUTE_FOLDS == 0 and _CODEX_SOURCE_ROUTES_WAITING == 0


def _owner_pin_remaining(handle) -> float:
    """Seconds left of ``handle``'s pin ceiling, on the handle's own clock
    (the read-model query module's monotonic clock, which set its
    ``deadline``)."""
    import _cctally_read_model_query
    return handle.deadline - _cctally_read_model_query.time.monotonic()


def _enter_owner_section() -> None:
    """Enter an owner section, waiting for every active or waiting route
    fold.

    #862 §1 F2.3, FIX7 item 3: an owner whose build holds its cut handle
    (an owner entering a covered Codex capture) holds the handle's WAL pin
    while it waits, so it waits only for the rest of the pin's lifetime
    (F1.2's 60 s ceiling from the pin). When that runs out with a route
    fold still active it takes F1.3's fallback: the handle is released and
    the build unwinds with ``CutHandleExpired`` (``CutHandle.check``), which
    the coherent build turns into its keep-plan retry, whose reads hold no
    pin. It enters no section, so the gate is left as it was. The deadline
    counts from the pin's acquisition, and (revision 5) the expiry is
    checked before the section is claimed, first and on every wake, so a
    route that exits just as the deadline passes cannot admit an expired
    pin. Without an open handle the wait is bounded by one route fold, as
    before."""
    global _CODEX_SOURCE_OWNER_SECTIONS
    depth = int(getattr(_CODEX_SOURCE_GATE_THREAD, "owner_depth", 0))
    handle = None
    if depth == 0:
        import _cctally_read_model_query
        handle = _cctally_read_model_query.build_handle()
    with _CODEX_SOURCE_FOLD_GATE:
        if depth > 0:
            admitted = True
        elif handle is None:
            _CODEX_SOURCE_FOLD_GATE.wait_for(_owner_section_admitted)
            admitted = True
        else:
            while True:
                # Expiry before admission, on every wake (F2.3, revision 5).
                remaining = _owner_pin_remaining(handle)
                if remaining <= 0:
                    admitted = False
                    break
                if _owner_section_admitted():
                    admitted = True
                    break
                _CODEX_SOURCE_FOLD_GATE.wait(timeout=remaining)
        if admitted:
            _CODEX_SOURCE_OWNER_SECTIONS += 1
    if not admitted:
        # Outside the gate's lock: the release ends a query session.
        handle.check()
        raise AssertionError("the pin ceiling passed without expiring")
    _CODEX_SOURCE_GATE_THREAD.owner_depth = depth + 1


def _exit_owner_section() -> None:
    global _CODEX_SOURCE_OWNER_SECTIONS
    _CODEX_SOURCE_GATE_THREAD.owner_depth = max(
        0, int(getattr(_CODEX_SOURCE_GATE_THREAD, "owner_depth", 1)) - 1)
    with _CODEX_SOURCE_FOLD_GATE:
        _CODEX_SOURCE_OWNER_SECTIONS -= 1
        _CODEX_SOURCE_FOLD_GATE.notify_all()


def _enter_route_fold_section() -> None:
    global _CODEX_SOURCE_ROUTE_FOLDS, _CODEX_SOURCE_ROUTES_WAITING
    with _CODEX_SOURCE_FOLD_GATE:
        _CODEX_SOURCE_ROUTES_WAITING += 1
        try:
            admitted = _CODEX_SOURCE_FOLD_GATE.wait_for(
                lambda: (_CODEX_SOURCE_OWNER_SECTIONS == 0
                         and _CODEX_SOURCE_ROUTE_FOLDS == 0),
                timeout=_CODEX_ROUTE_FOLD_WAIT_SECONDS)
        finally:
            _CODEX_SOURCE_ROUTES_WAITING -= 1
            _CODEX_SOURCE_FOLD_GATE.notify_all()
        if not admitted:
            raise CodexSourceFoldBusy(
                "the owner's Codex generation stayed open past "
                f"{_CODEX_ROUTE_FOLD_WAIT_SECONDS:g}s")
        _CODEX_SOURCE_ROUTE_FOLDS += 1


def _exit_route_fold_section() -> None:
    global _CODEX_SOURCE_ROUTE_FOLDS
    with _CODEX_SOURCE_FOLD_GATE:
        _CODEX_SOURCE_ROUTE_FOLDS -= 1
        _CODEX_SOURCE_FOLD_GATE.notify_all()


@contextlib.contextmanager
def _codex_owner_section():
    """An owner-side mutation of the source caches outside a journal; a
    route fold's own call is part of the fold and is not gated."""
    if _in_route_fold():
        yield
        return
    _enter_owner_section()
    try:
        yield
    finally:
        _exit_owner_section()


@contextlib.contextmanager
def route_private_codex_fold():
    """Fold Codex for a request route (#862 FIX5 items 5 and 8).

    The fold's accounting carrier is route-local
    (`_lib_snapshot_cache.route_private_codex_state`, seeded from the owner's
    carrier when its journal opens, under the gate), its journal is opened
    only while no owner section is active, and its generation is always
    discarded. Nothing the owner holds is checkpointed, restored, published
    into or cleared by it."""
    if _in_route_fold():
        yield
        return
    _CODEX_SOURCE_GATE_THREAD.route_fold = True
    try:
        with _lib_snapshot_cache.route_private_codex_state():
            yield
    finally:
        _CODEX_SOURCE_GATE_THREAD.route_fold = False


class _CodexSourceBuildOverlay:
    """One build's tentative generation over the twelve source caches.

    THE JOURNAL IS THE OVERLAY. Rather than hold changed keys in a separate
    mapping every read would have to consult, each mutation records the key's
    PRIOR state once, before it applies. Publishing is then free — the
    mutations are already the base generation — and discarding replays the
    journal in reverse, which restores exactly the keys this build touched and
    leaves every other key alone. That is what makes an invalidation of one
    physical path cost the one path instead of a complete container copy of
    every retained cache.

    Recording happens once per key, on FIRST touch, so a key written repeatedly
    inside one build costs one journal entry and restores to what it held
    before the build rather than to an intermediate value.
    """

    __slots__ = ("base_epoch", "_journal", "_touched", "_open", "_published",
                 "route")

    def __init__(self, base_epoch: int, *, route: bool = False) -> None:
        global _CODEX_SOURCE_OPEN_OVERLAYS
        self.base_epoch = int(base_epoch)
        self._journal: list[tuple[object, object, object]] = []
        self._touched: set[tuple[int, object]] = set()
        self._open = True
        self._published = False
        #: #862 FIX5: a route fold's journal, which holds the gate's route
        #: section (and not an owner section) until it closes.
        self.route = bool(route)
        with _CODEX_SOURCE_PUBLISH_LOCK:
            _CODEX_SOURCE_OPEN_OVERLAYS += 1

    @property
    def open(self) -> bool:
        return self._open

    @property
    def published(self) -> bool:
        return self._published

    def journal_size(self) -> int:
        return len(self._journal)

    def record(self, cache, key) -> None:
        if not self._open:
            return
        identity = (id(cache), key)
        if identity in self._touched:
            return
        self._touched.add(identity)
        self._journal.append((cache, key, cache.get(key, _CACHE_MISSING)))

    def record_removed(self, cache, key, prior) -> None:
        if not self._open:
            return
        identity = (id(cache), key)
        if identity in self._touched:
            return
        self._touched.add(identity)
        self._journal.append((cache, key, prior))

    def record_all(self, cache) -> None:
        if not self._open:
            return
        for key in tuple(cache):
            self.record(cache, key)

    def _close(self) -> None:
        global _CODEX_SOURCE_OPEN_OVERLAYS
        was_open = self._open
        if was_open:
            with _CODEX_SOURCE_PUBLISH_LOCK:
                _CODEX_SOURCE_OPEN_OVERLAYS -= 1
        self._open = False
        if getattr(_CODEX_SOURCE_OVERLAY_STATE, "overlay", None) is self:
            _CODEX_SOURCE_OVERLAY_STATE.overlay = None
        if was_open:
            # The journal's gate section ends with it (#862 FIX5). A journal
            # is closed on the thread that opened it.
            if self.route:
                _exit_route_fold_section()
            else:
                _exit_owner_section()

    def publish(self) -> bool:
        """Commit this build's generation, or refuse because the base moved."""
        global _CODEX_SOURCE_PUBLISH_EPOCH
        self._close()
        with _CODEX_SOURCE_PUBLISH_LOCK:
            if _CODEX_SOURCE_PUBLISH_EPOCH != self.base_epoch:
                return False
            _CODEX_SOURCE_PUBLISH_EPOCH += 1
        self._published = True
        self._journal.clear()
        self._touched.clear()
        return True

    def base_moved(self) -> bool:
        """Has another build published into the generation this one started from?"""
        with _CODEX_SOURCE_PUBLISH_LOCK:
            return _CODEX_SOURCE_PUBLISH_EPOCH != self.base_epoch

    def abandon(self) -> None:
        """Close without replaying, for a base generation that has moved.

        Replaying the journal writes each key's PRIOR value back, and those
        prior values predate this build. When another build has published in
        between, a key it legitimately republished would be overwritten with a
        value older than both builds — which is a stale hit, not a rollback.
        The caller clears the affected caches instead.
        """
        self._close()
        self._journal.clear()
        self._touched.clear()

    def discard(self) -> None:
        """Undo exactly the keys this build touched, newest first.

        ONLY SOUND WHILE THE BASE GENERATION HAS NOT MOVED; see `abandon`.
        Every caller has to compare the publish epoch before choosing this over
        `abandon`, and there are three: `_restore_codex_source_capture`,
        `capture_codex_source_state`'s exception path, and
        `_open_codex_source_overlay` when it closes a journal a caller opened
        and never built from. An earlier version of this docstring named the
        first of those as the one caller that decides, and the third did not
        decide at all — which left the T11 stale-hit defect standing on that
        path while the other two were fixed.
        """
        self._close()
        for cache, key, prior in reversed(self._journal):
            if prior is _CACHE_MISSING:
                cache.pop(key, None)
            else:
                cache[key] = prior
        self._journal.clear()
        self._touched.clear()


def _open_codex_source_overlay() -> _CodexSourceBuildOverlay:
    """Open this thread's build journal, discarding an abandoned one first.

    `capture_codex_source_state` and `build_codex_source_state_from_capture`
    are two calls with caller code between them (`bin/_cctally_tui.py:3868` and
    `:4030`), so a caller can capture and never build. An abandoned journal left
    open would keep recording another build's mutations and roll them back if
    it were ever discarded, so opening a new one closes it first.

    AND IT TAKES THE SAME EPOCH DECISION EVERY OTHER DISCARD PATH TAKES. An
    abandoned journal's prior values predate the build that recorded them, so
    when another build has published in between, replaying them writes values
    older than BOTH builds over keys the winner legitimately republished —
    which is a stale hit rather than a rollback, and is exactly the defect the
    other paths fixed. Not reachable today, because only `bin/_cctally_tui.py`
    splits capture from build and nothing else publishes into these module
    globals in that process; it is closed here so the rule holds on every path
    rather than on four of five.

    The account-card fallback counter has no pre-build checkpoint to restore on
    this path, because the caller that captured it never came back to hand one
    over. The CURRENT value is carried across the reset instead of being zeroed
    by it, which keeps a counter that describes work the process really did.
    """
    stale = getattr(_CODEX_SOURCE_OVERLAY_STATE, "overlay", None)
    if stale is not None and stale.open:
        if stale.base_moved():
            _drop_codex_source_generation(
                stale, _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS)
        else:
            stale.discard()
    # #862 FIX5: the gate is entered BEFORE the base epoch is read, and the
    # abandoned journal above is closed before it, so an owner never waits
    # while it still holds a section a waiting route needs.
    route = _in_route_fold()
    if route:
        _enter_route_fold_section()
    else:
        _enter_owner_section()
    try:
        with _CODEX_SOURCE_PUBLISH_LOCK:
            overlay = _CodexSourceBuildOverlay(
                _CODEX_SOURCE_PUBLISH_EPOCH, route=route)
        if route:
            # Seeded under the route section: no owner journal is open, so
            # the carrier and the caches name one generation.
            _lib_snapshot_cache.seed_route_private_codex_state()
    except BaseException:
        if route:
            _exit_route_fold_section()
        else:
            _exit_owner_section()
        raise
    _CODEX_SOURCE_OVERLAY_STATE.overlay = overlay
    return overlay


@dataclass(frozen=True)
class _CodexFallbackPreparation:
    """What a cold fallback capture pinned before reading its population.

    #888 S2 item 2b (spec §5.3 step 1): sampled right after the reset that
    collapsed outstanding forced paths, before the fallback population is
    read. `_finalize_codex_fallback_consumption` consumes against exactly
    these values, so an obligation set while the capture read survives it.
    """

    requalify_mark: "tuple[bool, int]"
    ledger_seq: "int | None"
    regroup_generation: "int | None"


@dataclass(frozen=True)
class _CodexAccountingCapture:
    qualified_entries: tuple[object, ...]
    dirty_accounts: tuple[str, ...]
    changed_old: tuple[object, ...]
    changed_new: tuple[object, ...]
    entries: tuple[object, ...]
    metadata_incomplete: bool
    #: #834 S2 (#829). Whether THIS capture's own qualified read failed, which
    #: `metadata_incomplete` above cannot say: that boolean is true both for a
    #: row that is deterministically unqualifiable and for a read that failed,
    #: and those want different explanations and different remedies.
    metadata_read_failed: bool = False
    #: #845/#846 §4.6. The fixed internal vocabulary of metadata legs that
    #: failed with a genuine `sqlite3.Error` or a `transient=True` refusal:
    #: `accounting_health`, `detail_probe`, `qualified_accounting`,
    #: `fallback_accounting`, `conversation_metadata`. Nothing is added to the wire; the combined
    #: verdict is derived from this tuple.
    failed_legs: tuple[str, ...] = ()
    #: The name of the population THIS capture read, taken from the accounting
    #: result rather than re-read from `_lib_snapshot_cache`'s module global at
    #: fold time. The global is process-wide, so a concurrent share render's
    #: capture can overwrite it between this build's capture and its fold, and
    #: a build would then stamp another build's population name onto its own
    #: entries. No stale hit was reachable through that, because the
    #: compare-and-swap refuses to publish a build whose base moved — but the
    #: safety came from the compare-and-swap rather than from the signature,
    #: and carrying the value makes the signature answer for itself.
    population_signature: tuple | None = None
    #: #857: the accounting provenance token THIS capture's accounting result
    #: returned — carried for the same reason as the signature above, because
    #: overlay publication or a concurrent capture can move the module state
    #: before the fold stamps it. ``None`` when the capture bypassed the
    #: qualified accounting read: such a generation names no population, and
    #: borrowing the process's current token would name one it never read.
    provenance_token: int | None = None
    #: #872: the name of the population this capture's delta is relative to,
    #: from the accounting result (`None` on a cold result and whenever the
    #: capture bypassed the qualified read, exactly like the fields above).
    base_population_signature: tuple | None = None
    base_provenance_token: int | None = None
    #: #862 T10 (§5.9): the projected population (``_ProjectedCodexEntry``
    #: units from the union start the capture asked for), set only when this
    #: capture read the read-model projections instead of the carrier; the
    #: account cards' wider population is sliced from it. #862 F3: these are
    #: the aggregate views' compact rollup units (periods, weekly, budget,
    #: quota, cards, hero); ``entries`` holds the contribution groups the
    #: membership views (sessions, projects, cache report) read.
    projected_population: "tuple[object, ...] | None" = None
    #: #888 S2 item 2b: set only by a cold fallback capture whose own legs
    #: had not failed when it read; the consumption is finalized — a fresh
    #: fallback token stamped here — only once the conversation metadata and
    #: its identity map have succeeded (`_finalize_codex_fallback_consumption`).
    fallback_preparation: "_CodexFallbackPreparation | None" = None
    #: #862 §1 F3.9 Q9: what a retained projected component must have been
    #: built under to be reused here (the store identity and incarnation, the
    #: Codex generation, feed epoch and pricing digest, the speed, roots and
    #: read scope); set only by a projected capture.
    retention_identity: "tuple | None" = None


#: The detail routes' horizon: one year ending at the generation instant. The
#: carrier probe covers its union with the accounting window, which may begin
#: earlier for a configured budget.
CODEX_DETAIL_HORIZON = dt.timedelta(days=365)


def _codex_build_metadata_inventory(
    cache_conn: sqlite3.Connection,
) -> "CodexThreadMetadataInventory | None":
    """The ONE thread-and-alias inventory this build's consumers share (§4.3).

    The health counter, the detail probe's counter, the qualified reader and
    the identity map each used to load it for themselves, so a build paid the
    whole-table thread pass three or four times over. They now receive this
    one.

    A read failure answers ``None`` rather than raising. Each consumer then
    loads the inventory itself and fails inside its OWN classification `try`,
    exactly as it did before this call existed, so the set of failed legs
    §4.6 rule 1 composes is unchanged by the sharing.
    """
    try:
        return load_codex_thread_metadata_inventory(cache_conn)
    except (sqlite3.Error, RuntimeError):
        return None


def _probe_codex_detail_metadata_health_leg(
    context: DashboardReadContext,
    inventory: "CodexThreadMetadataInventory | None" = None,
    accounting_start: dt.datetime | None = None,
    accounting_end: dt.datetime | None = None,
) -> "tuple[Mapping[str, object], BaseException | None]":
    """The probe leg, with its failure REPORTED rather than absorbed.

    #846 §4.6: a failure here is one of four legs the combined verdict weighs,
    so the exception is handed back instead of being turned into a carrier on
    the spot. The published carrier for the failed case is the same
    `transient_read_failure` this leg published on its own before.
    """
    try:
        probe = probe_codex_detail_metadata_health(
            cache_conn=context.cache_conn,
            start=min(context.now_utc - CODEX_DETAIL_HORIZON, accounting_start)
            if accounting_start is not None
            else context.now_utc - CODEX_DETAIL_HORIZON,
            end=max(context.now_utc, accounting_end)
            if accounting_end is not None else context.now_utc,
            inventory=inventory,
            root_scope=context.codex_root_scope,
        )
    except (sqlite3.Error, RuntimeError) as exc:
        return (build_metadata_health("transient_read_failure"),
                without_tracebacks(exc))
    if probe.incomplete_rows > 0:
        return build_metadata_health(
            "malformed_row_partial", incomplete_rows=probe.incomplete_rows,
        ), None
    return build_metadata_health("healthy"), None


@dataclass(frozen=True)
class _ProjectedCodexEntry(QualifiedCodexEntry):
    """One unit of a projected Codex accounting population (#862 T10).

    A whole contribution group of a complete slot stands as one entry at its
    first witness (its exact sums rounded once, tokens summed) plus, when it
    has more than one member, a zero-valued entry at its last witness, so
    first-seen, last-activity and encounter order are the group's own; a
    boundary-slot base row stands as itself. ``cache_lanes`` carries the
    cache report's per-entry clamp and saving, summed: ``(cached, uncached,
    saved)``."""

    cache_lanes: "tuple[int, int, float] | None" = None


#: The `clock_data` key that marks a generation whose budget was read from
#: the projections: its idle reclock reads the trailing day there too instead
#: of from retained cost events (#862 §5.4, *Rolling budgets without retained
#: events*).
_CODEX_BUDGET_PROJECTED_KEY = "codex_budget_projected"
#: The process's last projected population name and the provenance token it
#: minted for it (#857): a build over the same cut and window consumes
#: nothing new, so it keeps the token and the idle gate keeps admitting.
_CODEX_PROJECTED_PROVENANCE: "dict[str, object]" = {
    "key": None, "token": None, "ledger_seq": None}


def reset_codex_projected_provenance_for_tests() -> None:
    """Forget the last projected population and its token (test hook only).

    #888 S2 §5.8. Ordinary eviction, dispatch invalidation and checkpoint
    restoration never call this; the token allocator is never rewound."""
    _CODEX_PROJECTED_PROVENANCE.update(key=None, token=None, ledger_seq=None)


def _codex_projected_provenance(key: tuple, *,
                                ledger_seq: "int | None",
                                requalifying: bool = False,
                                regroup_generation: "int | None" = None,
                                ) -> int:
    """The provenance token of projected population ``key``; records
    ``ledger_seq``, the accounting ledger head read in the cut's snapshot,
    as what that population consumed (`codex_accounting_pending`).

    #888 S2 (§5.3 S2 item 4): a capture servicing a requalification mints a
    fresh token even when its cut name matches, so a generation published
    before the regroup can never be admitted against the regrouped
    consumption. Every call also rewrites the consumed record (§5.6) with
    ``regroup_generation``, the regroup generation this capture serviced
    (W1), the preserved token included: the population is the same one, and
    it has now seen that regroup."""
    sc = _lib_snapshot_cache
    token = _CODEX_PROJECTED_PROVENANCE["token"]
    if (not requalifying and _CODEX_PROJECTED_PROVENANCE["key"] == key
            and token is not None
            and sc.codex_accounting_consumed_provenance() == token):
        _CODEX_PROJECTED_PROVENANCE["ledger_seq"] = ledger_seq
        sc._consume_codex_accounting_provenance(
            int(token), kind="cold", ledger_seq=ledger_seq,
            regroup_generation=regroup_generation)
        return int(token)
    token = sc._consume_codex_accounting_provenance(
        sc._mint_codex_accounting_provenance(), kind="cold",
        ledger_seq=ledger_seq, regroup_generation=regroup_generation)
    _CODEX_PROJECTED_PROVENANCE.update(key=key, token=token,
                                       ledger_seq=ledger_seq)
    return token


def codex_accounting_pending(cache_conn: sqlite3.Connection) -> bool:
    """Whether Codex accounting the last consumed population has not seen
    is pending (the TUI's exact-version reuse and settled-retention leg).

    #862 T10: when the population last consumed is a projected one, the
    carrier was dropped (`_rm_drop_cold_cache`), so the carrier's own test
    (`codex_accounting_cache_pending`) would answer pending forever and
    rebuild Codex whenever another source rebuilds the bundle. Its ledger
    cursor is instead the ledger head read in the projected cut's snapshot:
    pending while the head moved since, or a regroup's re-qualification is
    outstanding, or either is unknown. A #1059 regroup the build has not
    yet republished is pending too: the dropped carrier holds no entry for
    `force_codex_accounting_paths` to force, so the pending regroup
    generation is the only record that the projected rows' project identity
    moved. Otherwise the carrier answers.

    #888 S2 W1: the regroup test is Codex-scoped
    (`codex_regroup_pending`): a regroup the last projected capture already
    serviced is not pending for Codex while Claude's acknowledgment of the
    global marker waits on unrelated work. The carrier's own test applies the
    same rule to an empty carrier (§5.6)."""
    sc = _lib_snapshot_cache
    token = _CODEX_PROJECTED_PROVENANCE["token"]
    if token is None or sc.codex_accounting_consumed_provenance() != token:
        return sc.codex_accounting_cache_pending(cache_conn)
    if (sc.codex_accounting_work_outstanding()
            or sc.codex_regroup_pending()):
        return True
    consumed = _CODEX_PROJECTED_PROVENANCE["ledger_seq"]
    current = sc._codex_accounting_mutation_seq(cache_conn)
    return consumed is None or current is None or current != consumed


def _codex_population_boundaries(
    context: DashboardReadContext,
    *,
    quota_observations: Sequence[object],
    quota_roots: Sequence[str],
    instants: Iterable[dt.datetime],
    lo: dt.datetime,
    hi: dt.datetime,
) -> tuple[dt.datetime, ...]:
    """Every instant inside ``[lo, hi)`` at which some Codex consumer splits
    the accounting population (#862 T10): the windows' own ends, the trailing
    day and the 14-day cache-report cutoff, the budget period, every weekly
    cycle, every quota block of the observations (merged and per account) and
    its milestones, and every durable 5-hour and 10,080-minute block
    boundary of the displayed roots. A projected group whose slot holds none
    of them belongs whole to every consumer's partition (display-zone days
    and months fall on slot boundaries)."""
    found: set[dt.datetime] = {
        value.astimezone(UTC) for value in instants
        if isinstance(value, dt.datetime)}
    now = context.now_utc
    found.update((now, now - dt.timedelta(hours=24), now - dt.timedelta(days=14),
                  now - dt.timedelta(minutes=ACCOUNT_WEEKLY_WINDOW_MINUTES)))
    if context.codex_budget is not None:
        try:
            _period, budget_start, budget_end = (
                _configured_codex_budget_window(context))
        except Exception:
            pass
        else:
            found.update((budget_start, budget_end))
    try:
        cycles = _resolve_codex_weekly_cycle(quota_observations, now)
    except CodexCycleUnavailable:
        cycles = ()
    for cycle in cycles:
        found.update((cycle.start_at, cycle.resets_at))
    values = tuple(quota_observations)
    partitions = [values, *(
        tuple(o for o in values if str(o.identity.account_key) == key)
        for key in sorted({str(o.identity.account_key) for o in values}))]
    for partition in partitions:
        blocks = build_blocks(partition)
        for block in blocks:
            found.update((block.nominal_start_at, block.resets_at))
        for block in _codex_crossing_blocks(partition, blocks).values():
            for milestone in percent_milestones(block):
                found.add(milestone.captured_at)
    roots = tuple(sorted(set(quota_roots)))
    if roots:
        marks = ",".join("?" for _ in roots)
        assert_projection_readable(context.stats_conn)
        for start_raw, resets_raw in context.stats_conn.execute(
                "SELECT nominal_start_at_utc, resets_at_utc"
                " FROM quota_window_blocks WHERE source='codex'"
                " AND window_minutes IN (300, 10080)"
                f" AND source_root_key IN ({marks})"
                " AND resets_at_utc > ? AND nominal_start_at_utc < ?",
                (*roots, lo.astimezone(UTC).isoformat(),
                 hi.astimezone(UTC).isoformat())):
            for raw in (start_raw, resets_raw):
                try:
                    value = dt.datetime.fromisoformat(
                        str(raw).replace("Z", "+00:00"))
                except (TypeError, ValueError):
                    continue
                if value.tzinfo is not None:
                    found.add(value.astimezone(UTC))
    return tuple(sorted(value.astimezone(UTC) for value in found
                        if lo <= value < hi))


#: The rollout identity a projected aggregate unit carries (#862 F3): a
#: compact rollup key has no path, conversation or session, and only the
#: aggregate views (periods, weekly, budget, quota, account cards, hero),
#: which never read them, are handed such units.
_CODEX_ROLLUP_IDENTITY = "\x1fcodex-rollup"


def _codex_time_slice(entries: Sequence[object], start: "dt.datetime | None",
                      end: "dt.datetime | None" = None) -> tuple[object, ...]:
    """The entries of a timestamp-ordered population (``_codex_incremental_
    entry_order``) with ``start <= timestamp < end``, found by bisection, so
    a view handed its own window never visits the rest (#862 F3)."""
    def bound(instant: dt.datetime) -> int:
        lo, hi = 0, len(entries)
        while lo < hi:
            mid = (lo + hi) // 2
            if getattr(entries[mid], "timestamp") < instant:
                lo = mid + 1
            else:
                hi = mid
        return lo
    lo = 0 if start is None else bound(start)
    hi = len(entries) if end is None else bound(end)
    return tuple(entries[lo:hi])


def _projected_codex_unit_entries(
    unit: object, *, speed: str, common: Mapping[str, object],
) -> "list[_ProjectedCodexEntry]":
    """One projected unit as its first-witness entry (exact sums) and, when
    it has more than one member, a zero entry at its last witness."""
    import _lib_exact_sum
    import _lib_read_models as rm
    saved_lane = rm.CODEX_CACHE_SAVED_LANES[speed]
    money = unit.money
    tokens = unit.tokens
    result = [_ProjectedCodexEntry(
        timestamp=rm.ts_from_us(unit.first[0]),
        input_tokens=int(tokens.get("input", 0)),
        cached_input_tokens=int(tokens.get("cached_input", 0)),
        output_tokens=int(tokens.get("output", 0)),
        reasoning_output_tokens=int(tokens.get("reasoning_output", 0)),
        total_tokens=int(tokens.get("reported_total", 0)),
        # §5.3a: the unit stands as one entry, so its money carries the
        # exact sum: an exact node over units then equals the same node over
        # their member entries bit for bit (`ExactFloat`).
        cost_usd=(_lib_exact_sum.ExactFloat(money[speed], "ieee")
                  if speed in money else 0.0),
        cache_entry_id=int(unit.first[1]),
        cache_lanes=(
            int(tokens.get("cached_clamped", 0)),
            int(tokens.get("uncached", 0)),
            _lib_exact_sum.ExactFloat(money[saved_lane], "ieee")
            if saved_lane in money else 0.0),
        **common)]
    if unit.n > 1:
        result.append(_ProjectedCodexEntry(
            timestamp=rm.ts_from_us(unit.last[0]),
            input_tokens=0, cached_input_tokens=0, output_tokens=0,
            reasoning_output_tokens=0, total_tokens=0, cost_usd=0.0,
            cache_entry_id=int(unit.last[1]), cache_lanes=(0, 0, 0.0),
            **common))
    return result


def _projected_codex_entries(
    units: Sequence[object], *, speed: str,
    classes: Mapping[tuple, object],
    session_of: "Callable[[object], object]",
    qualified_from: dt.datetime, attribute: bool = True,
) -> tuple[_ProjectedCodexEntry, ...]:
    """The projected contribution groups as qualified entries, in
    encounter order (the membership views' population).

    Project identity is resolved here from each identity class's merged
    ``cwd``/``git_json`` through the qualified reader's own resolution and
    the owner's observing memo (#1059), so a filesystem regroup the feed
    cannot see moves the projected rows exactly as it moves the cold ones.
    ``attribute=False`` (a partial-metadata generation) carries no project,
    as the cache-only rooted reader's entries carry none: that generation
    attributes through its per-identity map instead. ``session_of`` names a
    unit's session (the first entry's of its rollout, #862 F3 finding 3)."""
    import _lib_read_models as rm
    from _cctally_source_analytics import _CodexProjectResolution
    attribution: dict[tuple, tuple[str, str]] = {}
    if attribute:
        projects = _CodexProjectResolution(
            "git-root",
            resolver_cache=_lib_snapshot_cache.observing_project_memo())
        for identity, item in classes.items():
            resolved, label = projects.resolve(item.cwd, item.git_json)
            attribution[identity] = (
                opaque_project_key("codex", str(identity[0] or ""),
                                   resolved),
                label)
    result: list[_ProjectedCodexEntry] = []
    for unit in units:
        first_at = rm.ts_from_us(unit.first[0])
        identity = (unit.root_key, unit.conversation_key, unit.source_path)
        project_key, project_label = (
            attribution.get(identity, ("", ""))
            if first_at >= qualified_from else ("", ""))
        result.extend(_projected_codex_unit_entries(unit, speed=speed, common=dict(
            source_root_key=str(unit.root_key or ""),
            conversation_key=str(unit.conversation_key or ""),
            project_key=project_key,
            project_label=project_label,
            model=unit.model,
            session_id=str(session_of(unit) or ""),
            source_path=unit.source_path,
            account_key=str(unit.account_key or _lib_accounts.UNATTRIBUTED),
        )))
    result.sort(key=_codex_incremental_entry_order)
    return tuple(result)


def _projected_codex_rollup_entries(
    units: Sequence[object], *, speed: str,
) -> tuple[_ProjectedCodexEntry, ...]:
    """The projected compact rollup units as entries, in encounter order
    (the aggregate views' population, #862 F3 finding 4). A boundary-split
    unit's member rows keep their own identity; a whole rollup key carries
    `_CODEX_ROLLUP_IDENTITY` for its path and session, and its first entry
    sorts by the unit's cold tie-break (`CodexUnit.order`, #862 FR-D2 F9):
    the conversation and id of the cold reader's first member there."""
    keyed: list[tuple[tuple, _ProjectedCodexEntry]] = []
    for unit in units:
        path = unit.source_path or _CODEX_ROLLUP_IDENTITY
        order = getattr(unit, "order", None)
        produced = _projected_codex_unit_entries(unit, speed=speed, common=dict(
            source_root_key=str(unit.root_key or ""),
            conversation_key=str(unit.conversation_key or ""),
            project_key="",
            project_label="",
            model=unit.model,
            session_id=str(unit.session_id or _CODEX_ROLLUP_IDENTITY),
            source_path=path,
            account_key=str(unit.account_key or _lib_accounts.UNATTRIBUTED),
        ))
        for index, entry in enumerate(produced):
            key = _codex_incremental_entry_order(entry)
            if index == 0 and order is not None:
                key = (key[0], key[1], *order)
            keyed.append((key, entry))
    keyed.sort(key=lambda pair: pair[0])
    return tuple(entry for _key, entry in keyed)


@dataclass(frozen=True)
class _ProjectedCodexRead:
    """Everything a Codex capture reads from the projections under the
    build's matching Codex cut (#862 T10): the accounting capture, the
    accounting window's metadata-health partition and the detail-horizon
    verdict (both counted from ``codex_metadata_class`` and the contribution
    groups, never by a scan of the window's rows), and the rows the
    conversation-metadata path map is decided from."""

    accounting: "_CodexAccountingCapture"
    health: object
    detail_metadata_health: Mapping[str, object]
    metadata_scope: "tuple[tuple[str, ...], tuple[str, ...]]"
    identity_map: "Mapping[tuple[str, str, str], Mapping[str, object]] | None"


def _capture_projected_codex_accounting(
    context: DashboardReadContext,
    *,
    accounting_start: dt.datetime,
    accounting_end: dt.datetime,
    population_start: dt.datetime,
    boundaries: Sequence[dt.datetime],
    active_roots: tuple[str, ...],
) -> "_ProjectedCodexRead | None":
    """The Codex capture read from the projections under the build's
    matching Codex cut (#862 T10, §5.9), or None for the cold capture.

    One population over ``[population_start, accounting_end)`` serves the
    accounting window and the account cards' wider window alike; nothing
    here calls ``build_cached_codex_accounting``, the qualified or rooted
    readers, the thread-metadata inventory or the health scans.

    Every metadata health class is served (#862 T10 item 1): a window whose
    identities are all healthy, partial or inherited publishes the qualified
    generation; one holding a ``missing`` or ``malformed`` identity publishes
    the partial-metadata generation the cold path publishes for it (the
    cache-only population, attributed per accounting identity from the
    stored classes), with the same partition counts.

    None when no matching cut is installed, the cut moved, the display zone
    has an offset that is not whole quarter hours (a day would split a slot),
    or an identity of the window has no class row. A failed projection read
    raises: the provider build fails and the combined figures withhold
    (D6.8), never a silent fall back to the carrier."""
    import _cctally_read_model_query as rmq
    tz = ZoneInfo(context.display_tz_name) if context.display_tz_name else None
    for instant in (population_start, accounting_end):
        offset = (instant.astimezone(tz) if tz is not None
                  else instant.astimezone()).utcoffset()
        if offset is None or offset.total_seconds() % 900:
            return None
    window = rmq.Window.half_open_text(
        population_start.astimezone(UTC), accounting_end.astimezone(UTC))
    detail_window = rmq.Window.half_open_text(
        min(context.now_utc - CODEX_DETAIL_HORIZON,
            accounting_start).astimezone(UTC),
        max(context.now_utc, accounting_end).astimezone(UTC))
    # The cold health partition's own text range
    # (`load_codex_project_metadata_health`).
    health_window = rmq.Window.half_open_text(
        accounting_start.astimezone(UTC), accounting_end.astimezone(UTC))
    # I5e: this capture re-resolves every identity live, so it discharges a
    # requalify-all marker that stands before it reads.
    requalify_mark = _lib_snapshot_cache.codex_requalify_all_mark()
    # #888 S2 W1: the regroup generation this capture services, read after
    # the build's sweep and before it resolves anything.
    serviced_regroup = _lib_snapshot_cache.project_regroup_pending()

    # #862 F3 (Amendment R5a): two populations, each bounded by its own
    # readers' inputs. The membership views (sessions, projects, the cache
    # report, the metadata-health partition) read contribution groups over
    # the accounting window; the aggregate views (periods, weekly, budget,
    # quota, account cards, hero) read compact rollup keys over the wider
    # population window.
    group_window = health_window
    visible_from_us = rmq.to_us(context.range_start)

    def read(cut):
        # #862 FR-D2 F8: a row without a session identity in the population
        # window is one the cold build refuses wherever it converts it, while
        # a projected unit names its rollout segment by the first id; such a
        # window publishes what the cold capture publishes.
        if rmq.codex_lacks_session_identity(
                cut, window, conn=context.cache_conn):
            return None
        units = rmq.codex_population(
            cut, group_window, boundaries=boundaries, selector=context.speed,
            root_scope=context.codex_root_scope, conn=context.cache_conn)
        rollups = rmq.codex_population(
            cut, window, boundaries=boundaries, selector=context.speed,
            root_scope=context.codex_root_scope, rollup=True,
            conn=context.cache_conn)
        identities = {(u.root_key, u.conversation_key, u.source_path)
                      for u in units}
        classes = rmq.codex_identity_classes(
            cut, identities, conn=context.cache_conn)
        if any(identity not in classes for identity in identities):
            return None
        # Finding 3: a session row names the session of its rollout's first
        # visible entry, so one session id is read per rollout segment (the
        # first unit at or after the visible start, and the first before
        # it), never one per group.
        firsts: "dict[tuple, object]" = {}
        for u in units:
            segment = (u.root_key, u.source_path,
                       u.first[0] >= visible_from_us)
            firsts.setdefault(segment, u)
        session_ids = rmq.codex_entry_session_ids(
            cut, [u.first[1] for u in firsts.values()
                  if not (u.n == 1 and u.session_id is not None)],
            conn=context.cache_conn)
        detail_unqualified = rmq.codex_unqualified_entries(
            cut, detail_window, root_scope=context.codex_root_scope,
            conn=context.cache_conn)
        # Rows the cold parsers refuse reach no projection; the cold
        # partitions count them (I5e).
        refused = rmq.codex_refused_entries(
            cut, health_window, root_scope=context.codex_root_scope,
            conn=context.cache_conn)
        detail_unqualified += sum(rmq.codex_refused_entries(
            cut, detail_window, root_scope=context.codex_root_scope,
            conn=context.cache_conn).values())
        segment_sessions = {
            segment: (u.session_id if u.n == 1 and u.session_id is not None
                      else session_ids.get(u.first[1]))
            for segment, u in firsts.items()}
        # The published rows' metadata only: the visible rollouts' paths,
        # spellings and session ids.
        visible = [segment for segment in segment_sessions if segment[2]]
        paths = {(root, path) for root, path, _v in visible}
        sessions = {str(segment_sessions[segment] or "")
                    for segment in visible}
        scope = rmq.codex_metadata_scope(
            cut, paths,
            sessions={(root, session) for root in active_roots
                      for session in sessions if session},
            # A merged session row's `session_id_path` (the path under its
            # provider home), which its fallback lookup compares with an
            # item's stored path.
            spellings={_codex_session_path_key(path)[1]
                       for _root, path in paths},
            conn=context.cache_conn)
        pc = cut.of("codex")
        # The accounting ledger head in this same snapshot: what the
        # generation built here has consumed
        # (`codex_accounting_pending`).
        ledger_seq = _lib_snapshot_cache._codex_accounting_mutation_seq(
            context.cache_conn)
        return (units, rollups, classes, segment_sessions,
                detail_unqualified, refused, scope,
                (pc.generation, pc.applied_seq), ledger_seq,
                (cut.incarnation, pc.generation, pc.feed_epoch,
                 pc.pricing_digest))

    try:
        found = rmq.read_through("codex", read)
    except rmq.CutMoved:
        return None
    if found is rmq.MISS or found is None:
        return None
    (units, rollups, classes, segment_sessions, detail_unqualified, refused,
     scope, cut_name, ledger_seq, cut_identity) = found
    window_units = units
    missing_key = refused["missing_key"]
    missing_join = refused["missing_join"]
    malformed = refused["malformed"]
    total = missing_key + missing_join + malformed
    undecodable = 0
    for unit in window_units:
        total += unit.n
        if not unit.conversation_key:
            missing_key += unit.n
            continue
        health_class = classes[
            (unit.root_key, unit.conversation_key, unit.source_path)
        ].health_class
        if health_class == "missing":
            missing_join += unit.n
        elif health_class == "malformed":
            undecodable += unit.n
    # A row with a refused operand never reaches a contribution; the
    # refused-row membership supplies it under the reason the cold partition
    # files it (I5e).
    health = CodexProjectMetadataHealth(
        total_rows=total,
        qualified_rows=(total - missing_key - missing_join - undecodable
                        - malformed),
        missing_conversation_key_rows=missing_key,
        missing_thread_join_rows=missing_join,
        undecodable_metadata_rows=undecodable,
        malformed_accounting_rows=malformed,
    )
    metadata_incomplete = health.incomplete_rows > 0
    identity_map = None
    if metadata_incomplete:
        # `_codex_identity_map`'s decision per accounting identity, from the
        # stored classes: a refused or malformed identity is unattributed;
        # every other one attributes through the cache-side attribution over
        # its merged fields, resolved now (#1059).
        from _cctally_cache import _codex_conversation_project_attribution
        identity_map = {}
        for (root, conversation, path), item in classes.items():
            key = (str(root or ""), str(conversation or ""), str(path))
            if (not conversation
                    or item.health_class in rmq.CODEX_UNQUALIFIED_CLASSES):
                identity_map[key] = {"project_key": None,
                                     "project_label": None}
                continue
            # #888 S2 (V3): an observing memo per resolution, so a spelling
            # only this partial generation resolves joins the #1059 sweep;
            # a fresh one each time keeps the aliases of one resolution
            # from relabelling another's (a route gets a plain dictionary).
            project_key, project_label = (
                _codex_conversation_project_attribution(
                    key[0], item.cwd, item.git_json,
                    resolver_memo=(
                        _lib_snapshot_cache.observing_project_memo())))
            identity_map[key] = {"project_key": project_key,
                                 "project_label": project_label}

    def session_of(unit):
        if unit.n == 1 and unit.session_id is not None:
            return unit.session_id
        return segment_sessions.get(
            (unit.root_key, unit.source_path,
             unit.first[0] >= visible_from_us))

    entries = _projected_codex_entries(
        units, speed=context.speed, classes=classes, session_of=session_of,
        qualified_from=accounting_start, attribute=not metadata_incomplete)
    population = _projected_codex_rollup_entries(rollups, speed=context.speed)
    name = (
        "codex-projected-population-v2", *cut_name,
        _cache_database_identity(context.cache_conn), context.speed,
        active_roots, codex_root_scope_identity(context.codex_root_scope),
        accounting_start, metadata_incomplete,
    )
    # #862 T12 (§5.8): a request route's capture is request-local; it
    # consumes no provenance and discharges no obligation of the owner's.
    route = rmq.in_route()
    token = (_lib_snapshot_cache._mint_codex_accounting_provenance()
             if route else
             _codex_projected_provenance(
                 name, ledger_seq=ledger_seq,
                 requalifying=requalify_mark[0],
                 regroup_generation=serviced_regroup))
    # Every identity is resolved; a marker set since `requalify_mark` (while
    # this capture read) names an obligation it may not have seen.
    requalified = not route and (
        _lib_snapshot_cache.codex_requalify_all_mark() == requalify_mark)
    dashboard_module = sys.modules.get("_cctally_dashboard")
    if dashboard_module is not None:
        # The carrier's ledger cursor stops at its last cold capture while
        # the projections serve; drop it once so a later capture with no
        # matching cut starts cold (the T9 `SessionCache` rule).
        dashboard_module._rm_drop_cold_cache(
            "codex_accounting",
            _lib_snapshot_cache.reset_codex_accounting_cache_state)
    if requalified:
        # The drop may collapse forced paths into the marker; they were
        # forced before this capture read and resolved live with the rest,
        # so the marker's obligation is discharged as a cold capture
        # discharges it (#1059 §6.4).
        _lib_snapshot_cache.discharge_codex_requalify_all()
    accounting = _CodexAccountingCapture(
        qualified_entries=() if metadata_incomplete else entries,
        dirty_accounts=tuple(sorted({str(e.account_key)
                                     for e in (*entries, *population)})),
        changed_old=(),
        changed_new=(),
        entries=entries,
        metadata_incomplete=metadata_incomplete,
        failed_legs=(),
        population_signature=(*name, ("end", accounting_end)),
        provenance_token=token,
        projected_population=population,
        retention_identity=(
            "codex-retained-views-v1",
            _cache_database_identity(context.cache_conn), *cut_identity,
            context.speed, active_roots,
            codex_root_scope_identity(context.codex_root_scope),
            metadata_incomplete),
    )
    return _ProjectedCodexRead(
        accounting=accounting,
        health=health,
        detail_metadata_health=(
            build_metadata_health(
                "malformed_row_partial", incomplete_rows=detail_unqualified)
            if detail_unqualified > 0 else build_metadata_health("healthy")),
        metadata_scope=scope,
        identity_map=identity_map,
    )


def _capture_codex_accounting(
    context: DashboardReadContext,
    *,
    accounting_start: dt.datetime,
    accounting_end: dt.datetime,
    active_roots: tuple[str, ...],
    path_scope: object,
    incomplete_rows: int,
    failed_legs: tuple[str, ...] = (),
    leg_errors: "list[tuple[str, str]] | None" = None,
    inventory: "CodexThreadMetadataInventory | None" = None,
) -> _CodexAccountingCapture:
    """Read the incremental accounting carrier without folding public views.

    #862 T10: a build holding a matching Codex cut reads the projections
    instead (`_capture_projected_codex_accounting`); this is the cold path.

    #834 S2 (#828, #829): the caller passes the health read's ROW COUNT rather than
    a boolean, because the typed health result this capture returns has to
    report the count a malformed-row partial measured, and a boolean has
    already thrown it away.
    """
    # A warm accounting carrier may answer without calling either SQL reader.
    _require_codex_service_tier(context.cache_conn, speed=context.speed)
    metadata_incomplete = incomplete_rows > 0
    #: #834 S2 (#829). Set only when THIS capture's qualified read failed. The
    #: published health comes from the detail-horizon probe; a failure here
    #: overrides it, because a build whose own qualified read raised has not
    #: established anything about the rows.
    metadata_read_failed = False
    qualified_entries: tuple[object, ...] = ()
    dirty_accounts: tuple[str, ...] = ()
    changed_old: tuple[object, ...] = ()
    changed_new: tuple[object, ...] = ()
    population_signature: tuple | None = None
    # #857: set only by a qualified read that returned; every bypass keeps it.
    provenance_token: int | None = None
    # #872: the delta's base, under the same rule.
    base_population_signature: tuple | None = None
    base_provenance_token: int | None = None
    fallback_preparation: "_CodexFallbackPreparation | None" = None

    def prepare_fallback() -> None:
        """#888 S2 §5.3 step 1: collapse outstanding forced paths through the
        existing reset, then — before the fallback population is read —
        sample the requalify-all mark, pin the ledger head and the serviced
        regroup generation."""
        nonlocal fallback_preparation
        _lib_snapshot_cache.reset_codex_accounting_cache_state()
        fallback_preparation = _CodexFallbackPreparation(
            requalify_mark=_lib_snapshot_cache.codex_requalify_all_mark(),
            ledger_seq=_lib_snapshot_cache._codex_accounting_mutation_seq(
                context.cache_conn),
            regroup_generation=_lib_snapshot_cache.project_regroup_pending(),
        )

    def fallback_entries() -> tuple[object, ...]:
        nonlocal metadata_read_failed, failed_legs
        try:
            return load_cached_rooted_codex_accounting_entries(
                accounting_start, accounting_end, speed=context.speed,
                cache_conn=context.cache_conn,
                root_scope=context.codex_root_scope,
            )
        except QualifiedMetadataUnavailable as exc:
            # A failed SQLite read has no trustworthy rows. Keep the typed
            # transient carrier; deterministic identity refusals retain their
            # existing fail-loud path.
            if not isinstance(exc.__cause__, sqlite3.Error):
                raise
            metadata_read_failed = True
            failed_legs = (*failed_legs, "fallback_accounting")
            if leg_errors is not None:
                leg_errors.append(("fallback_accounting", type(exc).__name__))
            return ()
    # §4.6 rule 1: the qualified read is skipped when a leg before it has
    # already failed. Its result could not be published anyway, and issuing it
    # over a store whose metadata legs are failing only costs the tick.
    if not metadata_incomplete and not failed_legs:
        dashboard_module = sys.modules.get("_cctally_dashboard")
        if dashboard_module is not None:
            dashboard_module._RM_COLD_CACHES_DROPPED.discard("codex_accounting")
        try:
            cached_accounting = _lib_snapshot_cache.build_cached_codex_accounting(
                cache_conn=context.cache_conn,
                range_start=accounting_start,
                range_end=accounting_end,
                extra_signature=(
                    context.speed,
                    tuple(str(root) for root in path_scope.roots),
                    active_roots,
                    _cache_database_identity(context.cache_conn),
                    # #1108: a scope change starts the carrier cold.
                    codex_root_scope_identity(context.codex_root_scope),
                ),
                # #1059: one observing memo per load, so every spelling the
                # qualified resolution visits is registered for the regroup
                # sweep.
                load_all=lambda: load_qualified_codex_entries(
                    accounting_start,
                    accounting_end,
                    speed=context.speed,
                    sync=False,
                    cache_conn=context.cache_conn,
                    inventory=inventory,
                    project_resolver_cache=(
                        _lib_snapshot_cache.observing_project_memo()),
                    root_scope=context.codex_root_scope,
                ),
                load_paths=lambda identities: load_qualified_codex_entries(
                    accounting_start,
                    accounting_end,
                    speed=context.speed,
                    sync=False,
                    cache_conn=context.cache_conn,
                    source_identities=identities,
                    inventory=inventory,
                    project_resolver_cache=(
                        _lib_snapshot_cache.observing_project_memo()),
                    root_scope=context.codex_root_scope,
                ),
                path_of=lambda entry: (
                    str(entry.source_root_key), str(entry.source_path),
                ),
                account_of=lambda entry: str(entry.account_key),
                order_key=lambda entry: (
                    entry.timestamp,
                    str(entry.source_root_key),
                    str(entry.conversation_key),
                    int(entry.cache_entry_id),
                ),
                identity_of=lambda entry: int(entry.cache_entry_id),
            )
            qualified_entries = cached_accounting.entries
            dirty_accounts = cached_accounting.dirty_accounts
            changed_old = cached_accounting.changed_old
            changed_new = cached_accounting.changed_new
            population_signature = cached_accounting.population_signature
            provenance_token = cached_accounting.provenance_token
            base_population_signature = (
                cached_accounting.base_population_signature)
            base_provenance_token = cached_accounting.base_provenance_token
            entries: tuple[object, ...] = qualified_entries
        except QualifiedMetadataUnavailable as exc:
            _lib_log.get_logger("dashboard").warning(
                "Codex qualified metadata read became unavailable; using cache-only accounting fallback"
            )
            metadata_incomplete = True
            # #834 S2 (#829): only a TRANSIENT refusal overrides the published
            # health. A failure of the read established nothing about the rows,
            # so reporting a malformed-row partial would tell the reader to
            # rebuild a cache that is not the problem. A DETERMINISTIC refusal
            # does not override: the detail-horizon probe measures exactly that
            # class over a superset of this window, so its count is the
            # measured answer and this exception carries none.
            metadata_read_failed = getattr(exc, "transient", True)
            if metadata_read_failed:
                failed_legs = (*failed_legs, "qualified_accounting")
                if leg_errors is not None:
                    leg_errors.append(("qualified_accounting", type(exc).__name__))
            prepare_fallback()
            entries = fallback_entries()
            dirty_accounts = tuple(sorted({
                str(getattr(entry, "account_key", "") or
                    _lib_accounts.UNATTRIBUTED)
                for entry in entries
            }))
    else:
        prepare_fallback()
        entries = fallback_entries()
        dirty_accounts = tuple(sorted({
            str(getattr(entry, "account_key", "") or
                _lib_accounts.UNATTRIBUTED)
            for entry in entries
        }))
    return _CodexAccountingCapture(
        qualified_entries=qualified_entries,
        dirty_accounts=dirty_accounts,
        changed_old=changed_old,
        changed_new=changed_new,
        entries=tuple(entries),
        metadata_incomplete=metadata_incomplete,
        metadata_read_failed=metadata_read_failed,
        failed_legs=failed_legs,
        population_signature=(
            None if metadata_incomplete else population_signature),
        provenance_token=(
            None if metadata_incomplete else provenance_token),
        base_population_signature=(
            None if metadata_incomplete else base_population_signature),
        base_provenance_token=(
            None if metadata_incomplete else base_provenance_token),
        fallback_preparation=(
            fallback_preparation if metadata_incomplete else None),
    )


def _finalize_codex_fallback_consumption(
    accounting: _CodexAccountingCapture,
    conversation_metadata: "_CodexConversationMetadataRead",
) -> _CodexAccountingCapture:
    """Finalize a cold fallback capture's consumption, or decline (#888 S2).

    Spec §5.3 item 2b, steps 2–4. Only a deterministic fallback consumes:
    its conversation metadata and per-accounting-identity map succeeded,
    every metadata leg is empty (a late conversation-metadata failure
    included), its own read did not fail and the ledger head it pinned is
    readable. Then a fresh fallback token is minted, recorded as consumed
    with kind ``fallback`` (§5.6) and stamped on the capture, and the
    requalify-all mark sampled before the read is discharged only while it is
    unchanged and no forced path has arisen since, so a newer obligation
    stays pending. The population and delta-base signatures stay absent: a
    fallback generation never names a qualified population or a delta base,
    and the next qualified capture stays cold.

    A declined finalization publishes no eligible token and discharges no
    debt, so the generation keeps reading as pending and the next tick
    rebuilds. A later publication failure does not rewind a finalized one.
    """
    prepared = accounting.fallback_preparation
    if prepared is None:
        return accounting
    if (
        not accounting.metadata_incomplete
        or accounting.metadata_read_failed
        or accounting.failed_legs
        or conversation_metadata.error is not None
        or prepared.ledger_seq is None
    ):
        return replace(accounting, fallback_preparation=None)
    sc = _lib_snapshot_cache
    token = sc._consume_codex_accounting_provenance(
        sc._mint_codex_accounting_provenance(), kind="fallback",
        ledger_seq=prepared.ledger_seq,
        regroup_generation=prepared.regroup_generation)
    if (
        prepared.requalify_mark[0]
        and sc.codex_requalify_all_mark() == prepared.requalify_mark
        and not sc._codex_accounting_state().get(
            sc._CODEX_ACCOUNTING_FORCED_PATHS_KEY)
    ):
        sc.discharge_codex_requalify_all()
    return replace(accounting, provenance_token=token,
                   fallback_preparation=None)


@dataclass(frozen=True)
class AccountRegistryReading:
    """One provider's REAL account count, or the failure that hid it (#819).

    Exactly one of the two fields is set. The distinction is the whole point:
    the decoration gate used to resolve through a ``try`` whose bare
    ``except Exception`` returned ``False``, so a registry read that failed and
    a registry holding one account produced the identical answer and the two
    states were indistinguishable afterwards. #819's investigation needed that
    exception text and there was none to read.

    Both consumers of the registry read this one object: the R8 decoration gate
    in the Codex source build, and the ``account_scope`` the combined figure
    composes from. Two separate reads could disagree inside one tick — one
    decorating the envelope while the other withheld the combined figure for
    ``account_scope_unresolved`` — and
    ``test_one_codex_registry_reading_feeds_decoration_and_the_account_scope``
    measured exactly two Codex reads per tick before this existed.
    """

    count: int | None
    error: BaseException | None = None

    @property
    def decorated(self) -> bool:
        """R8: more than one REAL account, evaluated on the ESTABLISHED count.

        The threshold is ``_cctally_account.provider_is_decorated``'s own rule
        applied to the count this reading already holds, rather than a second
        query. An unresolved count is never decorated, because there is nothing
        to decorate by — but that withholding now travels with `error` and the
        named warning the build publishes, instead of looking like a healthy
        single-account install.
        """
        return self.count is not None and self.count > 1

    @property
    def account_scope(self) -> "dict[str, object] | None":
        """The published ``SourceDashboardState.account_scope``, or None.

        ``None`` is the fail-closed reading `_lib_dashboard_sources` turns into
        ``account_scope_unresolved``: composition withholds the combined figure
        rather than assuming a single account.
        """
        if self.count is None:
            return None
        return {"real_account_count": int(self.count)}


def read_account_registry(stats_conn, provider: str) -> AccountRegistryReading:
    """Read one provider's REAL account count once, reporting any failure.

    The ONE implementation of this read and of its catch policy. The catch is
    narrow on purpose, and the reasoning is the one
    ``_cctally_tui._tui_resolve_account_scope`` recorded when it was the only
    surface that refused to swallow: ``real_account_count`` is a single SELECT
    over ``accounts`` with no file I/O and no label lookups, so
    ``sqlite3.Error`` covers every failure the CALL can produce, and anything
    else is a real defect that must not be reported as an unreadable registry.
    ``ImportError`` is caught beside it because the deferred import is a
    different failure class from the query — an unimportable module is exactly
    the "count cannot be read" state — and letting it propagate would fail the
    whole tick instead of withholding one figure.
    """
    try:
        import _cctally_account
        return AccountRegistryReading(
            count=int(_cctally_account.real_account_count(stats_conn, provider)),
        )
    except (ImportError, sqlite3.Error) as exc:
        return AccountRegistryReading(
            count=None, error=without_tracebacks(exc))


@dataclass(frozen=True)
class CodexSourceCapture:
    """Every cache-backed input for a post-transaction Codex source build."""

    context: DashboardReadContext
    active_roots: tuple[str, ...]
    quota_observations: tuple[object, ...]
    projection_incoherent: bool
    ingest_backlog: object
    accounting_start: dt.datetime
    accounting_end: dt.datetime
    health: object
    #: #834 S2 (#828). The ONE detail-horizon probe result this generation
    #: carries, kept SEPARATE from `health` above: that one bounds the ~30-day
    #: accounting window and decides Projects availability, while this one
    #: bounds the year both detail routes read. Folding them would let a
    #: year-old malformed row withhold a thirty-day project ranking no figure
    #: of which ever counted it.
    detail_metadata_health: Mapping[str, object]
    accounting: _CodexAccountingCapture
    accounting_exists: bool
    accounting_exists_error: Exception | None
    #: #845 §4.5: the typed result, not a bare map. An empty store and a
    #: failed read produce identical maps, and the composition of §4.6 needs to
    #: tell them apart.
    conversation_metadata: "_CodexConversationMetadataRead"
    #: #819: the count OR the exception, never a boolean that cannot tell them
    #: apart. `AccountRegistryReading` states why, and the build threads this
    #: one object into both the decoration gate and the published
    #: `account_scope`.
    account_registry: AccountRegistryReading
    card_population: tuple[object, ...]
    breakdowns: Mapping
    overlay: _CodexSourceBuildOverlay
    quota_cache_stats_checkpoint: tuple[dict, int, int, int]
    account_card_fallbacks_checkpoint: int
    accounting_checkpoint: object
    #: #888 S2 item 3 (spec §5.4): the earliest instant at which the capped
    #: quota read above would select differently on this same evidence, or
    #: `None`. Folded into `codex_next_decision_at`.
    quota_selection_deadline: dt.datetime | None = None
    #: #973 FR1 (I11 b): why the quota read above was withheld (the
    #: recovery obligation, owed placement), or `None`.
    quota_withheld: str | None = None
    #: #1179: the panel reads that failed inside the capture, for the build
    #: that folds it (`_CODEX_READ_FAILURES`' shape).
    read_failures: Mapping = field(default_factory=dict)


def _drop_codex_source_generation(
    overlay: "_CodexSourceBuildOverlay", account_card_fallbacks: int,
) -> None:
    """Take this build's generation cold, without writing anything back.

    Used when the base generation has moved — a refused compare-and-swap, or an
    exception raised while another build published in between. The journal is
    ABANDONED rather than replayed, because every value in it predates both
    builds and replaying it would overwrite whatever the other build
    legitimately published.

    ALL TWELVE CACHES GO, not only the ones this build wrote to, and that is a
    correctness requirement rather than caution. Ten of them are fed by the
    accounting carrier's DELTA lists, not by its population: a build hands
    `_cached_codex_period_view` and its siblings `changed_old` and
    `changed_new`, and they apply that delta to what they already hold. The
    accounting state itself has to be reset here, because the checkpoint this
    build captured predates the winning build and restoring it would be a stale
    hit. A reset accounting state then reports its next reconstruction as cold
    with `changed_old` EMPTY and `changed_new` the whole population — so a
    period view that survived would add the entire population to a generation
    it already held and publish exactly double. Measured, not reasoned about:
    `tests/test_source_cache_degradation.py` compares published envelope bytes,
    and a partial clear published `cost_usd` and every token count at twice
    their value.

    The cost of that is real and is not reduced here. Under sustained
    concurrent share rendering and dashboard ticking, every refused publication
    costs both parties a full cold rebuild. Reducing it needs the derived
    caches to consume a population rather than a delta, or the accounting state
    and its consumers to move under one generation stamp — neither of which is
    a bounded change to this function. Recorded in spec section 5.2.
    """
    global _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS
    overlay.abandon()
    reset_codex_source_caches()
    # `_CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS` is enumerated `extra_state`, so it
    # is RESTORED from the checkpoint rather than left at the zero
    # `reset_codex_source_caches` writes. The value restored is this build's own
    # pre-build one, so an increment the winning build made in between is lost;
    # that is a diagnostic counter off by at most one build's fallbacks,
    # against a counter that otherwise described entries no longer resident.
    #
    # THE QUOTA MEMO'S OWN EVICTION AND FALLBACK COUNTERS ARE DELIBERATELY NOT
    # RESTORED HERE, and the asymmetry is a decision rather than an oversight.
    # `reset_codex_quota_observation_cache` zeroes
    # `_CODEX_QUOTA_OBSERVATION_CACHE_EVICTIONS` and `..._FALLBACKS`, and this
    # path leaves them at zero. Those two describe what that memo currently
    # holds — how many windows it has given up and how many it declined to
    # admit — and this path has just emptied it, so zero is the true reading
    # for an empty memo. The account-card counter is different in kind: it
    # counts BUILDS that fell back, not entries that are resident, so zeroing
    # it would erase work the process really did. `CODEX_SOURCE_OVERLAY_BUNDLE`
    # states the same split from the other side, under `not_rolled_back`.
    _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS = int(account_card_fallbacks)


def _restore_codex_source_capture(capture: CodexSourceCapture) -> None:
    """Discard this build's generation, restoring what preceded it.

    The mappings are restored from the build's own journal, so only the keys it
    touched move. The three pieces of extra state named in
    `CODEX_SOURCE_OVERLAY_BUNDLE` are small enough to have been copied outright
    at capture and are restored the way they always were.

    UNLESS THE BASE GENERATION HAS MOVED, in which case there is nothing to
    restore to. The exception path and the refused-publication path used to
    differ here: the second reset the caches and the first replayed its journal
    over whatever the other build had published. Every reachable case
    self-corrected to an unnecessary miss rather than a stale hit, but only
    because the signature-bearing caches store their signature inside the value
    and compare it on read — the safety lived two functions away rather than in
    the discard. It lives here now, and the two paths take the same decision.
    """
    global _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS
    if capture.overlay.base_moved():
        _drop_codex_source_generation(
            capture.overlay, capture.account_card_fallbacks_checkpoint)
        return
    capture.overlay.discard()
    _restore_quota_observation_cache_checkpoint(
        capture.quota_cache_stats_checkpoint)
    _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS = (
        capture.account_card_fallbacks_checkpoint)
    _lib_snapshot_cache.restore_codex_accounting_cache_state(
        capture.accounting_checkpoint)


def capture_codex_source_state(
    context: DashboardReadContext,
    *,
    path_scope: object,
) -> CodexSourceCapture:
    """Capture Codex cache evidence without constructing public view models."""
    global _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS
    overlay = _open_codex_source_overlay()
    quota_cache_stats_checkpoint = _quota_observation_cache_checkpoint()
    account_card_fallbacks_checkpoint = _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS
    accounting_checkpoint = (
        _lib_snapshot_cache.checkpoint_codex_accounting_cache_state()
    )
    try:
        active_roots = tuple(sorted(
            str(row[0]) for row in context.cache_conn.execute(
                "SELECT source_root_key FROM codex_source_roots"
            )
        ))
        # #888 S2 item 3: the instant this capped selection next changes by
        # time alone, read in the same pass.
        selection_deadline = QuotaSelectionDeadline()
        quota_withheld: list = []
        with _lib_perf.phase("source.quota"):
            quota_observations = tuple(_cached_codex_quota_observations(
                source_root_keys=codex_quota_roots(
                    active_roots, context.codex_root_scope),
                cache_conn=context.cache_conn,
                stats_conn=context.stats_conn,
                stats_identity=context.stats_identity,
                memoize=False,
                captured_at_or_after=(
                    context.now_utc - dt.timedelta(days=DASHBOARD_QUOTA_RECENT_DAYS)
                ),
                active_at=context.now_utc,
                max_rows=DASHBOARD_QUOTA_OBSERVATION_LIMIT,
                selection_deadline=selection_deadline,
                withheld_reason_out=quota_withheld,
            ))
        with _lib_perf.phase("source.projection"):
            projection_incoherent = not codex_projection_coherence(context).coherent
        ingest_backlog = _codex_ingest_backlog_wire(context.cache_conn)
        accounting_end = context.now_utc + dt.timedelta(microseconds=1)
        accounting_start = context.range_start
        if context.codex_budget is not None:
            try:
                _period, budget_start, _budget_end = (
                    _configured_codex_budget_window(context)
                )
            except Exception:
                _warn_codex_budget_window_once("accounting_range")
            else:
                accounting_start = min(accounting_start, budget_start)
        with _lib_perf.phase("source.accounting"):
            leg_errors: "list[tuple[str, str]]" = []
            failed_legs: tuple[str, ...] = ()
            inventory = None
            # #862 T10: with a matching Codex cut the whole capture reads the
            # projections — the population, both health partitions and the
            # rows the metadata path map is decided from — and the cold legs
            # below run only when it declines. The projected population
            # starts where the account cards' can (the earliest of the range,
            # the trailing seven days and every live cycle), so one read
            # serves both.
            projected = None
            import _cctally_read_model_query as _rmq
            if _rmq.build_cut("codex") is not None:
                try:
                    projection_cycles = _resolve_codex_weekly_cycle(
                        quota_observations, context.now_utc)
                except CodexCycleUnavailable:
                    projection_cycles = ()
                population_start = min(
                    accounting_start, context.range_start,
                    context.now_utc - dt.timedelta(
                        minutes=ACCOUNT_WEEKLY_WINDOW_MINUTES),
                    *(cyc.start_at for cyc in projection_cycles))
                projected = _capture_projected_codex_accounting(
                    context, accounting_start=accounting_start,
                    accounting_end=accounting_end,
                    population_start=population_start,
                    boundaries=_codex_population_boundaries(
                        context, quota_observations=quota_observations,
                        quota_roots=codex_quota_roots(
                            active_roots, context.codex_root_scope),
                        instants=(accounting_start, context.range_start,
                                  population_start),
                        lo=population_start, hi=accounting_end),
                    active_roots=active_roots)
            if projected is not None:
                health = projected.health
                detail_metadata_health = projected.detail_metadata_health
                accounting = projected.accounting
            else:
                inventory = _codex_build_metadata_inventory(context.cache_conn)
                # §4.6, the first taxonomy hole.
                # `load_codex_project_metadata_health` had no local
                # classification `try`, so a SQLite failure here propagated
                # to the broad handler below and failed the provider
                # outright. It is a leg now.
                try:
                    health = load_codex_project_metadata_health(
                        cache_conn=context.cache_conn,
                        start=accounting_start,
                        end=accounting_end,
                        inventory=inventory,
                        root_scope=context.codex_root_scope,
                    )
                except sqlite3.Error as exc:
                    failed_legs = (*failed_legs, "accounting_health")
                    leg_errors.append(("accounting_health", type(exc).__name__))
                    health = CodexProjectMetadataHealth(
                        total_rows=0, qualified_rows=0,
                        missing_conversation_key_rows=0,
                        missing_thread_join_rows=0,
                        undecodable_metadata_rows=0,
                    )
                detail_metadata_health, probe_error = (
                    _probe_codex_detail_metadata_health_leg(
                        context, inventory, accounting_start, accounting_end))
                if probe_error is not None:
                    failed_legs = (*failed_legs, "detail_probe")
                    leg_errors.append(
                        ("detail_probe", type(probe_error).__name__))
                accounting = _capture_codex_accounting(
                    context,
                    accounting_start=accounting_start,
                    accounting_end=accounting_end,
                    active_roots=active_roots,
                    path_scope=path_scope,
                    incomplete_rows=health.incomplete_rows,
                    failed_legs=failed_legs,
                    leg_errors=leg_errors,
                    inventory=inventory,
                )
        try:
            accounting_exists = has_cached_codex_accounting_entries(
                cache_conn=context.cache_conn,
                root_scope=context.codex_root_scope)
            accounting_exists_error = None
        except Exception as exc:
            # This probe is semantically relevant only when quota evidence
            # cannot resolve a native cycle. Capture the fault beside the
            # value, then defer it until the build knows that branch is live.
            accounting_exists = False
            accounting_exists_error = without_tracebacks(exc)
        conversation_metadata = _codex_conversation_metadata(
            context.cache_conn,
            inventory=inventory,
            accounting_entries=accounting.entries,
            read_titles=accounting.projected_population is None,
            # §4.4: the identity map's trigger is the accounting-window gate,
            # not the carrier. It is consulted exactly when the qualified read
            # was skipped and the partial fold runs, and a healthy generation
            # never consults it.
            build_identity_map=accounting.metadata_incomplete,
            # #862 T10 item 2: a projected capture reads the published rows'
            # metadata only, and its identity map from the stored classes.
            scope=projected.metadata_scope if projected is not None else None,
            identity_map=(
                projected.identity_map if projected is not None else None),
        )
        if conversation_metadata.error is not None:
            accounting = replace(
                accounting,
                failed_legs=(*accounting.failed_legs, "conversation_metadata"),
            )
            leg_errors.append(
                ("conversation_metadata",
                 type(conversation_metadata.error).__name__))
        # #888 S2 item 2b: a cold fallback consumes only now, once its
        # metadata and identity map are known to have succeeded.
        accounting = _finalize_codex_fallback_consumption(
            accounting, conversation_metadata)
        if accounting.failed_legs:
            # ONE server-side line naming the sorted failed legs and their
            # exception classes, so a transient generation can be diagnosed
            # without guessing which read raised.
            _lib_log.get_logger("dashboard").warning(
                "Codex metadata legs failed (%s); publishing a retryable "
                "transient health result for this generation",
                ", ".join(
                    f"{leg}:{error}"
                    for leg, error in sorted(leg_errors, key=lambda pair: pair[0])
                ),
            )
        with _lib_perf.phase("source.accounts"):
            account_registry = read_account_registry(
                context.stats_conn, "codex")
        decorated = account_registry.decorated
        card_population_start = accounting_start
        if decorated:
            card_population_start = min(
                context.range_start,
                context.now_utc - dt.timedelta(
                    minutes=ACCOUNT_WEEKLY_WINDOW_MINUTES),
                accounting_start,
            )
        else:
            # The undecorated parent has no account cards. It needs an earlier
            # population only when a healthy representative cycle actually
            # resolves; an unresolved narrow share must not pay for a seven-day
            # read whose rows no published domain can consume.
            try:
                captured_cycles = _resolve_codex_weekly_cycle(
                    quota_observations, context.now_utc)
            except CodexCycleUnavailable:
                captured_cycles = ()
            if captured_cycles:
                card_population_start = min(
                    accounting_start, captured_cycles[0].start_at)
        card_population = (
            # #862 F3: the cards and the hero are aggregate views, so a
            # projected capture hands them its rollup units.
            _codex_time_slice(accounting.projected_population,
                              card_population_start)
            if accounting.projected_population is not None
            else accounting.entries
            if card_population_start == accounting_start
            else load_cached_rooted_codex_accounting_entries(
                card_population_start,
                accounting_end,
                speed=context.speed,
                cache_conn=context.cache_conn,
                root_scope=context.codex_root_scope,
            )
        )
        with _lib_perf.phase("source.models"), \
                _noting_codex_read_failures({}) as read_failures:
            breakdowns = _capture_quota_breakdown_evidence(
                context, quota_observations)
        return CodexSourceCapture(
            context=context,
            active_roots=active_roots,
            quota_observations=quota_observations,
            projection_incoherent=projection_incoherent,
            ingest_backlog=ingest_backlog,
            accounting_start=accounting_start,
            accounting_end=accounting_end,
            health=health,
            detail_metadata_health=detail_metadata_health,
            accounting=accounting,
            accounting_exists=accounting_exists,
            accounting_exists_error=accounting_exists_error,
            conversation_metadata=conversation_metadata,
            account_registry=account_registry,
            card_population=tuple(card_population),
            breakdowns=breakdowns,
            overlay=overlay,
            quota_cache_stats_checkpoint=quota_cache_stats_checkpoint,
            account_card_fallbacks_checkpoint=(
                account_card_fallbacks_checkpoint),
            accounting_checkpoint=accounting_checkpoint,
            quota_selection_deadline=selection_deadline.at,
            quota_withheld=quota_withheld[0] if quota_withheld else None,
            read_failures=read_failures,
        )
    except BaseException:
        # The same decision `_restore_codex_source_capture` takes, made here
        # because the capture object does not exist yet to pass to it. Every
        # exit, because an open journal holds the source gate (#1199: a
        # refused stats read ends the build with a `BaseException`).
        if overlay.base_moved():
            _drop_codex_source_generation(
                overlay, account_card_fallbacks_checkpoint)
            raise
        overlay.discard()
        _restore_quota_observation_cache_checkpoint(
            quota_cache_stats_checkpoint)
        _CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS = (
            account_card_fallbacks_checkpoint)
        _lib_snapshot_cache.restore_codex_accounting_cache_state(
            accounting_checkpoint)
        raise


def build_codex_source_state_from_capture(
    capture: CodexSourceCapture,
    *,
    data_version: str,
    path_scope: object,
    prior_hero_cohort: "Mapping[str, object] | None" = None,
) -> SourceDashboardState:
    """Fold one captured Codex generation without issuing cache SQL."""
    try:
        with _lib_perf.phase("source.serialization"), \
                _noting_codex_read_failures({
                    key: set(reads)
                    for key, reads in capture.read_failures.items()}):
            result = _build_codex_source_state(
                capture.context,
                data_version=data_version,
                path_scope=path_scope,
                capture=capture,
                prior_hero_cohort=prior_hero_cohort,
            )
    except BaseException:   # see `capture_codex_source_state`
        _restore_codex_source_capture(capture)
        raise
    if capture.overlay.route:
        # #862 FIX5: a route's generation serves only its request. Its
        # journal was opened alone under the gate, so the restore replays
        # exactly the route's own writes over the owner's generation.
        _restore_codex_source_capture(capture)
        return result
    if not capture.overlay.publish():
        # Another build published into the base generation this one started
        # from — the share render on an HTTP request thread reaching the same
        # module-global caches as the synchronized builder. Neither generation
        # is trustworthy as a mixture, so the caches this build wrote to go
        # cold and the next build reconstructs them. The RESULT is still
        # returned, because it was folded from this build's own captured
        # evidence and is internally consistent.
        _drop_codex_source_generation(
            capture.overlay, capture.account_card_fallbacks_checkpoint)
    # Admission runs AFTER publication, so its eviction is a change to the
    # published generation rather than a tentative one a discard would undo.
    enforce_codex_source_accelerator_bounds()
    return result


def build_codex_source_state(
    context: DashboardReadContext,
    *,
    data_version: str,
    prior_hero_cohort: "Mapping[str, object] | None" = None,
) -> SourceDashboardState:
    """Build Codex data strictly from the coordinated cache/stats reads.

    No sync, rollout scan, CLI parser, or fallback is reachable from this
    adapter.  Period and session arithmetic remains delegated to the shipped
    S3 view kernels, preserving the CLI's inclusive-token vocabulary.

    The whole read runs under ONE ``codex_path_scope`` (#566 §5.1 item 1), so
    the merged parent view and every per-account child share a single session
    root resolution and a single parse per distinct session file. The scope is
    opened here rather than further out because this is the boundary that owns
    every Codex session view in the build, and it is discarded when the read
    returns.
    """
    # #583 S5: this memo now survives across builds. It may do so ONLY because
    # its key carries the stats-side identity as well as the cache legs -- see
    # `_codex_quota_reuse_identity`. The clear that used to stand here existed
    # because a decoration or account-registry change advances no cache.db leg
    # and so could not move a cache-only key. Do not narrow that identity.
    import _cctally_read_model_query as rmq
    with contextlib.ExitStack() as stack:
        if rmq.in_route():
            # #862 FIX5: a route's fold, whether or not the caller declared
            # it (the share route does, cut or no cut).
            stack.enter_context(route_private_codex_fold())
        path_scope = stack.enter_context(codex_path_scope())
        capture = capture_codex_source_state(
            context, path_scope=path_scope)
        return build_codex_source_state_from_capture(
            capture, data_version=data_version, path_scope=path_scope,
            prior_hero_cohort=prior_hero_cohort)


def _build_codex_cycle_accounting(
    rows: Iterable[object],
    *,
    now_utc: dt.datetime,
    display_tz_name: str | None,
    speed: str,
) -> tuple[list[CodexEntry], float]:
    """Price the hero's already-captured native-cycle accounting rows."""
    entries = _codex_entries_from_accounting(rows)
    cost_usd = build_codex_daily_view(
        entries,
        now_utc=now_utc,
        tz_name=display_tz_name,
        speed=speed,
    ).total_cost_usd
    return entries, cost_usd


def _build_codex_source_state(
    context: DashboardReadContext,
    *,
    data_version: str,
    path_scope: object,
    capture: "CodexSourceCapture | None" = None,
    prior_hero_cohort: "Mapping[str, object] | None" = None,
) -> SourceDashboardState:
    active_roots = (
        capture.active_roots
        if capture is not None
        else tuple(sorted(
            str(row[0]) for row in context.cache_conn.execute(
                "SELECT source_root_key FROM codex_source_roots"
            )
        ))
    )
    # #1108 §3.4: every DISPLAYED quota read names only current roots.
    quota_roots = codex_quota_roots(active_roots, context.codex_root_scope)
    # This read is a function of the tick instant, so it does NOT reuse across
    # ticks and the cross-build memo above cannot help it. Both bounds move
    # with `context.now_utc`, which in production is the tick's wall clock
    # (`bin/_cctally_tui.py`: `now_utc or dt.datetime.now(dt.timezone.utc)`).
    #
    # It cannot be made reusable by loading a memoizable superset and filtering
    # in memory, and the reason is a property of the loader rather than of this
    # call: `max_rows` is a SQL `LIMIT` under an `ORDER BY` whose leading term
    # is `resets_at_utc > active_at`, so a superset truncates a DIFFERENT set of
    # rows; and `_apply_codex_window_attribution_overlay` plus
    # `adopt_unidentified_observations` are population-dependent folds run after
    # the bound, so a wider population can change the account a retained
    # observation carries. Filtering a superset would therefore change the
    # published answer, not just its cost.
    #
    # Measured on a copy of the real store (276,391 retained Codex quota rows),
    # warm, five samples after one untimed warm-up: 222.5 ms median per tick,
    # range 210.7-231.3 ms.
    #
    # As a share, that is 13.9% of 1.60 s, and the denominator has to be named:
    # 1.60 s is the sum of the three quota call sites when each is timed ALONE
    # and UN-profiled on that store (this bounded read 222.5 ms, the five-hour
    # correlation read 209.6 ms, the doctor's all-history `latest_per_identity`
    # read 1,164.7 ms). The S5 measurement record's 2.571 s for
    # `load_codex_quota_observations` is a cProfile total instead, so putting an
    # un-profiled numerator over it reads about 8% and understates the share.
    # Either way the site is well under the threshold that would have required a
    # superset fix, which is why the design conclusion above stands. The
    # doctor's read is about 73% of the un-profiled total and this memo never
    # sees it.
    if capture is not None:
        quota_observations = capture.quota_observations
        quota_selection_deadline = capture.quota_selection_deadline
        quota_withheld = capture.quota_withheld
    else:
        # #888 S2 item 3: this builder's own read carries its own deadline.
        selection_deadline = QuotaSelectionDeadline()
        withheld_out: list = []
        quota_observations = _cached_codex_quota_observations(
            source_root_keys=quota_roots,
            cache_conn=context.cache_conn,
            stats_conn=context.stats_conn,
            stats_identity=context.stats_identity,
            # A key carrying the tick instant cannot match a retained entry, so the
            # memo is bypassed rather than asked. On the share path
            # `stats_identity` is None as well, and establishing an identity for an
            # unreachable key cost 35 ms of stats.db work per render.
            memoize=False,
            captured_at_or_after=(
                context.now_utc - dt.timedelta(days=DASHBOARD_QUOTA_RECENT_DAYS)
            ),
            active_at=context.now_utc,
            max_rows=DASHBOARD_QUOTA_OBSERVATION_LIMIT,
            selection_deadline=selection_deadline,
            withheld_reason_out=withheld_out,
        )
        quota_selection_deadline = selection_deadline.at
        quota_withheld = withheld_out[0] if withheld_out else None
    projection_incoherent = (
        capture.projection_incoherent
        if capture is not None
        else not codex_projection_coherence(context).coherent
    )
    ingest_backlog = (
        capture.ingest_backlog
        if capture is not None
        else _codex_ingest_backlog_wire(context.cache_conn)
    )
    # The cache reader's established report surface treats the ``now`` instant
    # as inclusive.  The qualified adapter is half-open, so extend only its
    # query/result boundary by one microsecond and keep all live budget sums
    # explicitly half-open at ``now`` below.
    accounting_end = (
        capture.accounting_end
        if capture is not None
        else context.now_utc + dt.timedelta(microseconds=1)
    )
    accounting_start = (
        capture.accounting_start
        if capture is not None
        else context.range_start
    )
    if capture is None and context.codex_budget is not None:
        # #556 S5 Unit 2 (Unit 1 review R6, widened) — this is the SECOND
        # unguarded call to the window resolver, and unlike
        # `_codex_budget_cost_events` it had no boundary of its own. It sits
        # outside every other `try` in this function, so an unresolvable window
        # escaped into `_tui_build_source_bundle`'s `source_build_failed`
        # handler and destroyed the entire Codex provider's data — the exact
        # failure §3.5 exists to prevent, reached from a different line.
        #
        # Degrading to the un-widened accounting range cannot publish a false
        # figure: the same failure reaches `_codex_budget_status_domain`, which
        # nulls the status and names `budget_compute_failed`.
        try:
            _period, budget_start, _budget_end = _configured_codex_budget_window(context)
        except Exception:
            _warn_codex_budget_window_once("accounting_range")
        else:
            accounting_start = min(accounting_start, budget_start)
    builder_leg_errors: "list[tuple[str, str]]" = []
    builder_failed_legs: tuple[str, ...] = ()
    builder_inventory: "CodexThreadMetadataInventory | None" = None
    if capture is not None:
        health = capture.health
        detail_metadata_health = capture.detail_metadata_health
        accounting_capture = capture.accounting
    else:
        builder_inventory = _codex_build_metadata_inventory(context.cache_conn)
        try:
            health = load_codex_project_metadata_health(
                cache_conn=context.cache_conn,
                start=accounting_start,
                end=accounting_end,
                inventory=builder_inventory,
                root_scope=context.codex_root_scope,
            )
        except sqlite3.Error as exc:
            builder_failed_legs = (*builder_failed_legs, "accounting_health")
            builder_leg_errors.append(("accounting_health", type(exc).__name__))
            health = CodexProjectMetadataHealth(
                total_rows=0, qualified_rows=0,
                missing_conversation_key_rows=0, missing_thread_join_rows=0,
                undecodable_metadata_rows=0,
            )
        detail_metadata_health, builder_probe_error = (
            _probe_codex_detail_metadata_health_leg(
                context, builder_inventory, accounting_start, accounting_end))
        if builder_probe_error is not None:
            builder_failed_legs = (*builder_failed_legs, "detail_probe")
            builder_leg_errors.append(
                ("detail_probe", type(builder_probe_error).__name__))
        accounting_capture = _capture_codex_accounting(
            context,
            accounting_start=accounting_start,
            accounting_end=accounting_end,
            active_roots=active_roots,
            path_scope=path_scope,
            incomplete_rows=health.incomplete_rows,
            failed_legs=builder_failed_legs,
            leg_errors=builder_leg_errors,
            inventory=builder_inventory,
        )
    qualified_entries = accounting_capture.qualified_entries
    accounting_dirty_accounts = accounting_capture.dirty_accounts
    accounting_changed_old = accounting_capture.changed_old
    accounting_changed_new = accounting_capture.changed_new
    accounting_entries = accounting_capture.entries
    metadata_incomplete = accounting_capture.metadata_incomplete
    # #872 G1: a delta reaches the derived layer only while the layer's
    # coherence record names the delta's BASE. A cold carrier result has no
    # base, and a record that names anything else — an overflow-cleared or
    # reset carrier, a moved visible start, a skipped generation, a vanished
    # account — means the retained state is not what the delta is relative
    # to. Every delta-advanced derived cache is then discarded, and each
    # consumer derives from the full population through its own cold path.
    derived_base_name = _codex_visible_population_name(
        accounting_capture.base_population_signature,
        accounting_capture.base_provenance_token, context.range_start)
    derived_current_name = _codex_visible_population_name(
        accounting_capture.population_signature,
        accounting_capture.provenance_token, context.range_start)
    prior_coherence = _codex_derived_coherence()
    if derived_base_name is None or prior_coherence.name != derived_base_name:
        reset_codex_account_scope_cache(keep_counters=True, keep_retained=True)
        prior_coherence = _CodexDerivedCoherence(None, frozenset())

    conversation_metadata_read = (
        capture.conversation_metadata
        if capture is not None
        else _codex_conversation_metadata(
            context.cache_conn,
            inventory=builder_inventory,
            accounting_entries=accounting_entries,
            build_identity_map=metadata_incomplete,
            read_titles=accounting_capture.projected_population is None,
        )
    )
    # Restored with the typed result of §4.5: this map used to be handed
    # to the folds as a `MappingProxyType`, and the read now returns a
    # dataclass whose `metadata` member is the same dict, so the
    # read-only view moves here, where both the captured and the
    # capture-less path consume it.
    conversation_metadata = MappingProxyType(
        conversation_metadata_read.metadata)
    task_titles: "_CodexTaskTitles | None" = None
    if accounting_capture.projected_population is not None:
        # #862 §7.3: the names of the published rows only, read by the
        # session wires and re-read before installation.
        task_titles = _CodexTaskTitles()
        conversation_metadata = _TitledCodexMetadata(
            conversation_metadata, task_titles)
    conversation_identity_metadata = (
        conversation_metadata_read.by_accounting_identity)
    conversation_metadata_failed = conversation_metadata_read.error is not None
    if capture is None:
        # #888 S2 item 2b: the capture-less path applies the same
        # finalization rule (the captured one finalized inside the capture).
        accounting_capture = _finalize_codex_fallback_consumption(
            accounting_capture, conversation_metadata_read)
    # §4.6 rule 1. A transient generation is one where ANY metadata leg failed
    # with a genuine `sqlite3.Error` or a `transient=True` refusal. It
    # publishes no Codex project rows anywhere, says so on the chip, and is
    # never retained by a reuse or retention gate, so the next tick rebuilds.
    codex_failed_legs = tuple(accounting_capture.failed_legs)
    if conversation_metadata_failed and (
        "conversation_metadata" not in codex_failed_legs
    ):
        codex_failed_legs = (*codex_failed_legs, "conversation_metadata")
        builder_leg_errors.append(
            ("conversation_metadata",
             type(conversation_metadata_read.error).__name__))
    if capture is None and codex_failed_legs:
        # The capture path emits this line itself; on the direct builder path
        # it is emitted here, once, naming the sorted failed legs and their
        # exception classes.
        _lib_log.get_logger("dashboard").warning(
            "Codex metadata legs failed (%s); publishing a retryable "
            "transient health result for this generation",
            ", ".join(
                f"{leg}:{error}"
                for leg, error in sorted(
                    builder_leg_errors, key=lambda pair: pair[0])
            ) or ", ".join(sorted(codex_failed_legs)),
        )
    metadata_transient = bool(codex_failed_legs)

    # Derived HERE rather than beside `health`, because `metadata_incomplete`
    # is reassigned on the line above and the message has to answer for the
    # state that is actually published. Computed early, a transient read
    # failure — which leaves `health.incomplete_rows` at zero — selected the
    # rebuild sentence, so the chip told the reader to rebuild a Codex cache
    # for a SQLite error that will retry on its own. That is the exact
    # conflation #829 exists to end, and the detail note already avoided it
    # while this message did not.
    #
    # `metadata_read_failed` is tested FIRST, and that ordering is currently
    # DEFENSIVE rather than load-bearing: `_capture_codex_accounting` issues
    # the qualified read only under `if not metadata_incomplete:`, so a window
    # holding malformed rows never attempts the read that could fail, and the
    # two conditions are mutually exclusive on every path today. Both orders
    # therefore produce identical output over every reachable state, verified
    # in a browser. The order is stated this way round so that REMOVING that
    # gate — making the pair reachable — cannot silently make the chip advise
    # a rebuild while the carrier it sits beside reports a retryable transient
    # failure. NO TEST COVERS THE PAIR, deliberately: the gate decides before
    # the call, so patching `load_qualified_codex_entries` does not reach it
    # either, and a test that tries asserts a state nothing can produce. One
    # was written during #834 S2 and removed for exactly that reason.
    #
    # The count is the accounting window's, matching this warning's own scope;
    # the carrier's count comes from the detail-horizon probe over a superset,
    # so the two are deliberately not the same number.
    metadata_warning_message = (
        "Codex project metadata could not be read for this build; it will "
        "retry on the next refresh."
        if metadata_transient
        else f"{health.incomplete_rows} Codex accounting row(s) could not be "
        "used; run `cctally cache-sync --source codex --rebuild`."
        if health.malformed_accounting_rows > 0
        else f"{health.incomplete_rows} Codex accounting row(s) lack project "
        "metadata; run `cctally cache-sync --source codex --rebuild`."
        if health.incomplete_rows > 0
        else "Codex project metadata could not be read; "
        "run `cctally cache-sync --source codex --rebuild`."
    )
    cycles_all: list[CodexCycleBoundary] = []
    try:
        # Per-account list (#341 Task 2). ``cycles_all`` drives the per-account
        # hero cards (Task 4, gated on decoration); ``cycle`` stays the first
        # account's boundary (sorted by account_key) as the interim single hero —
        # for a single-account install this IS today's single boundary
        # (byte-stable), and a multi-account install no longer degrades to
        # `conflicting`.
        cycles_all = _resolve_codex_weekly_cycle(quota_observations, context.now_utc)
        cycle = cycles_all[0] if cycles_all else None
    except CodexCycleUnavailable:
        # #556 S1 §4.1: the reason no longer moves a freshness axis. A
        # `stale` reason is observation AGE, which `quota` owns; every reason
        # here leaves `cycle` unresolved, which `cycle_failure` below turns
        # into the hero failure the accounting axis actually reports.
        cycle = None
    if cycle is None and capture is not None:
        if capture.accounting_exists_error is not None:
            # A copy: the frames it crosses hold the capture (#1104).
            raise copy.copy(capture.accounting_exists_error) \
                from capture.accounting_exists_error
        accounting_exists = capture.accounting_exists
    elif cycle is None:
        accounting_exists = has_cached_codex_accounting_entries(
            cache_conn=context.cache_conn,
            root_scope=context.codex_root_scope)
    else:
        accounting_exists = False
    cycle_failure = cycle is None and accounting_exists
    hero_failure = projection_incoherent or cycle_failure
    if cycle is None or hero_failure:
        cycle_entries: list[CodexEntry] = []
        cycle_cost_usd: float | None = None if hero_failure else 0.0
    else:
        cycle_end = min(accounting_end, cycle.resets_at)
        cycle_rows = (
            # #862 FR-D2 F7: a projected card population is timestamp
            # ordered, so the hero bisects to its own cycle's rollup units.
            tuple(
                row for row in _codex_time_slice(
                    capture.card_population, cycle.start_at, cycle_end)
                if str(row.source_root_key) in cycle.source_root_keys
            )
            if capture is not None
            and capture.accounting.projected_population is not None
            else tuple(
                row for row in capture.card_population
                if cycle.start_at <= row.timestamp.astimezone(UTC) < cycle_end
                and str(row.source_root_key) in cycle.source_root_keys
            )
            if capture is not None
            else load_cached_rooted_codex_accounting_entries(
                cycle.start_at,
                cycle_end,
                speed=context.speed,
                cache_conn=context.cache_conn,
                source_root_keys=cycle.source_root_keys,
                root_scope=context.codex_root_scope,
            )
        )
        cycle_entries, cycle_cost_usd = _build_codex_cycle_accounting(
            cycle_rows,
            now_utc=context.now_utc,
            display_tz_name=context.display_tz_name,
            speed=context.speed,
        )
    # #862 F3 (Amendment R5a): a projected capture carries two populations
    # in timestamp order, and every view is handed its own window of the one
    # its published inputs come from, by bisection: the membership views
    # (sessions, projects, cache report) the contribution groups, the
    # aggregate views (periods, weekly, budget, quota, cards, hero) the
    # compact rollup units.
    projected_rollups = accounting_capture.projected_population
    if projected_rollups is not None:
        visible_accounting_entries = _codex_time_slice(
            accounting_entries, context.range_start, accounting_end)
        aggregate_accounting = _codex_time_slice(
            projected_rollups, accounting_start, accounting_end)
        visible_aggregate = _codex_time_slice(
            projected_rollups, context.range_start, accounting_end)
    else:
        visible_accounting_entries = (
            accounting_entries
            if accounting_start == context.range_start
            else tuple(
                entry for entry in accounting_entries
                if context.range_start
                <= getattr(entry, "timestamp").astimezone(UTC)
                < accounting_end
            )
        )
        aggregate_accounting = accounting_entries
        visible_aggregate = visible_accounting_entries
    changed_old_visible = tuple(
        entry for entry in accounting_changed_old
        if context.range_start <= entry.timestamp.astimezone(UTC) < accounting_end
    )
    changed_new_visible = tuple(
        entry for entry in accounting_changed_new
        if context.range_start <= entry.timestamp.astimezone(UTC) < accounting_end
    )
    # #1218: read once for the three keys this build forms from the one
    # captured population.
    cache_identity = _cache_database_identity(context.cache_conn)
    population_signature = (
        "codex-visible-population-v1",
        cache_identity,
        context.range_start,
        metadata_incomplete,
        context.speed,
        active_roots,
        # #1108: the read scope names the population as much as its roots do.
        codex_root_scope_identity(context.codex_root_scope),
    )
    # #862 T10: a projected population carries no delta, so every derived
    # cache is keyed by its name (cut, window) and a new population is a
    # miss, never an empty delta over a retained fold.
    projected_name = (
        ("projected", accounting_capture.population_signature)
        if accounting_capture.projected_population is not None else None)
    if projected_name is not None:
        population_signature = (*population_signature, projected_name)
    # #681: the durable path delta updates only the affected account partitions.
    # A quota/stat-only generation returns the prior fold directly.  The parent
    # tuple is restored in authoritative accounting encounter order, preserving
    # every downstream floating-point and first-seen-model byte.
    if metadata_incomplete:
        # The cache-only carrier has no durable old/new path population.  Its
        # full reload is therefore also the presentation fold: no process memo
        # may interpret an empty delta as proof that an id-stable update did
        # not happen. Every downstream aggregate cache has the same evidence
        # gap, so use the established complete accounting reset rather than
        # clearing only the two newest generations: period, weekly, project,
        # session, cache-report and adapter memos would otherwise retain an
        # id-stable update. Returning to qualified reads also starts cold.
        reset_codex_account_scope_cache()
        (
            entries,
            visible_rows_by_account,
            visible_entries_by_account,
        ) = _codex_fold_visible_rows(visible_accounting_entries)
        visible_account_versions: dict[str, int] = {}
    else:
        (
            entries,
            visible_rows_by_account,
            visible_entries_by_account,
            visible_account_versions,
        ) = _cached_codex_visible_rows(
            visible_accounting_entries,
            changed_old=changed_old_visible,
            changed_new=changed_new_visible,
            semantic_signature=population_signature,
        )
    if projected_rollups is not None:
        (
            aggregate_entries,
            aggregate_rows_by_account,
            aggregate_entries_by_account,
        ) = _codex_fold_visible_rows(visible_aggregate)
    else:
        aggregate_entries = entries
        aggregate_rows_by_account = visible_rows_by_account
        aggregate_entries_by_account = visible_entries_by_account
    budget_entries = (
        aggregate_entries
        if accounting_start == context.range_start
        else _codex_entries_from_accounting(aggregate_accounting)
    )
    changed_old_entries = tuple(_codex_entries_from_accounting(changed_old_visible))
    changed_new_entries = tuple(_codex_entries_from_accounting(changed_new_visible))

    def _changed_by_account(rows, converted):
        grouped: dict[str, list[CodexEntry]] = {}
        for row, entry in zip(rows, converted):
            key = str(getattr(row, "account_key", "") or
                      _lib_accounts.UNATTRIBUTED)
            grouped.setdefault(key, []).append(entry)
        return {key: tuple(values) for key, values in grouped.items()}

    changed_old_by_account = _changed_by_account(
        changed_old_visible, changed_old_entries)
    changed_new_by_account = _changed_by_account(
        changed_new_visible, changed_new_entries)

    def _changed_rows_by_account(rows):
        grouped: dict[str, list[object]] = {}
        for row in rows:
            key = str(getattr(row, "account_key", "") or
                      _lib_accounts.UNATTRIBUTED)
            grouped.setdefault(key, []).append(row)
        return {key: tuple(values) for key, values in grouped.items()}

    changed_old_rows_by_account = _changed_rows_by_account(changed_old_visible)
    changed_new_rows_by_account = _changed_rows_by_account(changed_new_visible)
    # The published provider version also carries quota/stat generations.
    # Those generations must rebuild quota domains, but they are not accounting
    # semantics: folding them into these cache keys made one fresh quota sample
    # discard every clean period/session/project/account group.  The accounting
    # population cache above owns upper-bound, root and speed invalidation; the
    # individual builders add their own tz/speed/period/cycle dimensions.
    period_signature = _codex_accounting_period_signature(
        context.cache_conn, context.range_start, metadata_incomplete,
        cache_identity=cache_identity,
    )
    if projected_name is not None:
        period_signature = (period_signature, projected_name)
    # #862 §1 F3.9 Q9: a projected, fully attributed generation reuses the
    # retained report components and session rows its identity names.
    retention = (
        _CodexRetention(accounting_capture.retention_identity,
                        accounts=visible_entries_by_account)
        if accounting_capture.retention_identity is not None
        and not metadata_incomplete and not metadata_transient else None)
    # The project caches' name for this build's population: the visible
    # population name G1 computed from THIS build's own capture (sound across
    # a cleared carrier and a moved visible start, #872), plus the label
    # algorithm version. `None` when the population cannot be named, and then
    # nothing is reused. See `_CodexAccountingCapture.population_signature`.
    project_population_signature = _codex_project_label_signature(
        derived_current_name)
    daily = _cached_codex_period_view(
        aggregate_entries, changed_old=changed_old_entries,
        changed_new=changed_new_entries, kind="daily", cache_key=("parent",),
        semantic_signature=period_signature, now_utc=context.now_utc,
        tz_name=context.display_tz_name, speed=context.speed,
    )
    monthly = _cached_codex_period_view(
        aggregate_entries, changed_old=changed_old_entries,
        changed_new=changed_new_entries, kind="monthly", cache_key=("parent",),
        semantic_signature=period_signature, now_utc=context.now_utc,
        tz_name=context.display_tz_name, speed=context.speed,
    )
    # R8 gate, resolved once before the parent weekly projection so that only
    # a decorated merged row gains the additive account axis. Focused children
    # and <=1-real-account providers remain byte-identical.
    #
    # #819: ONE reading, carried rather than re-derived. It gates decoration
    # below, it is published as this state's `account_scope`, and a failure to
    # read it becomes a named warning instead of a silent `False`. The
    # uncaptured branch — the share path and any direct builder call — performs
    # the same single read, so both entry points publish the same contract.
    account_registry = (
        capture.account_registry if capture is not None
        else read_account_registry(context.stats_conn, "codex")
    )
    _codex_decorated = account_registry.decorated
    weekly = _cached_codex_native_weekly_view(
        context.stats_conn,
        visible_aggregate,
        changed_old=changed_old_visible,
        changed_new=changed_new_visible,
        cache_key=("parent",),
        semantic_signature=period_signature,
        source_root_keys=quota_roots,
        active_cycle=cycle,
        now_utc=context.now_utc,
        display_tz_name=context.display_tz_name,
        speed=context.speed,
        include_account_keys=_codex_decorated,
    )
    sessions = (
        build_rooted_codex_session_view(
            visible_accounting_entries,
            now_utc=context.now_utc,
            tz_name=context.display_tz_name,
            speed=context.speed,
        )
        if metadata_incomplete else _cached_codex_session_view(
            entries, changed_old=changed_old_visible,
            changed_new=changed_new_visible, cache_key=("parent",),
            semantic_signature=period_signature, now_utc=context.now_utc,
            tz_name=context.display_tz_name, speed=context.speed,
            retention=retention,
        )
    )
    quota = _quota_read_model(
        context,
        quota_observations,
        accounting_entries=visible_aggregate,
        decorated=_codex_decorated,
        captured_breakdowns=(
            capture.breakdowns if capture is not None else None),
        # Several accounts have no single cycle, so their merged view names
        # no winner (#1222).
        weekly_cycle=cycle, publish_weekly_selection=not _codex_decorated,
    )
    # R8 gate, resolved ONCE and threaded (#341 Task 4 / #416 §5.8). Every
    # per-account decoration below — block/alert/budget `account_key`, the
    # `accounts[]` cards, `hero.cycles[]`, and the `account_scopes` children —
    # hangs off this single boolean, so a <=1-real-account install is provably
    # byte-identical by construction rather than by golden observation.
    def merged_blocks_wire(
        claimed: Iterable[_CodexFiveHourWindow] = (),
    ) -> tuple[dict[str, object], ...]:
        return _quota_wire(
            context.stats_conn,
            accounting_entries=visible_aggregate,
            cycle=cycle,
            now_utc=context.now_utc,
            display_tz_name=context.display_tz_name,
            decorated=_codex_decorated,
            observations=quota_observations,
            claimed=claimed,
        )

    # Under decoration the list is built with the account children below,
    # which claim their own windows first (#1074).
    quota_blocks = () if _codex_decorated else merged_blocks_wire()
    # Hero-modal historical-milestone navigation index (spec §1c, §3). A
    # decorated parent has no single cycle history: its representative
    # `cycle` belongs to one account, while every child builds its own index
    # above. Preserve the parent index only for the byte-stable undecorated
    # shape. Guarded: an index failure must never fail the codex source build.
    cycle_index: tuple = ()
    if not _codex_decorated and cycle is not None and not hero_failure:
        try:
            cycle_index = tuple(
                sys.modules["cctally"].build_codex_cycle_index(
                    context.stats_conn, identity=cycle, now_utc=context.now_utc,
                    **_codex_cycle_index_cost_inputs(context),
                )
            )
        except sqlite3.Error:
            _note_codex_read_failure("week-index")
            cycle_index = ()
    quota = {**quota, "blocks": quota_blocks, "cycle_index": cycle_index}
    budget_rows = _budget_wire(context.stats_conn, decorated=_codex_decorated)
    projected_budget_rows = _projected_budget_wire(
        context.stats_conn, decorated=_codex_decorated)
    budget_cost_events = _codex_budget_cost_events(context, budget_entries)
    configured_budget_domain = _codex_budget_status_domain(
        context, budget_entries, cost_events=budget_cost_events,
    )
    configured_budget = configured_budget_domain["status"]
    cache_report = _codex_cache_report_wire(
        # The report's own 14 days (its `window_days`), not the range.
        _codex_time_slice(visible_accounting_entries,
                          context.now_utc - dt.timedelta(days=14))
        if projected_rollups is not None else visible_accounting_entries,
        metadata=conversation_metadata,
        by_accounting_identity=(
            conversation_identity_metadata if metadata_incomplete else None),
        withhold_projects=conversation_metadata_failed,
        now_utc=context.now_utc,
        display_tz_name=context.display_tz_name,
        speed=context.speed,
        anomaly_threshold_pp=context.cache_report_anomaly_threshold_pp,
        cache_key=("parent",),
        changed_old=changed_old_visible,
        changed_new=changed_new_visible,
        semantic_signature=period_signature,
        retention=retention,
    )
    projects = (
        # §4.6 rule 1: empty on the parent and on every account child. A
        # generation whose metadata legs failed has established nothing about
        # the rows, so publishing any of them would be a guess.
        _partial_projects_wire((), {})
        if metadata_transient
        else _partial_projects_wire(
            visible_accounting_entries, conversation_identity_metadata)
        if metadata_incomplete else _cached_projects_wire(
            context,
            quota_observations,
            visible_accounting_entries,
            changed_old=changed_old_visible,
            changed_new=changed_new_visible,
            accounting_end=accounting_end,
            cache_key=("parent",),
            semantic_signature=period_signature,
            population_signature=project_population_signature,
        )
    )
    alerts = _alerts_wire(context.stats_conn, decorated=_codex_decorated)
    # Built here, BEFORE the children, so the parent's session wire is the first
    # writer into `private_session_labels` and the children (strict subsets of
    # the parent's rows) can only ever re-derive the same entries.
    private_session_labels: dict[str, str] = {}
    sessions_wire = _session_wire(
        sessions,
        metadata=conversation_metadata,
        private_labels=private_session_labels,
        # §4.4: computed from the entries that built THIS view.
        unattributed_paths=(
            codex_unattributed_paths(
                visible_accounting_entries, conversation_identity_metadata)
            if metadata_incomplete else frozenset()
        ),
    )
    # #819: an unreadable account registry makes this build PARTIAL. The
    # source itself is intact — every non-account domain below is built from
    # cache evidence the registry never touches — but the three R8-gated
    # subtrees are withheld, and publishing that as `ok` is precisely the
    # silent degradation this axis exists to end. `partial` keeps the provider
    # COMPOSABLE (`_coherent_provider` admits it), so the combined figure still
    # reports `account_scope_unresolved` rather than the blunter
    # `provider_incoherent`.
    #
    # It does stop the state being REUSED, since #834 S2 (#830):
    # `_reusable_provider` refuses every `partial` prior, which is what the
    # reuse docstring always claimed and what the Codex reuse version — an
    # identity digest a transient registry failure does not move — could never
    # achieve on its own. That refusal replaced the hand-maintained
    # `_CODEX_NON_REUSABLE_WARNING_CODES` allowlist in `_cctally_tui`, which
    # named this warning's code for exactly that reason and named nothing
    # else. This cause is deliberately NOT retainable under the retry kernel
    # either: the reuse branch re-resolves the account scope from the current
    # registry, so retaining this generation across a registry that recovered
    # would publish a scope naming two accounts beside a `data` carrying none.
    availability = (
        "partial"
        if metadata_incomplete or metadata_transient or hero_failure
        or account_registry.error is not None
        # #973 FR1 (I11 b): a withheld quota read is not an empty history.
        or quota_withheld is not None
        else ("ok" if (entries or quota_blocks or budget_rows) else "empty")
    )
    hero_input = None if hero_failure else sum(entry.input_tokens for entry in cycle_entries)
    hero_cached = None if hero_failure else sum(entry.cached_input_tokens for entry in cycle_entries)
    hero_output = None if hero_failure else sum(entry.output_tokens for entry in cycle_entries)
    hero_reasoning = None if hero_failure else sum(entry.reasoning_output_tokens for entry in cycle_entries)
    hero_total = None if hero_failure else sum(entry.total_tokens for entry in cycle_entries)
    warnings: list[SourceDashboardWarning] = []
    if metadata_incomplete or metadata_transient:
        warnings.append(SourceDashboardWarning(
            "codex_metadata_incomplete",
            metadata_warning_message,
            "projects",
        ))
    if quota_withheld is not None:
        # #973 FR1 (I11 b): the hero says why its quota is absent, in the
        # sentence every CLI quota leaf prints for the same reason. First of
        # the hero's warnings: the client shows the first one, and the
        # missing cycle that follows is this withhold's consequence.
        warnings.append(SourceDashboardWarning(
            "codex_quota_withheld",
            _cctally_quota._WITHHELD_SENTENCES.get(
                quota_withheld,
                f"Codex quota is withheld ({quota_withheld})."),
            "hero",
        ))
    if projection_incoherent:
        warnings.append(SourceDashboardWarning(
            "codex_projection_incoherent",
            "Codex quota projection is unavailable.",
            "hero",
        ))
    if cycle_failure:
        warnings.append(SourceDashboardWarning(
            "codex_cycle_unavailable",
            "Codex native reset cycle is unavailable.",
            "hero",
        ))
    if account_registry.error is not None:
        # #819. The named disclosure that replaces the silent `False`. It is
        # deliberately its own code rather than the generic
        # `source_build_failed` the TUI's outer catch publishes: the build
        # SUCCEEDED and every non-account domain below is real, so a reader
        # must be able to tell "the account registry could not be read" from
        # "this source could not be built at all".
        warnings.append(SourceDashboardWarning(
            "codex_account_scope_unresolved",
            "Codex account registry could not be read, so per-account "
            "detail is withheld.",
            "accounts",
        ))
    # #341 Task 4: the conditional per-account wire. Built ONLY when the Codex
    # provider has >1 REAL account (R8) — a <=1-real-account install adds nothing
    # so its envelope is byte-identical to today. The array ships EVERY account's
    # projection (client-side chip filter); the hero renders per-account cards.
    accounts_wire: list[dict[str, object]] = []
    hero_cycles_wire: list[dict[str, object]] = []
    combined_accounting: dict[str, object] | None = None
    account_scopes: dict[str, dict[str, object]] = {}
    # #872 G2 input: whether the per-account scopes were built this build.
    account_scope_status = "not-built"
    # #556 S5 §3.8: bound OUTSIDE the try, because the degrade path below has to
    # be able to clear it, and the retained `clock_data` reads it either way.
    budget_events_by_account: dict[str, tuple[tuple[dt.datetime, float], ...]] = {}
    if _codex_decorated:
        try:
            # #583 S5 change 2: ONE population the cards are partitioned from,
            # in place of one accounting read per card. The PUBLISHED accounting
            # range is unchanged -- widening it would move the envelope.
            #
            # This derivation population starts earlier than the published range
            # on purpose. On the dashboard path `accounting_start` is already a
            # superset of every card's own range, because it is the 30-day
            # shared range and a live cycle's `start_at` is inside
            # `(now - 7d, now)` by the two filters in
            # `_resolve_codex_weekly_cycle`. On the SHARE path it is not:
            # `bin/_cctally_dashboard_share.py` passes a user-selected
            # `range_start` verbatim, so a one-day custom share would truncate a
            # card whose cycle began six days earlier -- silently, with no error
            # and no moved golden.
            card_population_start = min(
                context.range_start,
                context.now_utc - dt.timedelta(
                    minutes=ACCOUNT_WEEKLY_WINDOW_MINUTES),
                accounting_start,
            )
            if capture is not None:
                card_population = capture.card_population
            elif card_population_start == accounting_start:
                # The build already holds this exact population, so reading it
                # again would be one extra full-range pass over every retained
                # Codex accounting row, per tick. The equality is the ordinary
                # dashboard case rather than an edge: `card_population_start` is
                # a `min` that includes `accounting_start`, so it can only be
                # earlier or equal, and it is equal whenever `accounting_start`
                # is already at or before both `range_start` and `now - 7d` --
                # which the 30-day shared range always is. Only a custom share
                # narrower than one native cycle takes the other branch.
                #
                # `accounting_entries` is `QualifiedCodexEntry` on the normal
                # path and `RootedCodexAccountingEntry` on the
                # `metadata_incomplete` fallback. Both carry the three
                # attributes `_slice` reads (`account_key`, `timestamp`,
                # `source_root_key`), both normalize a NULL or empty stored
                # account to the sentinel, both price through
                # `_calculate_codex_entry_cost` at this `speed`, and both are
                # ordered by (timestamp, source_root_key, conversation_key, id)
                # over the same half-open range -- the qualified read adds only
                # a LEFT JOIN onto `codex_conversation_threads`, whose
                # `conversation_key` is that table's PRIMARY KEY and so cannot
                # duplicate a row.
                card_population = accounting_entries
            else:
                card_population = load_cached_rooted_codex_accounting_entries(
                    card_population_start,
                    accounting_end,
                    speed=context.speed,
                    cache_conn=context.cache_conn,
                    root_scope=context.codex_root_scope,
                )
            accounts_wire, hero_cycles_wire, combined_accounting = _codex_accounts_wire(
                context,
                quota_observations=quota_observations,
                cycles=cycles_all,
                accounting_start=accounting_start,
                accounting_end=accounting_end,
                population=card_population,
                population_by_account=(
                    visible_rows_by_account
                    if card_population is accounting_entries
                    and accounting_start == context.range_start
                    else None
                ),
                account_versions=(
                    visible_account_versions
                    if card_population is accounting_entries
                    and accounting_start == context.range_start
                    and visible_account_versions
                    else None
                ),
                population_signature=(
                    population_signature
                    if card_population is accounting_entries
                    and accounting_start == context.range_start
                    and visible_account_versions
                    else None
                ),
            )
            # #416 §5.3: the per-account CHILDREN beside the merged parent. The
            # scope set is exactly the card set, so every chip the client can
            # focus resolves to a scope (an account with no evidence gets an
            # explicit `is_empty` child, never a missing key the client would
            # have to fall back from).
            cycle_by_account: dict[str, CodexCycleBoundary] = {}
            for cyc in cycles_all:
                cycle_by_account.setdefault(
                    (
                        cyc.quota_identity.account_key
                        if cyc.quota_identity is not None
                        else _lib_accounts.UNATTRIBUTED
                    ),
                    cyc,
                )
            # Budget cost events are frozen per account over the CONFIGURED
            # budget window, which can start before `range_start` — so they come
            # from the full `accounting_entries`, not the visible slice.
            budget_events_by_account = ({
                key: _codex_budget_cost_events(context, rows)
                for key, rows in _codex_partition_by_account(
                    aggregate_accounting).items()
            } if context.codex_budget is not None else {})
            claimed_windows: list[_CodexFiveHourWindow] = []
            account_scopes = _codex_account_scopes_wire(
                context,
                account_keys=[str(card["accountKey"]) for card in accounts_wire],
                quota_observations=quota_observations,
                cycle_by_account=cycle_by_account,
                visible_accounting_entries=visible_accounting_entries,
                visible_rows_by_account=visible_rows_by_account,
                visible_entries_by_account=visible_entries_by_account,
                aggregate_rows_by_account=aggregate_rows_by_account,
                aggregate_entries_by_account=aggregate_entries_by_account,
                cache_report_sliced=projected_rollups is not None,
                # The children's weekly views and the projection-only account
                # discovery are displayed quota reads (#1108 §3.4).
                active_roots=quota_roots,
                accounting_end=accounting_end,
                metadata_incomplete=metadata_incomplete,
                conversation_metadata=conversation_metadata,
                conversation_identity_metadata=conversation_identity_metadata,
                conversation_metadata_failed=conversation_metadata_failed,
                metadata_transient=metadata_transient,
                alerts=alerts,
                budget_milestones=budget_rows,
                projected_budget_milestones=projected_budget_rows,
                budget_cost_events_by_account=budget_events_by_account,
                private_session_labels=private_session_labels,
                hero_failure=hero_failure,
                dirty_accounts=accounting_dirty_accounts,
                changed_old_by_account=changed_old_by_account,
                changed_new_by_account=changed_new_by_account,
                changed_old_rows_by_account=changed_old_rows_by_account,
                changed_new_rows_by_account=changed_new_rows_by_account,
                captured_breakdowns=(
                    capture.breakdowns if capture is not None else None),
                # Quota/stat generations are already represented by each
                # child's quota observations, cycle and alert/budget rows in
                # `_codex_account_scopes_wire`'s outer signature. Reuse the
                # accounting-only semantic key here so an unrelated account's
                # fresh quota sample cannot evict every clean child.
                scope_signature=period_signature,
                project_population_signature=project_population_signature,
                retention=retention,
                published_windows_out=claimed_windows,
            )
            account_scope_status = "built"
            # #416 QA P1-A — the "All accounts" Blocks panel is the UNION of
            # every account's 5-hour blocks. `_quota_wire` filters
            # `str(root_key) not in cycle.source_root_keys` against a single
            # `cycle` that is `cycles_all[0]`, so in the production shape (one
            # Codex root per account) every SIBLING account's live block is
            # dropped: the merged panel read "1 blocks · $0.86" while focusing
            # the sibling revealed a second live block the merged view never
            # showed. That is an UNDERCOUNT, not a misattribution — the strict
            # account predicate `_quota_wire` applies under focus is correct and
            # is untouched; the defect is on the separate CYCLE-ROOT axis.
            #
            # The merge is STRICTLY ADDITIVE over today's parent read: every
            # child's rows are unioned in, and every row the representative-cycle
            # read already produced is kept. Taking the children ALONE was the
            # obvious construction (it mirrors P0-A's sum-of-the-cards, and it
            # makes the merged list incapable of disagreeing with the chip the
            # operator focuses next) but it LOSES rows: a child whose account has
            # no live cycle passes `cycle=None` to `_quota_wire`, which returns
            # `()` — so an account whose key survives only in
            # `quota_window_blocks` (the third stamping axis; see
            # `test_a_block_only_account_key_still_gets_a_scope`) vanished from
            # the merged view that used to list it. Electing a sibling's cycle to
            # bound it instead would be the very defect this fixes, so the parent
            # keeps its own rows and gains the siblings'.
            #
            # Dedup is on `(key, account_key)`: the opaque block key is built
            # from root/limit/slot/window/reset and deliberately excludes the
            # account, so two accounts sharing one physical root are two rows
            # with one key — never-combine extends to accounts.
            #
            # #1074: the merged read lists only what no child lists, priced from
            # its own account's entries that no child counted. It used to price
            # such a row with every account's spend.
            #
            # Each row keeps its own `current_percent` and its own `account_key`,
            # so this is a LISTING of independent windows, never a blend (D6).
            # Ordering mirrors `_quota_wire`'s own `resets_at DESC` with the
            # opaque key as the deterministic tie-break.
            by_identity: dict[tuple[str, str], dict[str, object]] = {}
            for block in (
                *(
                    row
                    for scope in account_scopes.values()
                    for row in scope["quota"]["blocks"]
                ),
                *merged_blocks_wire(claimed_windows),
            ):
                by_identity.setdefault(
                    (str(block["key"]), str(block.get("account_key", ""))), block)
            merged_blocks = tuple(sorted(
                by_identity.values(),
                key=lambda row: (
                    str(row["resets_at"]),
                    str(row["key"]),
                    str(row.get("account_key", "")),
                ),
                reverse=True,
            ))
            quota = {**quota, "blocks": merged_blocks}
        except (sqlite3.Error, QualifiedMetadataUnavailable):
            account_scope_status = "degraded"
            _note_codex_read_failure("blocks")
            # A per-account wire failure must never fail the whole source build;
            # degrade to the byte-stable undecorated shape.
            quota = {**quota, "blocks": merged_blocks_wire()}
            accounts_wire = []
            hero_cycles_wire = []
            combined_accounting = {
                "scope": "account_cycles",
                "status": "unresolved",
                "cause": "account_cost_unresolved",
                "contributions": (),
            }
            account_scopes = {}
            budget_events_by_account = {}
    # #416 QA P0-A — the "All accounts" headline is the MERGED spend and tokens
    # (spec §6, decision D6). Everything above resolves the hero from ONE
    # representative cycle (`cycles_all[0]` plus that cycle's own
    # `source_root_keys`), which in the production shape — one Codex root per
    # account — cannot see a sibling's spend at all: the headline then reads as
    # a live total while being byte-identical to a single card sitting directly
    # beneath it.
    #
    # Spend and tokens are the ONLY axes D6 lets "All accounts" merge; the
    # percentage, reset, forecast and $/1% stay per-account and the client
    # blanks them with a pointer to the cards. The merge is a SUM OF THE CARDS
    # rather than a fresh query, so the headline can never disagree with the
    # strip it sits above (an account without a live cycle contributes exactly
    # what its own card shows, over the bounded fallback window that card
    # publishes — #564). Gated on `_codex_decorated`, so a <=1-real-account
    # install keeps the single-cycle hero byte-for-byte (R8); gated on
    # `hero_failure`, so an unavailable hero stays unavailable rather than
    # gaining totals the rest of the envelope says are absent.
    if _codex_decorated and accounts_wire and not hero_failure:
        cycle_cost_usd = stable_sum(
            float(card["spendUsd"]) for card in accounts_wire)
        hero_input = sum(int(card["inputTokens"]) for card in accounts_wire)
        hero_cached = sum(int(card["cachedInputTokens"]) for card in accounts_wire)
        hero_output = sum(int(card["outputTokens"]) for card in accounts_wire)
        hero_reasoning = sum(
            int(card["reasoningOutputTokens"]) for card in accounts_wire)
        hero_total = sum(int(card["totalTokens"]) for card in accounts_wire)
    # #769 S6 / #753 — the retained hero cohort.
    #
    # The Codex hook commits cache ingestion with `quota_reconcile="defer"`,
    # closes that handle, and then runs `reconcile_codex_quota_projection`,
    # whose stats projection commits before the cache-side certificate is
    # stamped. A dashboard read landing in that window sees new cache facts
    # against an old stats projection, `codex_projection_coherence` correctly
    # rejects it, and this source used to publish that rejection destructively:
    # a null hero spend over still-populated account cards.
    #
    # A coherent generation publishes its cohort. An incoherent one republishes
    # the last coherent cohort — the provider hero operands AND each card's own
    # hero operands, so the hero and the card it sits above agree by
    # construction — together with the projection-update warning and a quiet
    # `update_state` marker (D4). When no coherent cohort has ever been
    # published in this process, or the retained one is no longer certified,
    # the hero renders an explicit Pending state (D5) rather than a zero, a
    # dash, or a blank.
    #
    # Publishing the whole cohort atomically also preserves latest-wins SSE,
    # because each frame carries exactly one coherent set.
    hero_cohort_validity = _codex_hero_cohort_validity(
        context, cycle_vector=_codex_cycle_vector(cycles_all),
        cache_identity=cache_identity,
    )
    hero_update_state: str | None = None
    published_hero_cohort: "Mapping[str, object] | None" = None
    retained_cycle: object | None = None
    if not hero_failure:
        if hero_cohort_validity is not None:
            published_hero_cohort = {
                "hero": {
                    "cost_usd": cycle_cost_usd,
                    "input_tokens": hero_input,
                    "cached_input_tokens": hero_cached,
                    "output_tokens": hero_output,
                    "reasoning_output_tokens": hero_reasoning,
                    "total_tokens": hero_total,
                    "cycle": (
                        {
                            "window_minutes": cycle.window_minutes,
                            "start_at": cycle.start_at.astimezone(UTC).isoformat(),
                            "resets_at": cycle.resets_at.astimezone(UTC).isoformat(),
                        }
                        if cycle is not None else None
                    ),
                },
                "accounts": {
                    str(card["accountKey"]): {
                        name: card[name] for name in _HERO_CARD_OPERANDS
                        if name in card
                    }
                    for card in accounts_wire
                },
                "validity": hero_cohort_validity,
            }
    elif not projection_incoherent:
        # #769 S6 / #753 (T2b closing review W1). Retention is scoped to the
        # PROJECTION gap, which is the transient reconciliation window §6
        # describes. A cycle failure is not that gap: `cycle_failure` requires
        # a missing cycle AND existing accounting, so an install with neither
        # publishes a COHERENT cohort whose spend is 0.0 over an empty cycle
        # vector, and the user's first Codex session then flips only
        # `cycle_failure` while every element of the validity key stays put.
        # Retaining there republished that 0.0 with `update_state="updating"`
        # beside a `SPENT THIS WEEK` label, and suppressed the
        # `codex_cycle_unavailable` reason the client surfaces only when
        # `cost_usd` is null. Beside that label a zero is a claim, so a cycle
        # failure takes the Pending path D5 exists for.
        hero_update_state = "pending"
    else:
        retained = _retained_hero_cohort(
            prior_hero_cohort, hero_cohort_validity)
        if retained is None:
            hero_update_state = "pending"
        else:
            published_hero_cohort = retained
            hero_update_state = "updating"
            retained_hero = retained.get("hero") or {}
            cycle_cost_usd = retained_hero.get("cost_usd")
            hero_input = retained_hero.get("input_tokens")
            hero_cached = retained_hero.get("cached_input_tokens")
            hero_output = retained_hero.get("output_tokens")
            hero_reasoning = retained_hero.get("reasoning_output_tokens")
            hero_total = retained_hero.get("total_tokens")
            retained_cycle = retained_hero.get("cycle")
            retained_cards = retained.get("accounts") or {}
            for card in accounts_wire:
                operands = retained_cards.get(str(card["accountKey"]))
                if isinstance(operands, Mapping):
                    card.update(
                        {name: operands[name] for name in _HERO_CARD_OPERANDS
                         if name in operands}
                    )
    # #872 G2: the record advances to this build's population only when the
    # build advanced EVERY delta-advanced consumer over the capture's whole
    # delta. Completeness is stated positively: metadata complete and not
    # transient (a transient generation skips both project legs), scopes not
    # degraded, and every account that holds per-account state still live
    # (an account that left the live set kept a stale state the delta never
    # reached). Anything else records `None`, so the next build's G1 discards.
    # #1179: so does a failed panel read, whose empty rows entered a view.
    scope_keys = frozenset(str(key) for key in account_scopes)
    read_failures = _CODEX_READ_FAILURES.get() or {}
    coherent = (
        derived_current_name is not None
        and not read_failures
        and not metadata_incomplete
        and not metadata_transient
        and account_scope_status != "degraded"
        and prior_coherence.account_keys <= scope_keys
    )
    record = _CodexDerivedCoherence(
        name=derived_current_name if coherent else None,
        account_keys=prior_coherence.account_keys | scope_keys,
    )
    if _CODEX_DERIVED_COHERENCE.get(_CODEX_DERIVED_COHERENCE_KEY) == record:
        # Unchanged (a warm-clean tick on the same ledger head): say it was
        # used without rewriting it, so an idle tick dirties nothing.
        _CODEX_DERIVED_COHERENCE.touch(_CODEX_DERIVED_COHERENCE_KEY)
    else:
        _CODEX_DERIVED_COHERENCE[_CODEX_DERIVED_COHERENCE_KEY] = record
    return SourceDashboardState(
        source="codex",
        availability=availability,
        # A successful source build is one coherent provider generation. Quota
        # observation age and weekly-cycle evidence live on their own axes.
        freshness="fresh",
        warnings=tuple(warnings),
        data_version=combined_accounting_version(
            data_version, combined_accounting,
        ),
        last_success_at=context.now_utc,
        capabilities={
            "hero": (
                CapabilityRecord(
                    "unavailable",
                    (
                        "projection-incoherent" if projection_incoherent
                        else "missing-or-conflicting-native-cycle"
                    ),
                )
                if hero_failure
                else CapabilityRecord("supported", "native-reset-cycle")
            ),
            "daily": CapabilityRecord("supported", "calendar-day"),
            "monthly": CapabilityRecord("supported", "calendar-month"),
            "weekly": CapabilityRecord("derived", "native-reset-cycles"),
            "sessions": CapabilityRecord("supported", "inclusive-input-tokens"),
            "forensics": CapabilityRecord("supported", "inclusive-input-token-reuse"),
            "quota": CapabilityRecord("derived", "native-windows"),
            "budget": CapabilityRecord("supported", "calendar-period"),
            "projects": (
                CapabilityRecord("supported", "conversation-metadata-partial")
                if metadata_incomplete
                else CapabilityRecord("supported", "qualified-attribution")
            ),
            "alerts": CapabilityRecord("supported", "provider-native"),
        },
        data={
            "hero": {
                "cost_usd": cycle_cost_usd,
                "input_tokens": hero_input,
                "cached_input_tokens": hero_cached,
                "output_tokens": hero_output,
                "reasoning_output_tokens": hero_reasoning,
                "total_tokens": hero_total,
                "cycle": (
                    {
                        "window_minutes": cycle.window_minutes,
                        "start_at": cycle.start_at.astimezone(UTC).isoformat(),
                        "resets_at": cycle.resets_at.astimezone(UTC).isoformat(),
                    }
                    if cycle is not None and not hero_failure
                    # #769 S6 / #753: during a gap the retained cohort's own
                    # cycle travels with the operands it bounds. Publishing
                    # the current build's cycle instead would describe the
                    # retained spend with a boundary from a generation that
                    # did not produce it.
                    else (
                        dict(retained_cycle)
                        if hero_update_state == "updating"
                        and isinstance(retained_cycle, Mapping)
                        else None
                    )
                ),
                # #769 S6 / #753 (D4, D5): additive, omitted on the healthy
                # path, so a coherent generation's payload is byte-identical.
                # `updating` means the figures beside it are the last coherent
                # ones and reconciliation is in flight; `pending` means this
                # process has never published a coherent hero.
                **(
                    {"update_state": hero_update_state}
                    if hero_update_state is not None else {}
                ),
                # #350 (spec §3.4): additive, hero-local staleness disclosure.
                # OMITTED when the cycle is fresh — never emitted as "fresh" —
                # for the legacy client transition. Provider metadata remains
                # coherent; ``domain_freshness.hero`` owns the shared axis.
                **(
                    {"cycle_freshness": "stale"}
                    if cycle is not None and not hero_failure and cycle.evidence_stale
                    else {}
                ),
                "quota": quota["summary"],
                "budget": configured_budget,
                "alerts": {"count": len(alerts)},
                **({"cycles": hero_cycles_wire} if _codex_decorated else {}),
            },
            **({"accounts": accounts_wire} if _codex_decorated else {}),
            # #416 §5.3 — the per-account children. Present ONLY under
            # decoration; the merged parent below is untouched by their
            # existence, which is what makes acceptance criterion 7 true by
            # construction rather than by careful re-derivation.
            **({"account_scopes": account_scopes} if _codex_decorated else {}),
            "periods": {
                "daily": _period_wire(daily),
                "monthly": _period_wire(monthly),
                "weekly": _period_wire(weekly),
            },
            "sessions": sessions_wire,
            "quota": quota,
            "budget": {
                **configured_budget_domain,
                "milestones": budget_rows,
                "projected": projected_budget_rows,
            },
            "projects": projects,
            "alerts": {
                "rows": alerts,
                "actual_thresholds": context.codex_quota_actual_thresholds,
                "projected_thresholds": context.codex_quota_projected_thresholds,
            },
            "cache_report": cache_report,
            # public #5 §5: additive, omitted at zero (the `cycle_freshness`
            # precedent). Never emitted as an empty object — the absence IS the
            # "nothing owed" state, which is what keeps the normal payload
            # byte-identical.
            **({"ingest_backlog": ingest_backlog}
               if ingest_backlog is not None else {}),
        },
        domain_freshness={
            # #556 S1 §4.1: `hero` means current-cycle ACCOUNTING
            # resolvability, not observation age. A stale-but-still-future
            # boundary stays RESOLVED — the spend it bounds is correct, and
            # Codex has no background quota poll, so `stale_after_seconds`
            # (3600) makes an idle weekly observation stale within the hour
            # while nothing about the accounting changed. The percent age is
            # already carried by `quota` below and by the additive hero-local
            # `cycle_freshness` field. `_resolve_codex_weekly_cycle` retains
            # only boundaries with `start_at < now < resets_at`, so a resolved
            # cycle is never expired at build time; the idle clock owns expiry.
            "hero": "stale" if hero_failure else "fresh",
            "quota": (
                "stale"
                if quota["summary"]["freshness"] == "stale"
                else "fresh"
            ),
            "sessions": "fresh",
        },
        clock_data={
            # #862 T10: a projected generation retains no cost events; its
            # idle reclock reads the trailing day from the projections
            # (`_CODEX_BUDGET_PROJECTED_KEY`).
            "codex_budget_cost_events": (
                () if projected_name is not None else budget_cost_events),
            # #556 S5 §3.8: the per-account tuples were computed at build and
            # discarded, so idle refresh had nothing to reclock a child budget
            # from. Empty for every undecorated install, which keeps the
            # retained carrier byte-neutral there.
            "codex_budget_cost_events_by_account": (
                {} if projected_name is not None
                else budget_events_by_account),
            **({_CODEX_BUDGET_PROJECTED_KEY: {"speed": context.speed}}
               if projected_name is not None else {}),
            **({_CODEX_SESSION_TITLES_KEY: tuple(sorted(
                (key, *identity)
                for key, identity in task_titles.identities.items()))}
               if task_titles is not None else {}),
            # #350 spec §3.3: when the tick passes this instant it must rebuild
            # Codex authoritatively instead of idle-clocking or reusing, because
            # weekly-cycle resolution can change on identical frozen evidence.
            "codex_next_decision_at": _codex_next_decision_at(
                quota_observations, cycles_all, context.now_utc,
                selection_deadline=quota_selection_deadline,
            ),
            # #857: the accounting provenance token of the population THIS
            # build's capture read (`None` when it bypassed the qualified
            # read). A retained generation is admitted only while this equals
            # the token of the population the process last consumed, so a
            # build that consumed accounting and then failed to publish leaves
            # every older generation refused, whatever the failure site.
            _lib_snapshot_cache.CODEX_ACCOUNTING_PROVENANCE_KEY: (
                accounting_capture.provenance_token),
        },
        private_session_labels=private_session_labels,
        # #819: the SAME reading that gated decoration above. Attaching it here
        # is what makes the two facts one: a caller that composes the All
        # source can no longer pair a decorated Codex payload with a scope some
        # second read withheld, and the share path — which never reaches the
        # TUI's own attachment — now carries the count at all.
        account_scope=account_registry.account_scope,
        combined_accounting=combined_accounting,
        hero_cohort=published_hero_cohort,
        # #834 S2 (#828, #829): the detail-horizon probe's typed result,
        # published from here and read back by both detail routes. A qualified
        # accounting read that FAILED overrides it, because a build whose own
        # read raised has established nothing about the rows however healthy
        # the probe found them. This constructor lists every field explicitly,
        # so an omission would publish a generation that reports its metadata
        # health as unknown on a store whose probe read fine.
        metadata_health=(
            build_metadata_health("transient_read_failure")
            if metadata_transient
            else detail_metadata_health
        ),
        # #1179: a child that was not published has no panel to flag.
        panel_read_failures=(
            tuple(sorted(read_failures.get(None, ()))),
            tuple(sorted(
                (key, tuple(sorted(reads)))
                for key, reads in read_failures.items()
                if key is not None and key in scope_keys)),
        ),
    )
