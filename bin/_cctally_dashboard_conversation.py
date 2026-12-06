"""Dashboard conversation-viewer handlers (#279 S5 F4 — line-budget seam).

Consumer-only sibling of ``bin/_cctally_dashboard.py`` — it re-imports every
name below, so ``bin/cctally``'s re-exports and the conversation pytest
files (``tests/test_conversation_endpoints.py``,
``tests/test_conversation_query.py``) keep resolving unchanged (spec §6).

What lives here (spec §6):
- the conversation constants/helpers ``_CONV_SEARCH_KINDS`` /
  ``_CONV_FIND_KINDS`` / ``_BadConversationFilter`` / ``_cached_file_sigs``
  (the ``/api/debug/backend`` helpers + ``_DEBUG_CACHE_TABLES`` +
  ``_handle_get_debug_backend`` are debug-coupled and STAY in the dashboard,
  gate P3-2);
- the query plumbing (``_conversation_query_impl`` / ``_parse_search_kind_impl``
  / ``_run_conversation_query_impl`` / ``_parse_conversation_filters_impl``);
- the eleven ``_handle_get_conversation*_impl(handler, …)`` handlers
  (including ``_handle_get_conversation_events_impl``, the live-tail SSE
  watch loop, with its ``_lib_conversation_watch`` usage). The dashboard
  keeps thin bound delegators on ``DashboardHTTPHandler``; the privacy gates
  (``_require_transcripts_allowed`` / ``_transcript_gate`` / …) STAY on the
  class and are reached via the ``handler`` parameter (spec §6).

Late-binding (spec §6): the conversation DB opener calls (in
``_run_conversation_query_impl`` + the events handler) reach
``sys.modules["_cctally_dashboard"].open_conversations_db(...)`` — patched on the
dashboard module object at ``tests/test_conversation_endpoints.py:674``.

Cross-module reaches (spec §2.1 "fully-qualify cross-module refs"): the
cctally-forwarding shims the moved code called by bare name
(``_resolve_display_tz_obj`` / ``_apply_display_tz_override`` / ``load_config``)
are inlined to their ``sys.modules["cctally"].X`` call-time reach — behavior
+ ns["X"] patch surface preserved (none is dashboard-object-patched;
audited). The generic query-string helpers ``_qs_str`` / ``_qs_int`` stay in
the dashboard (used across every handler); they have 24 call sites here, so
they are reached via module-local forwarders (below) rather than 24 inline
edits — the forwarders hit ``sys.modules["_cctally_dashboard"]`` at call time
(no cycle: the dashboard is fully loaded before any handler runs).
"""
from __future__ import annotations

import re
import socket
import sqlite3
import sys
import base64
import collections
import contextlib
import dataclasses
import hashlib
import os
import pathlib
import secrets
import select
import threading
import time

from _cctally_cache import (
    sync_cache_request,
    sync_codex_cache_request,
    sync_claude_conversations_request,
    sync_codex_conversations_request,
    _codex_provider_roots,
)
import _cctally_core
import _lib_cpu_pacer
from _lib_dashboard_json import (
    encode_dashboard_json,
    encode_dashboard_json_bytes_capped,
)
from _lib_retained_size import retained_size_bytes
import _lib_codex_metadata
import _lib_codex_rollout_container as _rc


def _advance_live_tail_accounting(handler, changed, sync, label):
    """Advance the accounting cache for paths a live tail just saw grow.

    A conversation's rendered cost comes from the accounting store -- Claude
    turns from ``session_entries``, Codex from ``codex_session_entries`` -- and
    the periodic dashboard tick owns it.  A tail that advanced only the
    transcript therefore streamed new turns whose cost stayed frozen at the last
    ordinary tick's value, which reads as ``$0.00`` for a whole session whenever
    that tick was certified caught up.  The ingest is targeted at exactly the
    paths the tail resolved as changed, so this costs one file, never a walk.

    #787 / #861 spec 5.9: ``sync`` is the provider's request entry
    (``sync_cache_request`` / ``sync_codex_cache_request``), run on a request
    writer through `_live_tail_request`. The Codex request defers the quota
    projection reconcile (``quota_reconcile="defer"``), which is the owner's:
    a Codex ingest that processed growth sets owner attention for stats.

    Cost is an enhancement to the stream and never a precondition for it: a
    contended or failed accounting write is logged and the transcript still
    advances, because stalling the turns a reader is watching is strictly worse
    than showing them beside a stale figure.  Returns the accounting ingest's
    stats (``None`` when it failed), for the callers that genuinely depend on
    the accounting result -- the account-scoped Codex tail, which needs the
    physical account-range decision committed before transcript ingest, and
    child discovery -- and must not ingest the transcript past it.
    """
    try:
        stats = _live_tail_request("cache", sync, changed)
    except Exception as exc:  # noqa: BLE001
        handler.log_error(
            "api/conversation/events %s accounting sync failed: %r",
            label, exc,
        )
        return None
    if label == "codex" and getattr(stats, "files_processed", 0):
        _cctally_core.notify_owner("stats", _cctally_core.Readiness(
            "stats", True, None, frozenset({"quota_projection_incomplete"})))
    return stats

# Live-tail watch-loop tuning — used ONLY by _handle_get_conversation_events_impl
# below, so moved here with the events handler (spec §4.1 / §6).
_LIVE_TAIL_POLL_INTERVAL = 1.0      # seconds between stat polls of the open file(s)
_LIVE_TAIL_DEBOUNCE = 0.25          # settle window after first detected growth
_LIVE_TAIL_KEEPALIVE = 15.0         # idle keep-alive cadence (proxy guard)
_LIVE_TAIL_FILE_RESET_EVERY = 10    # re-resolve the session file set every N cycles


# #682 — progressive outline transport.  The canonical outline remains the
# legacy endpoint body; an opt-in request gets a constant-size opaque transfer
# ticket. The first bounded chunk request materializes the canonical body, so
# the initial reader response never waits on or transfers the whole outline.
# Keeping the cache process-local avoids a second durable transcript surface.
_OUTLINE_TRANSFER_CHUNK = 192 * 1024
_OUTLINE_TRANSFER_ITEM_CAP = 32 * 1024 * 1024
_OUTLINE_TRANSFER_TOTAL_CAP = 64 * 1024 * 1024
_OUTLINE_TRANSFER_COUNT_CAP = 128
_OUTLINE_TRANSFER_TTL = 120.0
_OUTLINE_TRANSFER_REQUEST_DEADLINE = 15.0
_OUTLINE_TRANSFER_MAX_WAITERS = 32
_OUTLINE_TRANSFER_MAX_WAITERS_PER_TOKEN = 16
_OUTLINE_TRANSFER_MAX_PRODUCERS = 2
_OUTLINE_TRANSFERS = collections.OrderedDict()
_OUTLINE_TRANSFERS_BYTES = 0
_OUTLINE_TRANSFERS_EVICTIONS = 0
_OUTLINE_TRANSFERS_FALLBACKS = 0
_OUTLINE_TRANSFERS_WAITERS = 0
_OUTLINE_TRANSFERS_PRODUCERS = 0
_OUTLINE_TRANSFERS_LOCK = threading.Lock()
# #862 I8q: the retained-size walk of every transfer cost 2.15 ms of each
# `/api/debug/backend` GET at full size (15.7 GETs/s) although the cache had
# not changed. Every writer of `_OUTLINE_TRANSFERS` or of a record in it
# bumps this counter under the lock (`_outline_transfers_changed_locked`),
# and the estimate is reused while the counter (and the byte cap it was
# walked against) it was measured at is current.
_OUTLINE_TRANSFERS_CHANGES = 0
_OUTLINE_TRANSFERS_ESTIMATE: "tuple[tuple[int, int], int] | None" = None


@dataclasses.dataclass
class _OutlineTransferRecord:
    created: float
    builder: object
    payload: bytes | None = None
    digest: str | None = None
    state: str = "pending"
    waiters: int = 0
    deadline: float | None = None
    failure_status: int | None = None
    failure_body: dict | None = None
    cancelled: threading.Event = dataclasses.field(default_factory=threading.Event)
    ready: threading.Event = dataclasses.field(default_factory=threading.Event)


def _outline_transfers_changed_locked() -> None:
    """Record a write to the transfer cache: invalidates the reused estimate.

    Called, under ``_OUTLINE_TRANSFERS_LOCK``, after every change to the
    OrderedDict (insert, drop, reorder) and to any record it holds (state,
    waiters, deadline, payload, failure, the two events)."""
    global _OUTLINE_TRANSFERS_CHANGES
    _OUTLINE_TRANSFERS_CHANGES += 1


def _outline_transfer_estimated_bytes_locked() -> int:
    """The retained size of every transfer, walked only after a write.

    The walk is a function of the objects the cache reaches and every one of
    them is written only under the lock by a writer that bumps the change
    counter, so an estimate measured at the current counter equals a walk
    now. The admission and eviction loops bump before they re-ask, so they
    always see a walk of the state they are deciding on.

    One referent changes outside the lock: a reader blocked in
    ``record.ready.wait()`` sits in that event's waiter deque, whose shell
    ``sys.getsizeof`` charges by 64-slot block. A walk taken while readers
    wait is racy against them either way (a cold walk an instant later can
    differ by that block too), and the next write re-walks."""
    global _OUTLINE_TRANSFERS_ESTIMATE
    key = (_OUTLINE_TRANSFERS_CHANGES, _OUTLINE_TRANSFER_TOTAL_CAP)
    memo = _OUTLINE_TRANSFERS_ESTIMATE
    if memo is not None and memo[0] == key:
        return memo[1]
    estimate = retained_size_bytes(
        _OUTLINE_TRANSFERS, stop_after=_OUTLINE_TRANSFER_TOTAL_CAP)
    _OUTLINE_TRANSFERS_ESTIMATE = (key, estimate)
    return estimate


def _clear_outline_transfers() -> None:
    """Drop every transfer and its byte count. For tests and measurement."""
    global _OUTLINE_TRANSFERS_BYTES
    with _OUTLINE_TRANSFERS_LOCK:
        _OUTLINE_TRANSFERS.clear()
        _OUTLINE_TRANSFERS_BYTES = 0
        _outline_transfers_changed_locked()


def outline_transfer_cache_stats():
    with _OUTLINE_TRANSFERS_LOCK:
        return {
            "estimatedBytes": _outline_transfer_estimated_bytes_locked(),
            "maxBytes": _OUTLINE_TRANSFER_TOTAL_CAP,
            "payloadBytes": int(_OUTLINE_TRANSFERS_BYTES),
            "entryCount": len(_OUTLINE_TRANSFERS),
            "maxEntries": _OUTLINE_TRANSFER_COUNT_CAP,
            "evictionCount": int(_OUTLINE_TRANSFERS_EVICTIONS),
            "fallbackCount": int(_OUTLINE_TRANSFERS_FALLBACKS),
            "admittedWaiters": int(_OUTLINE_TRANSFERS_WAITERS),
            "activeProducers": int(_OUTLINE_TRANSFERS_PRODUCERS),
        }


# #862 I8g — browse-rail reuse. The browser re-requests page 1 of each rail on
# every change signal, and at full size the Claude rail's store reads cover
# every retained session. A browse result read from stores that have not
# changed since is reused: the Codex envelope whole (a pure function of the
# conversations and cache stores), and for Claude only its store-derived base
# (`claude_browse_base`), because its project attribution resolves git roots
# on the filesystem, which no store identity certifies. Admission still runs
# on every request (the session is opened either way), so a store refused for
# maintenance or contention answers exactly as before.
_BROWSE_REUSE_MAX_BYTES = 16 * 1024 * 1024
_BROWSE_REUSE_ITEM_CAP = 8 * 1024 * 1024
_BROWSE_REUSE_MAX_ENTRIES = 8
#: A store file modified this recently is not certified: a filesystem with a
#: coarse timestamp clock could give a later same-size WAL rewrite the same
#: mtime (the "racy clean" case), so nothing read now is kept or reused.
_BROWSE_REUSE_SETTLE_NS = 2_000_000_000
_BROWSE_REUSE = collections.OrderedDict()
_BROWSE_REUSE_BYTES = 0
_BROWSE_REUSE_EVICTIONS = 0
_BROWSE_REUSE_FALLBACKS = 0
_BROWSE_REUSE_LOCK = threading.Lock()


def _browse_store_identity():
    """What a browse result read now is a function of, or None.

    The stat identity (device, inode, size, mtime and ctime in nanoseconds)
    of the conversations and cache stores' main files, WALs and rollback
    journals: a commit writes a WAL (or a main file and its journal), a
    checkpoint writes the main file, and a replacement or rebuild changes an
    inode. It is taken BEFORE the session opens, so a commit racing the read
    can only leave a newer result under an older identity, which no later
    request presents. None (measure directly) on any stat error, or when a
    leg changed within `_BROWSE_REUSE_SETTLE_NS` of now."""
    try:
        access = _store_access()
        settled_before = time.time_ns() - _BROWSE_REUSE_SETTLE_NS
        legs = []
        for store in ("conversations", "cache"):
            path = pathlib.Path(access._store_db_path(store))
            for leg in (path, pathlib.Path(f"{path}-wal"),
                        pathlib.Path(f"{path}-journal")):
                try:
                    st = os.stat(leg)
                except FileNotFoundError:
                    legs.append(None)
                    continue
                if max(st.st_mtime_ns, st.st_ctime_ns) >= settled_before:
                    return None
                legs.append((st.st_dev, st.st_ino, st.st_size,
                             st.st_mtime_ns, st.st_ctime_ns))
        return tuple(legs)
    except Exception:  # noqa: BLE001 -- reuse is an optimization only
        return None


def _browse_reuse_get(key):
    if key is None:
        return None
    with _BROWSE_REUSE_LOCK:
        entry = _BROWSE_REUSE.get(key)
        if entry is None:
            return None
        _BROWSE_REUSE.move_to_end(key)
        return entry[0]


def _browse_reuse_put(key, value) -> None:
    """Admit ``value`` charged by its retained size; an oversized one is
    counted and not kept. Entries of an older store identity are dropped."""
    global _BROWSE_REUSE_BYTES, _BROWSE_REUSE_EVICTIONS, _BROWSE_REUSE_FALLBACKS
    if key is None:
        return
    size = retained_size_bytes(value, stop_after=_BROWSE_REUSE_ITEM_CAP)
    with _BROWSE_REUSE_LOCK:
        if size > _BROWSE_REUSE_ITEM_CAP:
            _BROWSE_REUSE_FALLBACKS += 1
            return
        for stale in [k for k in _BROWSE_REUSE if k[0] != key[0] or k == key]:
            _BROWSE_REUSE_BYTES -= _BROWSE_REUSE.pop(stale)[1]
            if stale != key:
                _BROWSE_REUSE_EVICTIONS += 1
        while _BROWSE_REUSE and (
                len(_BROWSE_REUSE) >= _BROWSE_REUSE_MAX_ENTRIES
                or _BROWSE_REUSE_BYTES + size > _BROWSE_REUSE_MAX_BYTES):
            _BROWSE_REUSE_BYTES -= _BROWSE_REUSE.popitem(last=False)[1][1]
            _BROWSE_REUSE_EVICTIONS += 1
        _BROWSE_REUSE[key] = (value, size)
        _BROWSE_REUSE_BYTES += size


def _browse_reuse_clear() -> None:
    global _BROWSE_REUSE_BYTES
    with _BROWSE_REUSE_LOCK:
        _BROWSE_REUSE.clear()
        _BROWSE_REUSE_BYTES = 0


def browse_reuse_cache_stats():
    with _BROWSE_REUSE_LOCK:
        return {
            "estimatedBytes": int(_BROWSE_REUSE_BYTES),
            "maxBytes": _BROWSE_REUSE_MAX_BYTES,
            "entryCount": len(_BROWSE_REUSE),
            "maxEntries": _BROWSE_REUSE_MAX_ENTRIES,
            "evictionCount": int(_BROWSE_REUSE_EVICTIONS),
            "fallbackCount": int(_BROWSE_REUSE_FALLBACKS),
        }


def _drop_outline_transfer_locked(token):
    """Remove one transfer and keep the materialized-byte count exact."""
    global _OUTLINE_TRANSFERS_BYTES
    record = _OUTLINE_TRANSFERS.pop(token, None)
    if record is not None:
        if record.payload is not None:
            _OUTLINE_TRANSFERS_BYTES -= len(record.payload)
        record.cancelled.set()
        record.ready.set()
        _outline_transfers_changed_locked()
    return record


def _prune_outline_transfers_locked(now):
    expired = [token for token, record in _OUTLINE_TRANSFERS.items()
               if now - record.created > _OUTLINE_TRANSFER_TTL]
    for token in expired:
        _drop_outline_transfer_locked(token)


def _store_outline_transfer(builder):
    """Store a lazy canonical-body builder and return opaque metadata."""
    global _OUTLINE_TRANSFERS_BYTES, _OUTLINE_TRANSFERS_EVICTIONS
    now = time.monotonic()
    token = secrets.token_urlsafe(24)
    with _OUTLINE_TRANSFERS_LOCK:
        _prune_outline_transfers_locked(now)
        # A deterministic token factory in tests, or a vanishingly unlikely
        # production collision, cancels the prior generation before replacement.
        _drop_outline_transfer_locked(token)
        _OUTLINE_TRANSFERS[token] = _OutlineTransferRecord(now, builder)
        _outline_transfers_changed_locked()
        while _OUTLINE_TRANSFERS and (
            len(_OUTLINE_TRANSFERS) > _OUTLINE_TRANSFER_COUNT_CAP
            or _outline_transfer_estimated_bytes_locked()
                > _OUTLINE_TRANSFER_TOTAL_CAP
        ):
            _drop_outline_transfer_locked(next(iter(_OUTLINE_TRANSFERS)))
            _OUTLINE_TRANSFERS_EVICTIONS += 1
    return {"token": token, "chunk_size": _OUTLINE_TRANSFER_CHUNK}


def _claim_outline_transfer(token, *, admit=False):
    """Atomically claim a pending builder or join its in-flight generation."""
    global _OUTLINE_TRANSFERS_WAITERS, _OUTLINE_TRANSFERS_PRODUCERS
    now = time.monotonic()
    with _OUTLINE_TRANSFERS_LOCK:
        _prune_outline_transfers_locked(now)
        record = _OUTLINE_TRANSFERS.get(token)
        if record is None:
            return None
        _OUTLINE_TRANSFERS.move_to_end(token)
        _outline_transfers_changed_locked()
        if record.payload is not None:
            return "ready", record, None
        if admit:
            if (_OUTLINE_TRANSFERS_WAITERS >= _OUTLINE_TRANSFER_MAX_WAITERS
                    or record.waiters >= _OUTLINE_TRANSFER_MAX_WAITERS_PER_TOKEN
                    or (record.state == "pending" and
                        _OUTLINE_TRANSFERS_PRODUCERS >=
                        _OUTLINE_TRANSFER_MAX_PRODUCERS)):
                return "busy", record, None
            record.waiters += 1
            _OUTLINE_TRANSFERS_WAITERS += 1
            _outline_transfers_changed_locked()
        if record.state == "pending":
            record.state = "building"
            if admit:
                record.deadline = min(
                    now + _OUTLINE_TRANSFER_REQUEST_DEADLINE,
                    record.created + _OUTLINE_TRANSFER_TTL,
                )
                _OUTLINE_TRANSFERS_PRODUCERS += 1
            _outline_transfers_changed_locked()
            return "build", record, record.builder
        return "wait", record, None


def _release_outline_transfer_waiter(token, record):
    """An abandoned last reader cancels its producer without releasing its slot."""
    global _OUTLINE_TRANSFERS_WAITERS
    with _OUTLINE_TRANSFERS_LOCK:
        record.waiters -= 1
        _OUTLINE_TRANSFERS_WAITERS -= 1
        _outline_transfers_changed_locked()
        if (record.waiters == 0 and record.state == "building"
                and _OUTLINE_TRANSFERS.get(token) is record):
            _drop_outline_transfer_locked(token)


def _finish_outline_transfer_failure(token, record, status, body):
    """Publish one failure to admitted readers and retire only this generation."""
    with _OUTLINE_TRANSFERS_LOCK:
        if _OUTLINE_TRANSFERS.get(token) is not record:
            return False
        record.failure_status = status
        record.failure_body = body
        _drop_outline_transfer_locked(token)
        return True


def _outline_transfer_builder(token):
    """Compatibility probe: claim one builder, ``False`` if joined/ready."""
    claim = _claim_outline_transfer(token)
    if claim is None:
        return None
    action, _record, builder = claim
    return builder if action == "build" else False


def _materialize_outline_transfer(token, payload, *, claim=None):
    """Publish immutable canonical bytes into a still-live lazy transfer."""
    global _OUTLINE_TRANSFERS_BYTES
    global _OUTLINE_TRANSFERS_EVICTIONS, _OUTLINE_TRANSFERS_FALLBACKS
    if len(payload) > _OUTLINE_TRANSFER_ITEM_CAP:
        with _OUTLINE_TRANSFERS_LOCK:
            current = _OUTLINE_TRANSFERS.get(token)
            if current is not None and (claim is None or current is claim):
                current.failure_status = 413
                current.failure_body = {
                    "error": "outline exceeds progressive transfer limit"}
                _drop_outline_transfer_locked(token)
                _OUTLINE_TRANSFERS_FALLBACKS += 1
        return "too_large"
    now = time.monotonic()
    digest = hashlib.sha256(payload).hexdigest()
    with _OUTLINE_TRANSFERS_LOCK:
        _prune_outline_transfers_locked(now)
        record = _OUTLINE_TRANSFERS.get(token)
        if record is None or (claim is not None and record is not claim):
            return "expired"
        if record.cancelled.is_set():
            return "expired"
        if record.payload is not None:
            return "ready"
        while (_OUTLINE_TRANSFERS and
               _OUTLINE_TRANSFERS_BYTES + len(payload) > _OUTLINE_TRANSFER_TOTAL_CAP):
            victim = next(
                ((old_token, old_record)
                 for old_token, old_record in _OUTLINE_TRANSFERS.items()
                 if old_token != token),
                None,
            )
            if victim is None:
                break
            old_token, _old_record = victim
            _drop_outline_transfer_locked(old_token)
            _OUTLINE_TRANSFERS_EVICTIONS += 1
        record.payload = payload
        record.digest = digest
        record.builder = None
        record.state = "ready"
        _OUTLINE_TRANSFERS_BYTES += len(payload)
        _outline_transfers_changed_locked()
        while (_OUTLINE_TRANSFERS
               and _outline_transfer_estimated_bytes_locked()
               > _OUTLINE_TRANSFER_TOTAL_CAP):
            victim = next(
                (old_token for old_token in _OUTLINE_TRANSFERS
                 if old_token != token),
                None,
            )
            if victim is None:
                record.failure_status = 413
                record.failure_body = {
                    "error": "outline exceeds progressive transfer limit"}
                _drop_outline_transfer_locked(token)
                _OUTLINE_TRANSFERS_FALLBACKS += 1
                return "too_large"
            _drop_outline_transfer_locked(victim)
            _OUTLINE_TRANSFERS_EVICTIONS += 1
        record.ready.set()
        _outline_transfers_changed_locked()
    return "ready"


def _cancel_outline_transfer(token, *, claim=None) -> bool:
    """Cancel one exact transfer generation and wake every joined reader."""
    with _OUTLINE_TRANSFERS_LOCK:
        current = _OUTLINE_TRANSFERS.get(token)
        if current is None or (claim is not None and current is not claim):
            return False
        _drop_outline_transfer_locked(token)
        return True


def _reject_outline_transfer_too_large(token, *, claim) -> bool:
    """Drop one exact over-cap generation without allocating a sentinel body."""
    global _OUTLINE_TRANSFERS_FALLBACKS
    with _OUTLINE_TRANSFERS_LOCK:
        current = _OUTLINE_TRANSFERS.get(token)
        if current is None or current is not claim:
            return False
        current.failure_status = 413
        current.failure_body = {
            "error": "outline exceeds progressive transfer limit"}
        _drop_outline_transfer_locked(token)
        _OUTLINE_TRANSFERS_FALLBACKS += 1
        return True


def _read_outline_transfer(token, offset):
    """Return one immutable chunk, or ``None`` when the token is gone."""
    now = time.monotonic()
    with _OUTLINE_TRANSFERS_LOCK:
        _prune_outline_transfers_locked(now)
        record = _OUTLINE_TRANSFERS.get(token)
        if record is None:
            return None
        payload, digest = record.payload, record.digest
        _OUTLINE_TRANSFERS.move_to_end(token)
        _outline_transfers_changed_locked()
    if payload is None:
        return None
    if offset < 0 or offset > len(payload):
        raise ValueError("offset out of range")
    chunk = payload[offset:offset + _OUTLINE_TRANSFER_CHUNK]
    next_offset = offset + len(chunk)
    return {
        "offset": offset,
        "next_offset": next_offset,
        "total": len(payload),
        "sha256": digest,
        "done": next_offset == len(payload),
        "chunk": base64.b64encode(chunk).decode("ascii"),
    }


# Module-local forwarders for the two generic query-string helpers that STAY
# in the dashboard (24 call sites in the moved handlers; the dashboard is fully
# loaded before any handler runs, so the call-time reach is cycle-free).
def _qs_str(*args, **kwargs):
    return sys.modules["_cctally_dashboard"]._qs_str(*args, **kwargs)


def _qs_int(*args, **kwargs):
    return sys.modules["_cctally_dashboard"]._qs_int(*args, **kwargs)


# #177 S6 / #217 S2: valid kind facets for the conversation routes. Kept in
# lockstep with the kernel (``_lib_conversation_query._SEARCH_KINDS`` /
# ``_FIND_KINDS``; the kernel re-raises ValueError on an unknown kind, and the
# handlers reject with a 400 BEFORE the call — ``_run_conversation_query``
# collapses every kernel exception to a 500, so a per-route 4xx must be decided
# in the handler, not via try/except around the kernel).
#
# P1-1 (load-bearing kind-validation SPLIT): the cross-session search route
# accepts ``title`` and ``files``; the in-conversation ``/find`` route does NOT —
# its kernel (``find_in_conversation``) indexes ``_FIND_KIND_COLUMNS[kind]``,
# which has no ``title``/``files`` entry, so accepting them there would be a 500
# KeyError. Two distinct tuples keep ``/find?kind=title`` and ``/find?kind=files``
# a clean 400.
_CONV_SEARCH_KINDS = (
    "all", "prompts", "assistant", "tools", "thinking", "title", "files")
_CONV_FIND_KINDS = ("all", "prompts", "assistant", "tools", "thinking")


class _BadConversationFilter(Exception):
    """Internal sentinel: a browse-filter query param failed validation. The
    parse helper has ALREADY sent the 400 response when this is raised, so the
    caller just unwinds and returns (the conversation routes all 400 on bad
    input, consistent with the search ``kind`` facet). Module-private."""


def _cached_file_sigs(conn, paths):
    """{path: size_bytes} from conversation_source_files for the given paths — the transcript cache's
    own view of how far each file is ingested. Size-only by design, matching the
    watch kernel's size-only signature (`file_sig`) and sync_cache's size-only
    delta signal: mtime is NOT consulted, because a size-unchanged ingest does
    not refresh session_files.mtime_ns and a stale mtime would re-detect
    'changed' every cycle forever. Used to baseline the live-tail watch so a file
    the cache hasn't caught up on reads as 'changed' on cycle 1 (spec §2.4).
    Paths with no row are simply absent → treated as changed."""
    out = {}
    if not paths:
        return out
    placeholders = ",".join("?" for _ in paths)
    try:
        rows = conn.execute(
            f"SELECT path, size_bytes FROM conversation_source_files "
            f"WHERE path IN ({placeholders})", list(paths)).fetchall()
    except sqlite3.OperationalError:
        return out
    for p, size in rows:
        out[p] = size
    return out


#: The cursor columns a Codex live-tail signature is computed from (#968 5.9;
#: #970 appends ``container_path``, the accepted location).
_CODEX_WATCH_SIG_COLUMNS = (
    "path, size_bytes, container_kind, container_size_bytes, mtime_ns, "
    "device_id, inode, pending_container_fingerprint, container_path")


def _codex_watch_kernel():
    return sys.modules["cctally"]._load_sibling("_lib_codex_conversation_watch")


def _codex_watch_locations():
    """The configured Codex container locations (#970), for one batch."""
    return tuple(_rc.CodexLocations(root.walk_root, root.archive_root)
                 for root in _codex_provider_roots())


def _codex_lazy_locations():
    """A memoized locations getter: resolved on first need, at most once.

    A home without archived containers never needs it, so its signatures
    cost exactly what they cost before #970.
    """
    memo: list = []

    def get():
        if not memo:
            memo.append(_codex_watch_locations())
        return memo[0]

    return get


def _codex_sig_location(container_path, logical, locations) -> str:
    """The location a stored container path names (#970 A8).

    NULL is the logical path (dated). A container whose directory is the
    rollout's archive directory — canonically, when the spellings differ —
    is ``"archive"``; anything else (the dated twin, an uncontained stored
    path) is ``"dated"``. This is exactly how selection names a location, so
    a committed signature equals the observation of the same container.
    """
    if not container_path:
        return _rc.DATED
    parent = pathlib.Path(container_path).parent
    if parent == pathlib.Path(logical).parent:
        return _rc.DATED
    archive_dir = _rc.archive_dir_for(logical, locations())
    if archive_dir is None:
        return _rc.DATED
    if parent == archive_dir:
        return _rc.ARCHIVE
    try:
        same = os.path.realpath(parent) == os.path.realpath(archive_dir)
    except (OSError, ValueError):
        return _rc.DATED
    return _rc.ARCHIVE if same else _rc.DATED


def _codex_observe_watch_sig(path, locations=None):
    """The live probe: the selected container's signature, archive included.

    The dated containers are tried first through the leaf alone, so a dated
    rollout costs exactly today's probe; only when neither exists, and the
    path is a dated rollout of a native home, are its archive candidates
    observed (#970 A8), the signature then carrying ``"archive"``.
    """
    sig = _rc.observe_watch_sig(path)
    if sig is not None:
        return sig
    if _rc.archive_name_date(pathlib.Path(str(path)).name) is None:
        return None
    archive_dir = _rc.archive_dir_for(
        path, (locations or _codex_watch_locations)())
    if archive_dir is None:
        return None
    return _rc.observe_watch_sig(path, archive_dir=archive_dir)


def _codex_acknowledged_sig(row, locations=None):
    """The live-tail signature one ``codex_conversation_source_files`` row
    acknowledges (#968 spec 5.9).

    A container already recorded as pending (or unverified) work is
    acknowledged at its recorded fingerprint: the verification executor owns
    it, and rescheduling it on every poll is the non-convergence I9 forbids.
    Otherwise the accepted container's signature: ``("plain", size)`` for
    plain, which is today's committed size, or the container identity for a
    zstd container. #970: either carries the container's location exactly as
    the observation does (``"archive"`` appended only outside the dated
    location), derived from the recorded container path.
    """
    path, size, kind, csize, mtime_ns, device, inode, pending, stored = row
    locations = locations or _codex_lazy_locations()
    if pending:
        fingerprint = _rc.ContainerFingerprint.from_json(pending)
        if fingerprint is not None:
            return fingerprint.watch_sig(
                _codex_sig_location(fingerprint.path, path, locations))
    return _codex_watch_kernel().committed_watch_sig(
        kind, size, csize, mtime_ns, device, inode,
        location=_codex_sig_location(stored, path, locations))


def _codex_cached_file_sigs(conn, paths):
    """{path: acknowledged signature} from ``codex_conversation_source_files``
    for the given paths — the Codex analogue of ``_cached_file_sigs`` (spec
    §5.2), in the container-aware shape the Codex observation seam returns
    (#968 spec 5.9). Paths with no row are absent → treated as changed.
    Baselines the Codex live-tail watch against the cache's own committed
    cursor so growth during an ingest is re-detected next cycle (the per-path
    committed-cursor invariant — the S6 physical mutation sequence is at most
    an extra certificate, never this cursor's replacement)."""
    out = {}
    if not paths:
        return out
    placeholders = ",".join("?" for _ in paths)
    try:
        rows = conn.execute(
            f"SELECT {_CODEX_WATCH_SIG_COLUMNS} "
            f"FROM codex_conversation_source_files "
            f"WHERE path IN ({placeholders})", list(paths)).fetchall()
    except sqlite3.OperationalError:
        return out
    locations = _codex_lazy_locations()
    for row in rows:
        out[row[0]] = _codex_acknowledged_sig(row, locations)
    return out


def _codex_all_committed_sizes(conn):
    """{path: acknowledged signature} for EVERY tracked Codex file — fed to the
    frontier as both the ``known_paths`` diff set and the ``committed_sizes``
    growth baseline, which the kernel compares with ``codex_sig_advanced``
    (#968 spec 5.9). A plain SELECT (no lock), so it never widens the SSE lock
    scope."""
    try:
        rows = conn.execute(
            f"SELECT {_CODEX_WATCH_SIG_COLUMNS} "
            "FROM codex_conversation_source_files").fetchall()
    except sqlite3.OperationalError:
        return {}
    locations = _codex_lazy_locations()
    return {row[0]: _codex_acknowledged_sig(row, locations) for row in rows}


def _codex_seal_token(conn):
    """The publication barrier's seal token (Task 11's ``SEAL_SEQ_KEY``), read
    through the attached cache; ``None`` when unreadable, which never re-arms
    anything."""
    barrier = sys.modules["cctally"]._load_sibling(
        "_lib_codex_publication_barrier")
    try:
        row = conn.execute(
            "SELECT value FROM cache_db.cache_meta WHERE key=?",
            (barrier.SEAL_SEQ_KEY,)).fetchone()
    except sqlite3.Error:
        return None
    return None if row is None else row[0]


@dataclasses.dataclass
class _CodexWatchIngest:
    """Stream-local observations, separate from the durable ingest result.

    ``stats.targeted_clean`` remains authoritative for ingest completion. A
    held container can acknowledge its observed signature without certifying
    any accounting or transcript work as complete (T12-INTEG01).
    """

    stats: object
    accounting_blocked: bool = False
    acknowledged: dict = dataclasses.field(default_factory=dict)
    observation_visible: bool = False

    def __getattr__(self, name):
        return getattr(self.stats, name)


def _codex_observation_hold_only(stats, *, executor_owned=False):
    """Recognize container holds without overlooking an actual ingest loss.

    This is only admission to a stream-local observation acknowledgment,
    never a replacement for ``targeted_clean`` or a frontier certificate.
    Unknown skipped reasons and every failed/contended ingest stay dirty.
    """
    if any(getattr(stats, name, False) for name in (
            "lock_contended", "deferred_reason", "files_failed",
            "files_deferred_torn", "files_deferred_reset", "maintenance_failed",
            "budget_exhausted", "drain_yielded", "rebuild_refused")):
        return False
    if getattr(stats, "barrier_retry", False) and not executor_owned:
        return False
    # #1052: every skip the pass saw, its unit phase's included, when the
    # stats object splits them; otherwise its single census dict.
    every_skip = getattr(stats, "all_container_skipped", None)
    skipped = (every_skip() if callable(every_skip)
               else getattr(stats, "container_skipped", {}))
    return (bool(getattr(stats, "container_pending", 0) or any(skipped.values()))
            and set(skipped) <= {
                "decoder-unavailable", "decode-error", "read-error",
                "unstable-stat", "verification-pending", "verification-unverified"})


def _codex_watch_probes(conn):
    """Container observations and committed cursors for both Codex polls.

    Pending fingerprints acknowledge executor-owned work. A container held
    without a recorded fingerprint acknowledges the pre-ingest observation,
    so replacement during ingest is still detected. These are observation
    acknowledgments only: durable pending work remains dirty.

    A scoped accounting hold cannot run transcript ingest. It acknowledges
    the observation quietly and retries once accounting accepts that exact
    container. Failed or contended accounting remains unacknowledged. Plain
    barrier-deferred files wait at their pre-ingest observation until a real
    file change or a readable new seal token re-arms them once.
    """
    observed: dict = {}
    deferred: dict = {}     # path -> (pre-ingest signature, seal token)
    accounting_wait: dict = {}  # path -> observed container awaiting accounting
    rearmed: set = set()
    # #970: resolved once per stream, and only when an archived container
    # is actually met.
    locations = _codex_lazy_locations()

    def accounting_accepted(path, sig):
        try:
            row = conn.execute(
                f"SELECT {_CODEX_WATCH_SIG_COLUMNS} "
                "FROM cache_db.codex_session_files "
                "WHERE path=? AND container_state='accepted'", (path,)).fetchone()
        except sqlite3.Error:
            return False
        return (row is not None
                and _codex_acknowledged_sig(row, locations) == sig)

    def executor_owns_observations(paths):
        # Publication-unit planning can encounter the same pending container
        # as phase one and set barrier_retry. Acknowledge only when EVERY
        # changed path has durable executor ownership of the exact observation;
        # a failed plain/accepted contributor must keep the whole poll retrying.
        if not paths:
            return False
        marks = ",".join("?" for _ in paths)
        try:
            rows = conn.execute(
                "SELECT path,pending_container_fingerprint "
                "FROM codex_conversation_source_files "
                f"WHERE path IN ({marks}) AND container_state='pending'",
                list(paths)).fetchall()
        except sqlite3.Error:
            return False
        if len(rows) != len(paths):
            return False
        for path, pending in rows:
            fingerprint = _rc.ContainerFingerprint.from_json(pending)
            before = observed.get(path)
            if (fingerprint is None or before is None
                    or before[0] != _rc.ZSTD
                    or fingerprint.watch_sig(_codex_sig_location(
                        fingerprint.path, path, locations)) != before):
                return False
        return True

    def stat_fn(path):
        sig = _codex_observe_watch_sig(path, locations)
        observed[path] = sig
        waiting = accounting_wait.get(path)
        if waiting is not None:
            if sig != waiting:
                del accounting_wait[path]
            elif accounting_accepted(path, sig):
                del accounting_wait[path]
                rearmed.add(path)
        held = deferred.get(path)
        if held is not None:
            token = _codex_seal_token(conn)
            if sig != held[0] or (token is not None and token != held[1]):
                del deferred[path]
                if sig == held[0]:
                    rearmed.add(path)
        if path in rearmed and sig is not None:
            return ("rearm",) + tuple(sig)
        return sig

    def committed_sig(path):
        rearmed.discard(path)       # reached only after a clean ingest
        held = deferred.get(path)
        if held is not None:
            return held[0]
        acknowledged = _codex_cached_file_sigs(conn, [path]).get(path)
        before = observed.get(path)
        if (before is not None and before[0] == _rc.ZSTD
                and acknowledged != before):
            return before
        return acknowledged

    def settle_ingest(ingest):
        def settled(changed):
            token = _codex_seal_token(conn)
            result = ingest(changed)
            if isinstance(result, _CodexWatchIngest):
                stats = result.stats
            else:
                stats = result
                result = _CodexWatchIngest(stats)
            clean = getattr(stats, "targeted_clean", False)
            executor_owned = (
                getattr(stats, "barrier_retry", False)
                and not result.accounting_blocked
                and not getattr(stats, "barrier_files_deferred", 0)
                and executor_owns_observations(changed))
            held_only = _codex_observation_hold_only(
                stats, executor_owned=executor_owned)
            if not clean and not held_only:
                return result
            acknowledged = _codex_cached_file_sigs(conn, list(changed))
            plain_deferred = 0
            for path in changed:
                before = observed.get(path)
                if before is None:
                    continue
                if before[0] == _rc.ZSTD and held_only:
                    # The pass actually observed this container, even if the
                    # verification executor still owes its durable work.
                    result.acknowledged[path] = before
                    rearmed.discard(path)
                    if result.accounting_blocked:
                        accounting_wait[path] = before
                elif (not result.accounting_blocked
                      and getattr(stats, "barrier_files_deferred", 0)
                      and before[0] != _rc.ZSTD
                      and _codex_watch_kernel().codex_sig_advanced(
                          before, acknowledged.get(path))):
                    # Phase-one deferrals can publish in phase two. Only a
                    # committed cursor behind the probe still owes this work;
                    # ingestion may already have consumed a later append.
                    deferred[path] = (before, token)
                    result.acknowledged[path] = before
                    plain_deferred += 1
                elif not result.accounting_blocked and not clean:
                    # A mixed pass may have committed a plain contributor
                    # while holding a container. Keep its committed cursor.
                    sig = acknowledged.get(path)
                    if sig is not None:
                        result.acknowledged[path] = sig
            if (plain_deferred == len(changed)
                    and not getattr(stats, "targeted_visible", False)):
                stats.targeted_visible = False
            result.observation_visible = (
                not clean and bool(result.acknowledged)
                and not result.accounting_blocked
                and not getattr(stats, "barrier_retry", False)
                and bool(getattr(stats, "targeted_visible", True)))
            return result
        return settled

    return stat_fn, committed_sig, settle_ingest


def _codex_classified_paths(conn, paths):
    """Of ``paths``, those whose targeted ingest now carries a conversation key
    (``codex_session_files.last_conversation_key`` non-null) — i.e. classified
    (child or non-child). The driver reaps these from the frontier's pending set
    (§5.4): a child has already widened the file set; a non-child needs no
    further attention. Paths still unclassified (incomplete session_meta / a
    dirty first ingest) stay pending and are retried."""
    if not paths:
        return set()
    placeholders = ",".join("?" for _ in paths)
    try:
        rows = conn.execute(
            f"SELECT path FROM codex_conversation_source_files "
            f"WHERE path IN ({placeholders}) AND last_conversation_key IS NOT NULL",
            list(paths)).fetchall()
    except sqlite3.OperationalError:
        return set()
    return {r[0] for r in rows}


def _codex_walk_root_for_conversation(conn, conversation_key):
    """The container locations of the conversation's OWN provider root (the
    frontier's scope — §5.4): its configured ``walk_root`` and, for a native
    home, its ``archive_root`` (#970), as ``_rc.CodexLocations``. Resolves the
    conversation's ``source_root_key`` via its thread facts, then matches it to
    a currently-configured provider root. ``None`` when the conversation has no
    thread row or its root is no longer configured (the frontier is then
    skipped — DB re-resolve alone still runs)."""
    cq = _conversation_query_impl_codex()
    thread = cq._thread_facts(conn, conversation_key)
    if thread is None:
        return None
    source_root_key = thread[3]
    for root in _codex_provider_roots():
        if root.source_root_key == source_root_key:
            return _rc.CodexLocations(root.walk_root, root.archive_root)
    return None


def _conversation_query_impl_codex():
    """Lazy-load the Codex conversation query kernel (source-path resolver +
    existence probe + thread facts for the live-tail file set)."""
    return sys.modules["cctally"]._load_sibling("_lib_codex_conversation_query")


def _conversation_dispatch_impl():
    """Lazy-load the provider-neutral dispatch kernel (the SSE preflight)."""
    return sys.modules["cctally"]._load_sibling("_lib_conversation_dispatch")


def _conversation_query_impl():
    """Lazy-load the pure conversation query kernel (Plan 2, §3)."""
    return sys.modules["cctally"]._load_sibling("_lib_conversation_query")


# ── #294 S7 — dual-form conversation routes (spec §2) ─────────────────────────
# Entity routes qualify lexically (an id beginning ``v1.`` opts into the neutral
# envelope contract); the three collection routes qualify by an explicit strict
# ``?source={claude,codex}``. Absence of qualification keeps today's Claude path
# byte-identical (the legacy code never touches the resolver). This is C1/C2.

# Every conversation param recognized across the three collection routes (§2.2).
# A qualified request rejects (400) any RECOGNIZED param not in that route's
# accepted whitelist; a GENUINELY unknown param (not in this set) is ignored,
# matching legacy leniency. Entity-only params (after/before/tail/scope/regex/…)
# are deliberately absent — they are meaningless on a collection route, so they
# fall to "genuinely unknown → ignored".
_RECOGNIZED_CONVERSATION_PARAMS = (
    "source", "account", "project_key", "model", "limit", "cursor", "selected", "q", "kind",
    "sort", "offset", "date_from", "date_to", "projects",
    "cost_min", "cost_max", "rebuild_min", "models",
)
_QUALIFIED_BROWSE_ACCEPTED = (
    "source", "account", "project_key", "model", "limit", "cursor", "selected")
_QUALIFIED_SEARCH_ACCEPTED = (
    "source", "account", "q", "kind", "limit", "cursor")
_QUALIFIED_FACETS_ACCEPTED = ("source", "account")
# A raw browse cursor is a conversation key — printable + URL-safe by construction
# (§2.2). Syntactic-only validation: reject whitespace/control/empty; echo raw.
_BROWSE_CURSOR_RE = re.compile(r"\A[!-~]+\Z")


def _resolve_effective_speed():
    """§2.4: resolve ``auto`` → a concrete speed ONCE at the route I/O boundary,
    via the SAME chokepoint the Codex reporting commands use. Search never prices;
    detail/outline/export thread it down (Claude ignores it — cost is materialized)."""
    return sys.modules["cctally"]._resolve_codex_speed("auto")


def _conversation_dispatch():
    """Lazy-load the provider-neutral dispatch kernel (the S7 entity ops)."""
    return _conversation_dispatch_impl()


def _parse_source_param(handler, qs_raw):
    """Strict ``?source=`` parse (§2.2). Returns ``(qualified, source)``:

    - ``(False, None)`` — the param is absent → the caller runs the legacy path
      byte-identically;
    - ``(True, "claude"|"codex")`` — exactly one literal value;

    or ``None`` after having ALREADY sent a 400 (blank, duplicated, ``all``, or any
    other unknown value)."""
    import urllib.parse as _u
    vals = _u.parse_qs(qs_raw, keep_blank_values=True).get("source")
    if vals is None:
        return (False, None)
    if len(vals) != 1 or vals[0] not in ("claude", "codex"):
        handler._respond_json(400, {"error": f"invalid source: {vals}"})
        return None
    return (True, vals[0])


def _validate_qualified_params(handler, qs_raw, accepted):
    """§2.2 strict qualified-param validation. Rejects (400) any RECOGNIZED
    conversation param not in ``accepted``, and any accepted param that appears
    more than once. Genuinely-unknown params (outside
    ``_RECOGNIZED_CONVERSATION_PARAMS``) are ignored. Returns the
    ``keep_blank_values`` parse map on success, or ``None`` after a 400."""
    import urllib.parse as _u
    parsed = _u.parse_qs(qs_raw, keep_blank_values=True)
    accepted_set = set(accepted)
    for name, vals in parsed.items():
        if name in _RECOGNIZED_CONVERSATION_PARAMS and name not in accepted_set:
            handler._respond_json(400, {"error": f"unexpected param: {name}"})
            return None
        if name in accepted_set and len(vals) != 1:
            handler._respond_json(400, {"error": f"duplicate param: {name}"})
            return None
    return parsed


def _parse_qualified_limit(handler, parsed):
    """Strict qualified ``limit`` (§2.2): a base-10 integer 1..500. Absent → the
    kernel default (50); malformed or out of range → 400. Returns ``(ok, limit)``
    (``ok=False`` means a 400 was already sent)."""
    vals = parsed.get("limit")
    if vals is None:
        return (True, 50)
    raw = vals[0]
    if not (raw.isascii() and raw.isdigit()):   # strict base-10, no sign/space
        handler._respond_json(400, {"error": f"bad limit: {raw}"})
        return (False, None)
    n = int(raw)
    if not (1 <= n <= 500):
        handler._respond_json(400, {"error": f"limit out of range: {n}"})
        return (False, None)
    return (True, n)


def _parse_qualified_browse_cursor(handler, parsed):
    """The browse ``cursor`` is a raw conversation key — passed verbatim both
    directions (§2.2). Syntactic-only: blank → no cursor; a non-printable /
    whitespace value → 400. Returns ``(ok, cursor)``."""
    vals = parsed.get("cursor")
    if vals is None or vals[0] == "":
        return (True, None)
    cur = vals[0]
    if not _BROWSE_CURSOR_RE.match(cur):
        handler._respond_json(400, {"error": "malformed cursor"})
        return (False, None)
    return (True, cur)


def _respond_qualified_json(handler, env):
    """Map a neutral entity envelope's ``status`` → the §2.3 HTTP JSON transport:
    ``ok`` / ``normalization_pending`` → 200; ``gone`` → 410; ``validation_error``
    → 400; anything else (``not_found`` + unknown) → 404. Body is the envelope."""
    status = (env or {}).get("status")
    if status in ("ok", "normalization_pending", "ready", "indexing"):
        handler._respond_json(200, env)
    elif status == "invalid_find_cursor":
        handler._respond_json(400, {"error": "invalid find cursor"})
    elif status == "stale_find_cursor":
        handler._respond_json(409, {"error": "stale find cursor"})
    elif status == "gone":
        handler._respond_json(410, env)
    elif status == "validation_error":
        handler._respond_json(400, env)
    else:
        handler._respond_json(404, env)


def _serve_qualified_entity(handler, dispatch_call, log_label, admit=None):
    """Run a neutral entity dispatch through the shared 500-envelope scaffold and
    map its status to the §2.3 JSON transport. For the JSON entity legs (detail,
    outline, prompts, find, payload); export/anon-map/media serve non-JSON or a
    bespoke existence probe, so they do not route through here."""
    ok, env = handler._run_conversation_query(dispatch_call, log_label,
                                              admit=admit)
    if not ok:
        return
    _respond_qualified_json(handler, env)


def _handle_qualified_browse(handler, qs_raw, source):
    """``GET /api/conversations?source=…`` (§2.2). Strict param whitelist; the
    neutral browse envelope served verbatim (codex ``normalization_pending`` is a
    legitimate 200 empty state)."""
    parsed = _validate_qualified_params(handler, qs_raw, _QUALIFIED_BROWSE_ACCEPTED)
    if parsed is None:
        return
    ok, limit = _parse_qualified_limit(handler, parsed)
    if not ok:
        return
    ok, cursor = _parse_qualified_browse_cursor(handler, parsed)
    if not ok:
        return
    project_key = (parsed.get("project_key", [None])[0] or None)
    model = (parsed.get("model", [None])[0] or None)
    selected = (parsed.get("selected", [None])[0] or None)
    speed = _resolve_effective_speed()
    disp = _conversation_dispatch()
    # #862 I8g: the identity is taken before the session opens (see
    # `_browse_store_identity`). The account is the one the session scopes,
    # read the way `_run_conversation_query_impl` reads it; an invalid one is
    # answered there before the kernel runs.
    identity = _browse_store_identity()
    account = (parsed.get("account") or [None])[0]
    pricing = id(sys.modules["cctally"]._load_sibling(
        "_lib_pricing").current_pricing_snapshot())

    def _browse(conn):
        if source == "claude":
            base_key = (None if identity is None
                        else (identity, account, "claude-base"))
            base = _browse_reuse_get(base_key)
            if base is None:
                base = disp.claude_browse_base(conn)
                _browse_reuse_put(base_key, base)
            return disp.neutral_browse(
                conn, source=source, effective_speed=speed,
                project_key=project_key, model=model, limit=limit,
                cursor=cursor, selected=selected, base=base)
        key = (None if identity is None else (
            identity, account, source, speed, pricing, project_key, model,
            limit, cursor, selected))
        body = _browse_reuse_get(key)
        if body is None:
            body = disp.neutral_browse(
                conn, source=source, effective_speed=speed,
                project_key=project_key, model=model, limit=limit,
                cursor=cursor, selected=selected)
            _browse_reuse_put(key, body)
        return body

    ok, body = handler._run_conversation_query(
        _browse, "/api/conversations",
        cache_free=_browse_reads_no_cache if source == "claude" else None,
        admit=("list", source))
    if not ok:
        return
    handler._respond_json(200, body)


def _handle_qualified_facets(handler, qs_raw, source):
    """``GET /api/conversations/facets?source=…`` (§2.2). Accepts ``source`` only;
    serves the status-tagged facets-only envelope (pending → empty facet lists)."""
    parsed = _validate_qualified_params(handler, qs_raw, _QUALIFIED_FACETS_ACCEPTED)
    if parsed is None:
        return
    speed = _resolve_effective_speed()
    disp = _conversation_dispatch()
    ok, body = handler._run_conversation_query(
        lambda conn: disp.neutral_facets(
            conn, source=source, effective_speed=speed),
        "/api/conversations/facets",
        cache_free=_browse_reads_no_cache if source == "claude" else None)
    if not ok:
        return
    facets = (body or {}).get("facets") or {"projects": [], "models": []}
    # #717: the SECOND reshaping site. This rebuilds the response from two
    # named keys, so an unknown key added upstream reaches no client unless it
    # is carried here too.
    payload = {"status": (body or {}).get("status"), "facets": facets}
    if (body or {}).get("filter_degraded"):
        payload["filter_degraded"] = True
    handler._respond_json(200, payload)


def _handle_qualified_search(handler, qs_raw, source):
    """``GET /api/conversation/search?source=…`` (§2.2). Strict whitelist; the
    search ``cursor`` must decode as base64url (else 400); the neutral search
    envelope (with the codec'd ``page.cursor``) is served verbatim."""
    parsed = _validate_qualified_params(handler, qs_raw, _QUALIFIED_SEARCH_ACCEPTED)
    if parsed is None:
        return
    query = (parsed.get("q", [""])[0] or "")
    kind = (parsed.get("kind", ["all"])[0] or "all")
    if kind not in _CONV_SEARCH_KINDS:
        handler._respond_json(400, {"error": f"unknown kind: {kind}"})
        return
    ok, limit = _parse_qualified_limit(handler, parsed)
    if not ok:
        return
    cursor = (parsed.get("cursor", [None])[0] or None)
    disp = _conversation_dispatch()
    if cursor is not None:
        try:
            disp.decode_search_cursor(cursor)
        except disp.InvalidSearchCursor:
            handler._respond_json(400, {"error": "invalid cursor"})
            return
    speed = _resolve_effective_speed()
    ok, body = handler._run_conversation_query(
        lambda conn: disp.neutral_search(
            conn, query, source=source, kind=kind,
            effective_speed=speed, limit=limit, cursor=cursor),
        "/api/conversation/search")
    if not ok:
        return
    handler._respond_json(200, body)


def _parse_search_kind_impl(handler, q, valid=_CONV_SEARCH_KINDS):
    """Read + validate the ``kind`` facet for a conversation route (#177 S6 /
    #217 S2). Returns the kind on success, or ``None`` after having ALREADY
    sent a 400 — callers just ``return`` on ``None``.

    ``valid`` is the per-route kind set (P1-1 split): the cross-session search
    route passes ``_CONV_SEARCH_KINDS`` (includes ``title``), the
    in-conversation ``/find`` route passes ``_CONV_FIND_KINDS`` (excludes
    ``title``/``files``), so ``/find?kind=title`` is a 400 here — never a 500
    KeyError downstream in ``find_in_conversation``. Kept in lockstep with the
    kernel's ``_SEARCH_KINDS`` / ``_FIND_KINDS`` (the kernel module is
    resolved lazily per-request, so the handler keeps literal tuples rather
    than reaching across that import edge for a nit)."""
    kind = _qs_str(q, "kind", "all")
    if kind not in valid:
        handler._respond_json(400, {"error": f"unknown kind: {kind}"})
        return None
    return kind

#: The empty-but-valid body each named read route serves alongside the typed
#: degraded marker. Keyed on the caller's own log label, so no call site
#: changes and a route with no entry still gets the marker.
_CONVERSATION_DEGRADED_SHAPES = {
    "/api/conversations": {"conversations": [], "total": 0},
    "/api/conversations/facets": {"projects": [], "models": []},
    "/api/conversation/search": {"results": [], "total": 0},
    "/api/conversation/find": {"matches": [], "total": 0},
    "/api/conversation/prompts": {"prompts": [], "total": 0},
    "/api/conversation": {},
    "/api/conversation/outline": {},
    "/api/conversation/payload": {},
    "/api/conversation/media": {},
    "/api/conversation/export": {},
    # The live-tail preflight answers before any SSE byte is committed, so its
    # refusal is plain JSON like every other route's. An empty shape is right
    # here: the client's own backstop tick is what recovers, and there is no
    # partial stream to render.
    "/api/conversation/events": {},
}


def _conversation_degraded_body(log_label, reason):
    """One typed degraded envelope for a read route that could not be admitted.

    HTTP 200, because the condition is transient and expected: maintenance is
    running, or a writer has not yet advanced the schema. It carries the
    route's own empty shape so a client that ignores the marker renders an
    empty surface rather than failing to parse, and it names no SQLite text, no
    SQL and no filesystem path — the privacy posture the 500 envelope already
    held.
    """
    body = dict(_CONVERSATION_DEGRADED_SHAPES.get(log_label, {}))
    body["status"] = "degraded"
    body["degraded_reason"] = reason
    return body


def _store_access():
    """The store-authority services module (#787 / #861), resolved at call
    time like every other sibling this module reaches."""
    import _cctally_store_access
    return _cctally_store_access


#: Refusals an owner can resolve (create, migrate, bridge, recover, harden), so
#: a reader that meets one tells the owner (spec 5.5, 5.8). Contention is not
#: owner work: maintenance ends by itself and a busy store by its writer.
_OWNER_RESOLVES_EXCEPT = frozenset({"maintenance", "busy"})


def _browse_reads_no_cache(conn):
    """Whether this conversations-only connection can answer the Claude browse
    list and its facets exactly as `main` did with cache.db attached (round 7,
    spec 5.11 / 5.12 N2).

    It can when the browse rollup is authoritative: the rows, costs, titles
    and facets then come from conversations.db alone. A pending backfill puts
    the list on the live branch, which prices each session from cache.db's
    `session_entries`, and an empty transcript table may be a legacy bridge
    still owed from cache.db, which only the attached store can tell; both
    keep the cache refusal."""
    import _lib_conversation_query as lcq
    if conn.execute(
            "SELECT 1 FROM main.conversation_messages LIMIT 1").fetchone() is None:
        return False
    return lcq._rollup_authoritative(conn)


def _open_conversation_session(account=None):
    """One conversations read unit: a ``query(interactive)`` session with the
    accounting store attached read-only and, for a qualified request, the
    account TEMP scope built inside the session (spec 5.8, 5.13).

    Returns ``(session, stack)``; closing ``stack`` ends the session (rollback,
    TEMP scope dropped, resolver caches evicted, detach, close). It never
    creates, migrates or bridges a store, and it never waits behind
    maintenance: admission is the interactive policy's (spec 5.3). A refusal
    the owner resolves is handed to it (``notify_owner``) and raised as the
    typed ``StoreUnavailable``, which `_conversation_transport_for` maps.
    """
    return _enter_conversation_session(_store_access(), ("cache",), account)


def _open_cache_free_session(refusal, account, cache_free):
    """Round 7 (spec 5.11, 5.12 N2): the read unit for a route `main` answered
    from conversations.db alone, once `_open_conversation_session` refused
    the attached cache for maintenance (a live repair, or its maintenance
    lock held).

    ``cache_free`` is the route's predicate. Without it, for a request that
    names an account (whose scope is built from cache.db, so it fails
    closed), or for any other refusal, ``refusal`` stands. Otherwise the unit
    is opened again on conversations.db with nothing attached, so no
    connection reaches cache.db while its repair holds the marker, and the
    route is served only when the predicate holds on that connection.

    The predicate and the route's kernel run inside the session's one
    deferred read transaction, so they read one snapshot: a backfill flag a
    writer sets between them is invisible to the kernel, which therefore
    never takes the live branch (`session_entries`) on this cache-free
    connection. Do not end the unit between them.
    """
    if not (cache_free is not None and account is None
            and isinstance(refusal, _cctally_core.StoreUnavailable)
            and refusal.store == "cache" and refusal.reason == "maintenance"):
        raise refusal
    session, stack = _enter_conversation_session(_store_access(), (), None)
    try:
        served = cache_free(session.conn)
    except BaseException:
        stack.close()
        raise
    if not served:
        stack.close()
        raise refusal
    return session, stack


def _enter_conversation_session(access, attach, account):
    """`_open_conversation_session`'s one session entry, with its owner
    notification on a refusal the owner resolves."""
    stack = contextlib.ExitStack()
    try:
        session = stack.enter_context(access.QueryService.session(
            "conversations", attach=attach, account=account,
            policy="interactive"))
    except BaseException as exc:
        stack.close()
        if (isinstance(exc, _cctally_core.StoreUnavailable)
                and exc.reason not in _OWNER_RESOLVES_EXCEPT):
            # The session already told the owner about a readiness state it
            # read; a refusal raised before any read (an absent store or
            # lock, a pending recovery, a data directory that is not private)
            # is told here. Notifications coalesce.
            _cctally_core.notify_owner(exc.store, _cctally_core.Readiness(
                exc.store, False, exc.reason, frozenset()))
        raise
    return session, stack


#: The one 500 envelope a conversation reader serves for a store it cannot
#: read for a reason other than a typed state (corruption, an I/O error).
_CONVERSATION_STORE_500 = {
    "error": "transcript store unavailable; run cctally doctor for details",
}


def _conversation_transport_for(exc, *, no_sync):
    """``(HTTP status, body)`` for a conversation reader's store refusal
    (spec 5.5 translation boundary, 5.8 table).

    The one mapping every conversation reader family uses: browse, detail,
    search, the outline producer and both live-tail preflights. Typed states
    are a 200 degraded marker with an existing client reason (Q-W1: no SQLite
    text, path or internal reason reaches the body); a pending legacy bridge
    is maintenance while an owner that may run it is present, and its own
    reason under ``--no-sync``, where only ``cache-sync`` can finish it.
    Corruption and every untyped error keep the existing 500 envelope.
    """
    reason = (exc.reason if isinstance(exc, _cctally_core.StoreUnavailable)
              else None)
    if reason is None or reason == "corrupt":
        return 500, dict(_CONVERSATION_STORE_500)
    if reason in ("maintenance", "busy"):
        wire = "maintenance"
    elif reason == "legacy_bridge_pending":
        wire = "legacy_bridge_pending" if no_sync else "maintenance"
    elif reason in ("schema_behind", "schema_ahead"):
        wire = reason
    else:   # absent, recovery_pending, unavailable
        wire = "unavailable"
    return 200, {"status": "degraded", "degraded_reason": wire}


def _respond_conversation_refusal(handler, exc, log_label):
    """Answer a store refusal through `_conversation_transport_for`, with the
    route's own degraded shape. The specific reason goes only to the log."""
    status, body = _conversation_transport_for(
        exc, no_sync=bool(getattr(handler, "no_sync", False)))
    if status == 200:
        handler.log_error("%s transcript store degraded: %s", log_label,
                          getattr(exc, "reason", "unavailable"))
        body = _conversation_degraded_body(log_label, body["degraded_reason"])
    else:
        handler.log_error("%s transcript store open failed: %r", log_label, exc)
    handler._respond_json(status, body)


#: `_run_conversation_query_impl`'s default: the account comes from the
#: request's own query string.
_ACCOUNT_FROM_PATH = object()


def _run_conversation_query_impl(
    handler, kernel_call, log_label, *, cancelled=None,
    account=_ACCOUNT_FROM_PATH, cache_free=None, admit=None,
):
    """Run ``kernel_call(conn)`` inside one conversations query session.

    Collapses the open-store → try/except/finally → 500 scaffold to one site.
    Returns ``(ok, body)``: ``ok=False`` means a response has ALREADY been
    sent and the caller must just ``return``; ``ok=True`` carries the kernel
    result (which may itself be ``None`` — the reader's 404 sentinel — so the
    explicit flag, not ``body is None``, signals failure).

    The account (``?account=``, or ``account`` for a caller whose request is
    not the one that named it) is validated before any lock, attach or
    sidecar (spec 5.8), and scoped inside the session. A store refusal is
    answered through `_conversation_transport_for`; a kernel exception is
    logged as ``<log_label> failed: %r`` and returned as a ``{type}: {msg}``
    500. ``cache_free`` is `_open_cache_free_session`'s predicate for a route
    `main` answered from conversations.db alone (round 7).

    ``admit`` is ``(operation, mode)`` for a route the CPU arbiter admits
    (#862 Task B, Codex Q2: browse, detail, direct outline and the
    progressive outline's producer): the admission comes after the account
    is validated and before the session opens, so it never waits inside a
    store session, and the session itself is a store scope. The response is
    unchanged; only when the work runs is.
    """
    if account is _ACCOUNT_FROM_PATH:
        import urllib.parse as _u
        account_vals = _u.parse_qs(
            handler.path.partition("?")[2], keep_blank_values=True
        ).get("account")
        if account_vals is not None and (
                len(account_vals) != 1 or not account_vals[0]):
            handler._respond_json(400, {"error": "invalid account"})
            return False, None
        account = account_vals[0] if account_vals else None
    with (_lib_cpu_pacer.admit(*admit) if admit is not None
          else contextlib.nullcontext()):
        with _lib_cpu_pacer.store_scope():
            return _run_admitted_conversation_query(
                handler, kernel_call, log_label, cancelled=cancelled,
                account=account, cache_free=cache_free)


def _run_admitted_conversation_query(
    handler, kernel_call, log_label, *, cancelled, account, cache_free,
):
    """`_run_conversation_query_impl`'s session and kernel, once admitted."""
    try:
        try:
            session, stack = _open_conversation_session(account)
        except _cctally_core.StoreUnavailable as exc:
            if cache_free is None:
                raise
            session, stack = _open_cache_free_session(exc, account, cache_free)
    except (sqlite3.DatabaseError, OSError) as exc:
        _respond_conversation_refusal(handler, exc, log_label)
        return False, None
    except ValueError as exc:
        handler.log_error("%s failed: %r", log_label, exc)
        handler._respond_json(500, {"error": f"{type(exc).__name__}: {exc}"})
        return False, None
    conn = session.conn
    try:
        if cancelled is not None:
            conn.set_progress_handler(lambda: 1 if cancelled() else 0, 1000)
            if cancelled():
                return None, None
        body = kernel_call(conn)
        if cancelled is not None and cancelled():
            return None, None
    except Exception as exc:  # noqa: BLE001
        if cancelled is not None and cancelled():
            return None, None
        handler.log_error("%s failed: %r", log_label, exc)
        handler._respond_json(500, {"error": f"{type(exc).__name__}: {exc}"})
        return False, None
    finally:
        if cancelled is not None:
            try:
                conn.set_progress_handler(None, 0)
            except sqlite3.Error:
                pass
        # The session's teardown evicts the resolver caches (#854 R2), drops
        # the account scope and closes the connection.
        stack.close()
    return True, body

def _parse_conversation_filters_impl(handler, q):
    """Parse the browse-list filter params (spec §2) from a ``parse_qs``
    mapping. On any malformed value this sends a **400** and returns
    ``None`` — the caller just ``return``s (the conversation routes all 400
    on bad input). On success returns a dict of ``list_conversations``
    kwargs: ``date_from``/``date_to`` (UTC-ISO bounds), ``projects``
    (list[str] | None), ``cost_min``/``cost_max`` (float | None),
    ``rebuild_min`` (int | None), ``models`` (list[str] | None — the #278
    Theme C model-family axis). Empty/blank params drop to ``None``.

    Numeric axes validate strictly (a non-numeric cost / non-integer
    rebuild threshold is a hard 400). Date bounds route through the pure
    ``_lib_dashboard_dates.parse_filter_date_range`` helper, which resolves
    naive date-only bounds in ``display.tz`` and raises ``ValueError`` (→
    400) on a malformed date. Projects AND models accept BOTH repeated
    ``?projects=a&projects=b`` and a single comma-joined ``?projects=a,b``.
    """
    def _float(name):
        v = _qs_str(q, name, "")
        if v is None or v == "":
            return None
        try:
            return float(v)
        except ValueError:
            handler._respond_json(400, {"error": f"bad {name}: {v}"})
            raise _BadConversationFilter

    def _int(name):
        v = _qs_str(q, name, "")
        if v is None or v == "":
            return None
        try:
            return int(v)
        except ValueError:
            handler._respond_json(400, {"error": f"bad {name}: {v}"})
            raise _BadConversationFilter

    try:
        cost_min = _float("cost_min")
        cost_max = _float("cost_max")
        rebuild_min = _int("rebuild_min")
    except _BadConversationFilter:
        return None  # 400 already sent

    projects = [p for p in q.get("projects", []) if p] or None
    # Single comma-joined value -> split (the client may send either form).
    if projects and len(projects) == 1 and "," in projects[0]:
        projects = [s for s in projects[0].split(",") if s] or None

    # #278 Theme C: the model-family axis, mirroring projects. Accepts both
    # repeated ?models=opus&models=sonnet and a single comma-joined
    # ?models=opus,sonnet; blank/empty -> None. No numeric validation (enum-ish
    # strings); an unknown/typo'd family is a PRESENT axis that resolves to
    # zero ids in _model_clause -> zero results, never a silent unrestrict.
    models = [m for m in q.get("models", []) if m] or None
    if models and len(models) == 1 and "," in models[0]:
        models = [s for s in models[0].split(",") if s] or None

    date_from = _qs_str(q, "date_from", "") or None
    date_to = _qs_str(q, "date_to", "") or None
    if date_from or date_to:
        from importlib import import_module
        tz = sys.modules["cctally"]._resolve_display_tz_obj(
            sys.modules["cctally"]._apply_display_tz_override(
                sys.modules["cctally"].load_config(), type(handler).display_tz_pref_override
            )
        ).key
        try:
            df, dtt = import_module(
                "_lib_dashboard_dates"
            ).parse_filter_date_range(date_from, date_to, tz_name=tz)
        except ValueError as exc:
            handler._respond_json(400, {"error": str(exc)})
            return None
    else:
        df = dtt = None

    return {
        "date_from": df,
        "date_to": dtt,
        "projects": projects,
        "cost_min": cost_min,
        "cost_max": cost_max,
        "rebuild_min": rebuild_min,
        "models": models,
    }

def _handle_get_conversations_impl(handler) -> None:
    """``GET /api/conversations`` — the browse rail (spec §3.1).

    Gated first (loopback / Host allowlist). ``sort``/``limit``/``offset``
    are read from the query string; the kernel clamps bounds. The browse
    filters (date/project/cost/rebuild — spec §2) are parsed/validated here
    (malformed → 400) and threaded into the kernel. Cache-open failures are
    500s, never 5xx-with-stacktrace.
    """
    if not handler._require_transcripts_allowed():
        return
    import urllib.parse as _u
    qs_raw = handler.path.partition("?")[2]
    parsed_src = _parse_source_param(handler, qs_raw)
    if parsed_src is None:
        return  # a 400 has already been sent
    qualified, source = parsed_src
    if qualified:
        return _handle_qualified_browse(handler, qs_raw, source)
    q = _u.parse_qs(qs_raw)
    sort = _qs_str(q, "sort", "recent")
    limit = _qs_int(q, "limit", 50)
    offset = _qs_int(q, "offset", 0)
    selected = _qs_str(q, "selected", None)
    filters = handler._parse_conversation_filters(q)
    if filters is None:
        return  # a 400 has already been sent
    ok, body = handler._run_conversation_query(
        lambda conn: handler._conversation_query().list_conversations(
            conn, sort=sort, limit=limit, offset=offset, selected=selected,
            **filters),
        "/api/conversations", cache_free=_browse_reads_no_cache,
        admit=("list", "bare"))
    if not ok:
        return
    handler._respond_json(200, body)

def _handle_get_conversations_facets_impl(handler) -> None:
    """``GET /api/conversations/facets`` — distinct project labels + their
    conversation counts AND per-model-family session counts, for the browse
    filter's project + model multi-selects (spec §2 + #278 Theme C). Behind the
    SAME loopback/Host privacy gate as the list route. The projects half is a
    cheap GROUP BY over the ``conversation_sessions`` rollup; the model-family
    half is an index-only scan of ``conversation_messages(model, session_id)``
    via the partial covering index ``idx_conversation_messages_model_session``
    (#301 — a full heap-walk of the whole table before that index). The popover
    loads its options once from here (deriving from a paginated page would be
    incomplete).
    """
    if not handler._require_transcripts_allowed():
        return
    qs_raw = handler.path.partition("?")[2]
    parsed_src = _parse_source_param(handler, qs_raw)
    if parsed_src is None:
        return  # a 400 has already been sent
    qualified, source = parsed_src
    if qualified:
        return _handle_qualified_facets(handler, qs_raw, source)
    ok, body = handler._run_conversation_query(
        lambda conn: handler._conversation_query().list_conversation_facets(conn),
        "/api/conversations/facets", cache_free=_browse_reads_no_cache)
    if not ok:
        return
    handler._respond_json(200, body)

def _handle_get_conversation_detail_impl(handler, path: str) -> None:
    """``GET /api/conversation/<session-id>`` — the reader (spec §3.2).

    The id is percent-decoded so clients that encode reserved chars
    round-trip. Unknown id → 404. ``after``/``before``/``tail``/``limit``
    page the items; ``after``/``before``/``tail`` are mutually exclusive
    (>1 supplied → 400). ``tail=1`` opens at the bottom; ``before=<id>``
    pages backward (#217 S2 / U4).
    """
    if not handler._require_transcripts_allowed():
        return
    import urllib.parse as _u
    # ``path`` is already query-stripped by ``do_GET`` (``self.path.split("?")``),
    # so the cursor params (?after=/?before=/?tail=/?limit=) live ONLY on the
    # raw ``self.path``. Sibling handlers read ``self.path`` directly — the
    # detail route must too, or every request re-serves the head and
    # pagination is dead.
    query_str = handler.path.partition("?")[2]
    session_id = _u.unquote(path[len("/api/conversation/"):])
    if not session_id:
        handler.send_error(404, "conversation not found")
        return
    q = _u.parse_qs(query_str)
    after = _qs_str(q, "after", None)
    before = _qs_str(q, "before", None)
    tail = _qs_str(q, "tail", None) in ("1", "true", "yes")
    limit = _qs_int(q, "limit", 500)
    # Mutual-exclusion 400 (#217 S2 / U4). The kernel ALSO raises ValueError
    # on >1 cursor as its own invariant, but ``_run_conversation_query``
    # collapses every kernel exception to a 500, so the 400 must be decided
    # HERE, before the kernel call — this explicit pre-call check is the
    # authoritative backstop for the handler path.
    if sum(1 for x in (after is not None, before is not None, tail) if x) > 1:
        handler.send_error(400, "after/before/tail are mutually exclusive")
        return
    if session_id.startswith("v1."):
        # Qualified (v1.) → neutral detail envelope (§2.1 / §2.3).
        speed = _resolve_effective_speed()
        disp = _conversation_dispatch()
        _serve_qualified_entity(
            handler,
            lambda conn: disp.neutral_detail(
                conn, session_id, effective_speed=speed,
                after=after, before=before, tail=tail, limit=limit),
            "/api/conversation", admit=("detail", "qualified"))
        return
    ok, body = handler._run_conversation_query(
        lambda conn: handler._conversation_query().get_conversation(
            conn, session_id, after=after, before=before, tail=tail,
            limit=limit),
        "/api/conversation", admit=("detail", "bare"))
    if not ok:
        return
    if body is None:
        handler.send_error(404, "conversation not found")
        return
    handler._respond_json(200, body)

def _send_sse_headers(handler) -> None:
    """The exact SSE header set both the bare and qualified live-tail streams
    commit (kept in one place so bare stream bytes stay byte-identical)."""
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "keep-alive")
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()


def _run_conversation_events_stream(
    handler, reader, *, passive, tail_data, resolve, ingest, cached_sigs,
    discovery_step=None, stat_fn=None, committed_sig=None, admission=None,
) -> None:
    """Shared per-conversation live-tail SSE loop (spec §5.2), driving both the
    bare (``sessionId``) and qualified (``conversationKey``) streams from ONE
    body so their vocabulary — ``event: ready`` once, ``event: tail`` on
    committed growth, ``: keep-alive`` when idle — stays in lockstep and the bare
    stream bytes are byte-identical to today (only ``tail_data`` differs).

    ``resolve()`` → the watched file list; ``ingest(changed)`` → the targeted
    request-writer ingest whose stats carry ``targeted_clean``;
    ``cached_sigs(paths)`` → ``{path: committed cursor}`` (the per-path
    committed-cursor baseline, so growth during an ingest is re-detected next
    cycle); ``discovery_step(files, seen) → (files, emitted)`` is the
    ~10-cycle Codex child-discovery frontier (``None`` for Claude — a bare or
    qualified-Claude stream never runs it).

    #787 / #861 spec 5.9: the stream's reads go through ``reader``, a
    `_LiveTailReader` whose read unit is one ``query(interactive)`` session.
    The unit is closed before every sleep and around every ingest, so no
    session spans an ingest or a sleep (AD21), and the ingest phase (the
    request-writer entries, at the stream's ceiling) runs only on growth and
    never under ``--no-sync``. A read unit the store refuses mid-stream skips
    that cycle: the growth stays unacknowledged in ``seen`` and is retried.

    ``stat_fn`` / ``committed_sig`` are the provider's observation seam
    (#968 spec 5.9): Codex passes ``_codex_watch_probes`` so both poll sites
    compare one container-aware signature shape; ``None`` keeps the kernel's
    literal-path size probe and the committed-cursor lookup through
    ``cached_sigs`` (Claude, unchanged).

    #862 Task B (Codex Q2): ``admission`` (the provider) admits each
    changed-file operation through the CPU arbiter, once across its targeted
    accounting and transcript phases: the connect-time growth and each
    cycle's growth (`_live_tail_admission`; newly discovered children are
    admitted inside the discovery step). The read unit is closed before the
    wait and the growth is probed again after it, so what the wait let grow
    is ingested in the same operation; the ingest, its ordering, the
    committed-cursor advance and the retry on a refusal are the watch
    kernel's, unchanged. Polls, the debounce, keep-alives and every socket
    write stay outside the admission. ``None`` (the passive stream) admits
    nothing.
    """
    import time as _time
    watch = sys.modules["cctally"]._load_sibling("_lib_conversation_watch")
    probe = stat_fn or watch.file_sig
    committed = committed_sig or (lambda p: cached_sigs([p]).get(p))
    release = lambda: _end_unit(reader)  # noqa: E731
    tail_frame = (
        "event: tail\ndata: " + encode_dashboard_json(tail_data) + "\n\n"
    ).encode("utf-8")

    if passive:
        # Frozen-data contract: no ingest, no emit, no read. Keep-alive only.
        release()
        while True:
            if _request_peer_gone(
                    handler, timeout=_LIVE_TAIL_KEEPALIVE):
                return
            handler.wfile.write(b": keep-alive\n\n")
            handler.wfile.flush()

    # #278 Theme B: signal that this connection is ACTIVELY live-tailing (not
    # degraded to keep-alive). The client sets `live` only on this 'ready'.
    handler.wfile.write(b"event: ready\ndata: {}\n\n")
    handler.wfile.flush()

    files = resolve()
    # Best-effort connect ingest for immediacy, of the growth the cache has
    # not committed yet (the request-writer phase runs only on growth), then
    # baseline `seen` from the cache's own committed cursor so any pre-connect
    # growth the connect-ingest declined is still caught on cycle 1.
    try:
        if files:
            pending = watch.changed_paths(files, cached_sigs(files), probe)
            if pending:
                release()   # no read unit spans the admission's wait
                with _live_tail_admission(admission, "connect"):
                    pending = watch.changed_paths(
                        files, cached_sigs(files), probe)
                    if pending:
                        ingest(pending)
    except sqlite3.DatabaseError:
        pass
    seen = cached_sigs(files)
    release()

    # #630 S2: `ready` above means "this connection is live-tailing"; it fires
    # BEFORE resolve() and ingest(), so it does not mean a baseline exists,
    # which is why six tests used to sleep a second here. This frame means the
    # baseline IS established, so any subsequent growth will be caught. #1154:
    # the browser now listens for it as every connection's catch-up boundary
    # (dashboard/web/src/hooks/useConversationLiveTail.ts bumps its growth
    # nonce on it): a message the connect ingest above committed emits no
    # `tail`, so the client's read after this frame is what delivers it, on a
    # first connect and on every native reconnect. Neither this frame nor
    # `ready` may move or be deleted. Contract: docs/dashboard-gotchas.md.
    handler.wfile.write(b"event: baselined\ndata: {}\n\n")
    handler.wfile.flush()

    idle = 0.0
    cycles = 0
    while True:
        release()   # no read unit spans the sleep (spec 5.9, AD21)
        # #862 I8d: the long-lived stream's CPU, per cycle (debug counter).
        checkpoint = getattr(handler, "_request_cpu_checkpoint", None)
        if callable(checkpoint):
            checkpoint()
        if _request_peer_gone(handler, timeout=_LIVE_TAIL_POLL_INTERVAL):
            return
        cycles += 1
        try:
            changed = watch.changed_paths(files, seen, probe)
            if changed:
                _time.sleep(_LIVE_TAIL_DEBOUNCE)
                observation = None

                def poll_ingest(changed):
                    nonlocal observation
                    observation = ingest(changed)
                    return observation

                release()   # no read unit spans the admission's wait
                # The watch step probes the growth again once admitted.
                with _live_tail_admission(admission, "cycle"):
                    new_seen, emitted = watch.watch_step(
                        files, seen, stat_fn=probe, ingest_fn=poll_ingest,
                        committed_sig_fn=committed)
                if isinstance(observation, _CodexWatchIngest):
                    # A held container was observed, not successfully
                    # ingested. Keep that distinction out of the generic watch
                    # kernel and out of every durable cursor/certification
                    # decision.
                    new_seen = dict(new_seen)
                    new_seen.update(observation.acknowledged)
                    emitted = emitted or observation.observation_visible
                seen = new_seen
                if emitted:
                    handler.wfile.write(tail_frame)
                    handler.wfile.flush()
                    idle = 0.0
                    # A brand-new child file's FIRST content was just ingested,
                    # so the conversation's source-path set may have grown.
                    # Re-resolve now (vs waiting up to
                    # _LIVE_TAIL_FILE_RESET_EVERY cycles) so the new thread
                    # live-tails promptly. A new path seeds seen=None (cur
                    # lacks a row) → changed_paths flags it next cycle → it
                    # emits.
                    new_files = resolve()
                    if set(new_files) != set(files):
                        files = new_files
                        cur = cached_sigs(files)
                        for p in files:
                            seen.setdefault(p, cur.get(p))
                    continue
            idle += _LIVE_TAIL_POLL_INTERVAL
            if idle >= _LIVE_TAIL_KEEPALIVE:
                handler.wfile.write(b": keep-alive\n\n")
                handler.wfile.flush()
                idle = 0.0
            if cycles % _LIVE_TAIL_FILE_RESET_EVERY == 0:
                # Layer 1 (both providers): DB re-resolve so a child ingested
                # by ANY other writer joins the watch immediately.
                files = resolve()
                seen = {p: s for p, s in seen.items() if p in set(files)}
                # Layer 2 (Codex only): bounded filesystem child discovery for
                # brand-new files no table yet knows (§5.4). A widened file
                # set emits a `tail` — the client refetches detail, whose
                # children list surfaces the new child (no new frame type).
                if discovery_step is not None:
                    files, disc_emitted = discovery_step(files, seen)
                    if disc_emitted:
                        handler.wfile.write(tail_frame)
                        handler.wfile.flush()
                        idle = 0.0
        except _cctally_core.StoreUnavailable:
            # A read unit was refused (maintenance began, a writer holds the
            # store): skip this cycle. The session told the owner.
            continue


def _live_tail_admission(provider, phase):
    """One live-tail operation's CPU admission (#862 Task B, Codex Q2), or
    nothing for a stream that ingests nothing. Sized by the thread CPU this
    provider's operations of the same phase last used."""
    if provider is None:
        return contextlib.nullcontext()
    return _lib_cpu_pacer.admit("live-tail", f"{provider}:{phase}")


class _LiveTailReader:
    """The live-tail stream's reads, one ``query(interactive)`` session per
    read unit (#787 / #861 spec 5.9, AD21).

    ``conn`` opens the unit's session on first use (conversations with the
    accounting store attached read-only, the account TEMP scope and resolver
    state rebuilt) and ``end_unit()`` closes it; the stream ends the unit
    before every sleep and around every ingest, so each cycle reads a fresh
    snapshot of what the writer phase committed. ``execute`` reads through
    the open unit, for the stream's own cursor helpers. The connection is
    the session's, so it can never write a store (the query authorizer)."""

    def __init__(self, account_key=None):
        self._account = account_key
        self._session = None
        self._stack = None

    @property
    def conn(self):
        if self._session is None:
            self._session, self._stack = _open_conversation_session(
                self._account)
        return self._session.conn

    def execute(self, sql, parameters=()):
        return self.conn.execute(sql, parameters)

    def end_unit(self) -> None:
        stack, self._session, self._stack = self._stack, None, None
        if stack is not None:
            stack.close()

    close = end_unit


def _read_conn(source):
    """The connection to read through: the open unit of a `_LiveTailReader`,
    or ``source`` itself when a caller hands a plain connection."""
    return source.conn if isinstance(source, _LiveTailReader) else source


def _end_unit(source) -> None:
    if isinstance(source, _LiveTailReader):
        source.end_unit()


def _live_tail_phase(reader, ingest):
    """Run ``ingest`` as the cycle's writer phase: no read unit is open
    around it, so the phases never overlap (spec 5.9)."""
    def phased(changed):
        _end_unit(reader)
        try:
            return ingest(changed)
        finally:
            _end_unit(reader)
    return phased


class _PendingIngest:
    """The stats of a request the writer phase did not run (spec 5.9
    "pending"): nothing was ingested, so the watch keeps the growth
    unacknowledged and retries it next cycle."""

    targeted_clean = False
    targeted_visible = False

    def __init__(self, pending):
        self.pending = frozenset(pending)


def _request_writer(store):
    """A `WriterService.request_writer` connection (the stream's seam)."""
    return _store_access().WriterService.request_writer(store)


def _live_tail_request(store, entry, paths):
    """One request-writer ingest (spec 5.9): ``entry(writer, paths)`` — one
    of the restricted ``sync_*_request`` entries — on a request-writer
    connection, at the stream's ``request_writer`` ceiling.

    Returns the entry's ingest stats, or a `_PendingIngest` when it ran
    nothing. A refusal is pending, never a recovery: there is no recovery
    wrapper, a typed store refusal the owner resolves is handed to it, and the
    stream retries the growth next cycle. Owner work the entry meets (an
    invalid quota index, a pending replay or contract, a drain) is returned by
    the entry as pending and handed to the owner there."""
    try:
        with _cctally_core.operation_boundary("live-tail-ingest"):
            with _request_writer(store) as writer:
                result = entry(writer, set(paths))
    except sqlite3.DatabaseError as exc:
        reason = getattr(exc, "reason", None)
        if (isinstance(exc, _cctally_core.StoreUnavailable)
                and reason not in _OWNER_RESOLVES_EXCEPT):
            _cctally_core.notify_owner(exc.store, _cctally_core.Readiness(
                exc.store, False, reason, frozenset()))
        return _PendingIngest({reason or "database_error"})
    stats = getattr(result, "stats", None)
    return stats if stats is not None else _PendingIngest(result.pending)


def _passive_live_tail_for(handler, exc, tail_data) -> bool:
    """B6 (#787 / #861 revision 32): a live-tail whose store refusal maps to
    the conversation 500 envelope (corruption, an untyped open failure)
    answers as `main` did, with a passive keep-alive stream instead: no
    `ready`, no read and no ingest, the client's backstop tick still
    surfacing turns. Returns whether it answered; other typed refusals keep
    their degraded envelope."""
    status, _body = _conversation_transport_for(
        exc, no_sync=bool(getattr(handler, "no_sync", False)))
    # Round 7: so does an attached cache.db under maintenance (a live
    # repair, or its maintenance lock held). `main`'s live-tail opened the
    # full writer, whose cache open refused before connecting, and streamed
    # passively; no connection reaches cache.db here either (5.12, N2).
    cache_maintenance = (isinstance(exc, _cctally_core.StoreUnavailable)
                         and exc.store == "cache"
                         and exc.reason == "maintenance")
    if status != 500 and not cache_maintenance:
        return False
    handler.log_error("/api/conversation/events transcript store open "
                      "failed: %r; passive stream", exc)
    _send_sse_headers(handler)
    try:
        _run_conversation_events_stream(
            handler, None, passive=True, tail_data=tail_data,
            resolve=lambda: [], ingest=lambda changed: None,
            cached_sigs=lambda paths: {})
    except (BrokenPipeError, ConnectionResetError,
            ConnectionAbortedError, socket.timeout):
        pass
    except Exception as exc2:  # noqa: BLE001
        handler.log_error("api/conversation/events stream failed: %r", exc2)
    return True


def _bare_conversation_events(
    handler, session_id: str, account_key: str | None = None,
) -> None:
    """Bare legacy Claude live-tail — today's ``sessionId``-framed behavior
    (spec §5.2 reserves this for bare streams)."""
    cq = handler._conversation_query()
    passive = bool(type(handler).no_sync)
    reader = _LiveTailReader(account_key)
    try:
        reader.conn
        if account_key is not None and reader.execute(
            "SELECT 1 FROM conversation_messages WHERE session_id=? LIMIT 1",
            (session_id,),
        ).fetchone() is None:
            reader.close()
            handler._respond_json(404, {"error": "conversation not found"})
            return
    except (sqlite3.DatabaseError, OSError, ValueError) as exc:
        # Answered BEFORE any SSE byte, through the one conversation transport
        # mapping every reader route uses (spec 5.8), except that an
        # unscoped stream over an unreadable store keeps `main`'s passive
        # keep-alive stream (B6); a stream scoped to an account fails closed.
        reader.close()
        if account_key is None and _passive_live_tail_for(
                handler, exc, {"sessionId": session_id}):
            return
        _respond_conversation_refusal(
            handler, exc, "/api/conversation/events")
        return
    reader.end_unit()
    _send_sse_headers(handler)

    def _resolve():
        return cq.session_source_paths(reader.conn, session_id)

    def _ingest(changed):
        _advance_live_tail_accounting(
            handler, changed, sync_cache_request, "claude")
        if account_key is None:
            return _live_tail_request(
                "conversations", sync_claude_conversations_request, changed)
        before = reader.execute(
            "SELECT COUNT(*),MAX(id) FROM conversation_messages "
            "WHERE session_id=?",
            (session_id,),
        ).fetchone()
        reader.end_unit()
        stats = _live_tail_request(
            "conversations", sync_claude_conversations_request, changed)
        after = reader.execute(
            "SELECT COUNT(*),MAX(id) FROM conversation_messages "
            "WHERE session_id=?",
            (session_id,),
        ).fetchone()
        stats.targeted_visible = after != before
        return stats

    try:
        _run_conversation_events_stream(
            handler, reader, passive=passive,
            tail_data={"sessionId": session_id},
            resolve=_resolve, ingest=_live_tail_phase(reader, _ingest),
            cached_sigs=lambda paths: _cached_file_sigs(reader, paths),
            admission="claude")
    except (BrokenPipeError, ConnectionResetError,
            ConnectionAbortedError, socket.timeout):
        # #279 S1 F3: a stalled send past the handler timeout raises
        # socket.timeout — treat as a client disconnect, not an error.
        pass
    except Exception as exc:  # noqa: BLE001
        # #279 S5 F6.2 (spec §8): headers are already committed, so route the
        # operator signal through the _lib_log chokepoint + a clean close.
        handler.log_error("api/conversation/events stream failed: %r", exc)
    finally:
        reader.close()


def _make_codex_discovery_step(handler, reader, conversation_key, cq_codex):
    """Build the ~10-cycle Codex child-discovery frontier step (spec §5.4), or
    ``None`` when the conversation's own root is not currently configured (the
    frontier is then skipped — the DB re-resolve of layer 1 still runs). The
    frontier is constructed ONCE per SSE connection so its directory index,
    pending-candidate set, and rotation cursors accumulate across cycles.

    #787 / #861 spec 5.9: discovery's ingest is the cycle's writer phase. It
    used to run the transcript ingest on the stream's READ connection, which
    is why that connection could not be read-only: on a read-only reader every
    write failed (``files_failed``), the child was never classified and never
    joined the watch. It now runs through the request entries on a request
    writer, with no read unit open around it."""
    locations = _codex_walk_root_for_conversation(
        _read_conn(reader), conversation_key)
    if locations is None:
        return None
    fw = sys.modules["cctally"]._load_sibling("_lib_codex_conversation_watch")
    frontier = fw.CodexChildFrontier(
        str(locations.walk_root), archive_root=locations.archive_root)

    def _discovery(files, seen):
        # Diff brand-new *.jsonl against every tracked Codex file; the same
        # {path: size} feeds both the frontier's known-set and its committed-size
        # growth baseline (a plain SELECT — no lock across the sleep).
        known = _codex_all_committed_sizes(reader)
        to_ingest = frontier.cycle(
            known_paths=set(known.keys()), committed_sizes=known)
        if not to_ingest:
            return files, False
        _end_unit(reader)
        try:
            # A newly discovered child has no compact thread row yet. Advance
            # the independent core cursor first so transcript normalization can
            # link the child through the read-only attached cache, then commit
            # the transcript cursor. Neither lock is held across the other.
            # #862 Task B: both phases are one admitted operation.
            with _live_tail_admission("codex", "discovery"):
                core_stats = _advance_live_tail_accounting(
                    handler, to_ingest, sync_codex_cache_request, "codex")
                if not getattr(core_stats, "targeted_clean", False):
                    return files, False
                transcript_stats = _live_tail_request(
                    "conversations", sync_codex_conversations_request,
                    to_ingest)
                if not transcript_stats.targeted_clean:
                    return files, False
        except sqlite3.DatabaseError:
            return files, False
        # Reap the now-classified candidates (child → already widened; non-child
        # → done). Unclassified ones stay pending and are retried next cycle.
        frontier.reap(_codex_classified_paths(reader, to_ingest))
        new_files = cq_codex.codex_conversation_source_paths(
            _read_conn(reader), conversation_key)
        if set(new_files) == set(files):
            return files, False
        cur = _codex_cached_file_sigs(reader, new_files)
        for p in new_files:
            seen.setdefault(p, cur.get(p))
        return new_files, True

    return _discovery


def _qualified_conversation_events(
    handler, key: str, account_key: str | None = None,
) -> None:
    """Qualified (``v1.``) live-tail (spec §5.2): a neutral preflight — resolve →
    normalization authority (Codex) → existence — answered as plain JSON per
    §2.3 BEFORE any SSE bytes; only on ``ok`` are SSE headers committed and the
    ``conversationKey``-framed stream entered. A qualified Claude key reuses the
    existing Claude ingestion/watch mechanics internally; a Codex key uses
    targeted ingest + the directory-frontier child discovery."""
    disp = _conversation_dispatch_impl()
    reader = _LiveTailReader(account_key)
    try:
        conn = reader.conn
    except (sqlite3.DatabaseError, OSError, ValueError) as exc:
        # The preflight has committed no SSE bytes yet, so a store refusal is
        # answered through the one conversation transport mapping (spec 5.8):
        # a passive stream here would look to the client like a conversation
        # with no turns rather than a store that is busy. An unscoped stream
        # over a store it cannot read at all keeps `main`'s passive
        # keep-alive stream (B6); a stream scoped to an account fails closed,
        # as the bare route does.
        reader.close()
        if account_key is None and _passive_live_tail_for(
                handler, exc, {"conversationKey": key}):
            return
        _respond_conversation_refusal(
            handler, exc, "/api/conversation/events")
        return

    try:
        preflight = disp.neutral_events_preflight(conn, key)
    except Exception as exc:  # noqa: BLE001
        # A preflight failure is a pre-headers error, so a JSON 500 is still
        # possible (unlike a mid-stream failure).
        handler.log_error("api/conversation/events preflight failed: %r", exc)
        handler._respond_json(500, {"error": "internal error"})
        reader.close()
        return
    status = preflight.get("status")
    if status == "normalization_pending":
        # A legitimate empty state (migration 025 not yet stamped) — 200 JSON
        # envelope, never a 200-SSE stream with nothing to say (§2.3).
        handler._respond_json(200, preflight)
        reader.close()
        return
    if status != "ok":
        # not_found (unresolvable ref or no rows) → 404 JSON (§2.3).
        handler._respond_json(404, preflight)
        reader.close()
        return
    source = preflight["source"]
    native = preflight["native_key"]
    reader.end_unit()

    # ok → commit SSE headers and enter the qualified watch loop.
    _send_sse_headers(handler)
    passive = bool(type(handler).no_sync)
    try:
        if source == "codex":
            cq_codex = _conversation_query_impl_codex()

            def _resolve():
                return cq_codex.codex_conversation_source_paths(
                    reader.conn, key)

            def _ingest(changed):
                if account_key is None:
                    _advance_live_tail_accounting(
                        handler, changed, sync_codex_cache_request, "codex")
                    return _live_tail_request(
                        "conversations", sync_codex_conversations_request,
                        changed)
                before = reader.execute(
                    "SELECT COUNT(*),MAX(id) FROM codex_conversation_messages "
                    "WHERE conversation_key=?",
                    (key,),
                ).fetchone()
                reader.end_unit()
                # The accounting cache owns the durable physical account-range
                # decision. Advance it first so transcript ingest never treats
                # the previous range as open-ended across an account switch.
                accounting_stats = _advance_live_tail_accounting(
                    handler, changed, sync_codex_cache_request, "codex")
                if not getattr(accounting_stats, "targeted_clean", False):
                    return _CodexWatchIngest(
                        accounting_stats or _PendingIngest(()),
                        accounting_blocked=True)
                stats = _live_tail_request(
                    "conversations", sync_codex_conversations_request, changed)
                after = reader.execute(
                    "SELECT COUNT(*),MAX(id) FROM codex_conversation_messages "
                    "WHERE conversation_key=?",
                    (key,),
                ).fetchone()
                stats.targeted_visible = after != before
                return stats

            cached = lambda paths: _codex_cached_file_sigs(reader, paths)
            stat_fn, committed_sig, settle_ingest = _codex_watch_probes(reader)
            _ingest = settle_ingest(_live_tail_phase(reader, _ingest))
            discovery = (
                None if account_key is not None or passive
                else _make_codex_discovery_step(handler, reader, key, cq_codex)
            )
        else:  # claude — reuse the Claude mechanics, speak qualified frames.
            cq = handler._conversation_query()

            def _resolve():
                return cq.session_source_paths(reader.conn, native)

            def _ingest(changed):
                _advance_live_tail_accounting(
                    handler, changed, sync_cache_request, "claude")
                if account_key is None:
                    return _live_tail_request(
                        "conversations", sync_claude_conversations_request,
                        changed)
                before = reader.execute(
                    "SELECT COUNT(*),MAX(id) FROM conversation_messages "
                    "WHERE session_id=?",
                    (native,),
                ).fetchone()
                reader.end_unit()
                stats = _live_tail_request(
                    "conversations", sync_claude_conversations_request, changed)
                after = reader.execute(
                    "SELECT COUNT(*),MAX(id) FROM conversation_messages "
                    "WHERE session_id=?",
                    (native,),
                ).fetchone()
                stats.targeted_visible = after != before
                return stats

            cached = lambda paths: _cached_file_sigs(reader, paths)
            _ingest = _live_tail_phase(reader, _ingest)
            stat_fn = committed_sig = None
            discovery = None

        _run_conversation_events_stream(
            handler, reader, passive=passive,
            tail_data={"conversationKey": key},
            resolve=_resolve, ingest=_ingest, cached_sigs=cached,
            discovery_step=discovery, stat_fn=stat_fn,
            committed_sig=committed_sig, admission=source)
    except (BrokenPipeError, ConnectionResetError,
            ConnectionAbortedError, socket.timeout):
        pass
    except Exception as exc:  # noqa: BLE001
        handler.log_error("api/conversation/events stream failed: %r", exc)
    finally:
        reader.close()


def _handle_get_conversation_events_impl(handler, path: str) -> None:
    """``GET /api/conversation/<id>/events`` — per-conversation live-tail SSE
    (spec §5.2). The transcript privacy gate is the first act, source-
    independent. A ``v1.`` key gets the neutral preflight + qualified
    (``conversationKey``) frames for BOTH providers; every other id keeps
    today's no-preflight, ``sessionId``-framed bare behavior byte-identical."""
    if not handler._require_transcripts_allowed():
        return
    import urllib.parse as _u
    account_vals = _u.parse_qs(
        handler.path.partition("?")[2], keep_blank_values=True
    ).get("account")
    if account_vals is not None and (
        len(account_vals) != 1 or not account_vals[0]
    ):
        handler._respond_json(400, {"error": "invalid account"})
        return
    account_key = account_vals[0] if account_vals else None
    key = _u.unquote(path[len("/api/conversation/"):-len("/events")])
    if not key:
        handler.send_error(404, "conversation not found")
        return
    # #787 / #861 spec 5.1, 5.9: the live-tail route runs under the
    # request_writer ceiling; each cycle's read unit narrows to
    # query(interactive) inside its session. On a thread whose request ceiling
    # is already request_writer this only narrows to the same set.
    with _cctally_core.establish_authority(
            "request_writer", policy="interactive"):
        if key.startswith("v1."):
            _qualified_conversation_events(handler, key, account_key)
        else:
            _bare_conversation_events(handler, key, account_key)


def _handle_get_conversation_search_impl(handler) -> None:
    """``GET /api/conversation/search?q=...&kind=...`` — cross-session
    FTS/LIKE search (spec §3.3). Matched BEFORE the ``<id>`` reader in
    ``do_GET``. ``kind`` (#177 S6) is validated to ``_CONV_SEARCH_KINDS``
    (else 400) before the kernel call.

    #217 S2 / Filtered-search: the browse filters (date/project/cost/rebuild)
    are parsed by the SAME ``_parse_conversation_filters`` the browse rail uses
    (malformed → 400 already sent) and threaded into the kernel, applied as a
    session-scope restriction across every kind. The 400s (bad kind, bad
    filter) are decided HERE, before the kernel call — ``_run_conversation_query``
    collapses kernel exceptions to a 500.
    """
    if not handler._require_transcripts_allowed():
        return
    import urllib.parse as _u
    qs_raw = handler.path.partition("?")[2]
    parsed_src = _parse_source_param(handler, qs_raw)
    if parsed_src is None:
        return  # a 400 has already been sent
    qualified, source = parsed_src
    if qualified:
        return _handle_qualified_search(handler, qs_raw, source)
    q = _u.parse_qs(qs_raw)
    query = _qs_str(q, "q", "")
    limit = _qs_int(q, "limit", 50)
    offset = _qs_int(q, "offset", 0)
    kind = handler._parse_search_kind(q)
    if kind is None:
        return
    filters = handler._parse_conversation_filters(q)
    if filters is None:
        return  # a 400 has already been sent
    ok, body = handler._run_conversation_query(
        lambda conn: handler._conversation_query().search_conversations(
            conn, query, limit=limit, offset=offset, kind=kind, **filters),
        "/api/conversation/search")
    if not ok:
        return
    handler._respond_json(200, body)

def _handle_get_conversation_payload_impl(handler, path: str) -> None:
    """``GET /api/conversation/<sid>/payload?tool_use_id=<id>&which=<result|input>``
    — the #178 on-demand load-full route. Re-reads the source JSONL line so
    a clipped result/input can be expanded without enlarging the cache.

    Gated FIRST by the same loopback/Host transcript privacy predicate the
    three other conversation routes use (fail-closed 403). ``locate_tool_payload``
    runs against cache.db (via the shared 500-envelope scaffold); the actual
    full body is re-read from disk by ``read_full_payload`` (no cache conn).
    ``which`` is validated to ``result``/``input`` (else 400); a missing
    tool_use_id is 400; an unknown id is 404; a gone/unparseable source line
    is 410 (the documented consequence of storing only capped text).
    """
    if not handler._require_transcripts_allowed():
        return
    import urllib.parse as _u
    session_id = _u.unquote(
        path[len("/api/conversation/"):-len("/payload")])
    q = _u.parse_qs(handler.path.partition("?")[2])
    if session_id.startswith("v1."):
        # Qualified payload readback (§3.4): Codex uses block_key + which={call,
        # output,event}; a v1.claude key keeps the tool_use_id + which={input,result}
        # selector. neutral_payload picks per the resolved source; gone → 410.
        which_q = _qs_str(q, "which", "")
        tool_use_id_q = _qs_str(q, "tool_use_id", "") or None
        block_key_q = _qs_str(q, "block_key", "") or None
        disp = _conversation_dispatch()
        _serve_qualified_entity(
            handler,
            lambda conn: disp.neutral_payload(
                conn, session_id, which=which_q,
                tool_use_id=tool_use_id_q, block_key=block_key_q),
            "/api/conversation/payload")
        return
    tool_use_id = _qs_str(q, "tool_use_id", "")
    which = _qs_str(q, "which", "result")
    if not session_id or which not in ("result", "input") or not tool_use_id:
        handler._respond_json(400, {"error": "bad request"})
        return
    cq = handler._conversation_query()
    mode = which
    if which == "result":
        # A backgrounded-MCP result lives in an attachment record, not in the
        # placeholder tool_result a public which='result' lookup finds first.
        # Resolve the internal carrier here; the response the client receives
        # still carries which:"result", so the client contract is unchanged and
        # `background_result` is never an accepted input value.
        ok, resolved = handler._run_conversation_query(
            lambda conn: cq.locate_result_payload(conn, session_id, tool_use_id),
            "/api/conversation/payload")
        if not ok:
            return
        mode, loc = resolved
        if mode == "background_gone":
            # A KNOWN background placeholder whose notification row is gone or
            # unresolvable — 410, distinct from the 404 an unknown id returns.
            handler._respond_json(410, {"error": "source no longer available"})
            return
    else:
        ok, loc = handler._run_conversation_query(
            lambda conn: cq.locate_tool_payload(
                conn, session_id, tool_use_id, which),
            "/api/conversation/payload")
        if not ok:
            return
    if loc is None:
        handler._respond_json(404, {"error": "not found"})
        return
    payload = cq.read_located_payload(loc, tool_use_id, mode)
    if payload is None:
        handler._respond_json(410, {"error": "source no longer available"})
        return
    handler._respond_json(200, payload)

def _handle_get_conversation_outline_impl(handler, path: str) -> None:
    """``GET /api/conversation/<sid>/outline`` — full-session skeleton +
    session stats (#177 S5). Same fail-closed privacy gate; unknown id → 404
    for the legacy form, typed absence on the progressive preflight.
    """
    if not handler._require_transcripts_allowed():
        return
    import urllib.parse as _u
    query = _u.parse_qs(_u.urlsplit(handler.path).query, keep_blank_values=True)
    progressive_values = query.get("progressive")
    if progressive_values is not None and progressive_values != ["1"]:
        handler._respond_json(400, {"error": "invalid progressive param"})
        return
    progressive = progressive_values == ["1"]
    session_id = _u.unquote(path[len("/api/conversation/"):-len("/outline")])
    if not session_id:
        handler.send_error(404, "conversation not found")
        return
    if session_id.startswith("v1."):
        speed = _resolve_effective_speed()
        disp = _conversation_dispatch()
        if not progressive:
            ok, body = handler._run_conversation_query(
                lambda conn: disp.neutral_outline(
                    conn, session_id, effective_speed=speed),
                "/api/conversation/outline",
                admit=("outline", "qualified"))
            if not ok:
                return
            _respond_qualified_json(handler, body)
            return
        ok, preflight = handler._run_conversation_query(
            lambda conn: disp.neutral_events_preflight(conn, session_id),
            "/api/conversation/outline")
        if not ok:
            return
        if (preflight or {}).get("status") != "ok":
            _respond_qualified_json(handler, preflight)
            return
        account_values = query.get("account")
        account_key = account_values[0] if account_values else None

        def _build_qualified(transfer_handler, cancelled):
            # The producer runs on its own thread for the transfer request,
            # whose path does not carry the account: it is passed explicitly
            # and scoped inside the producer's own session (spec 5.8).
            return _run_conversation_query_impl(
                transfer_handler,
                lambda conn: disp.neutral_outline(
                    conn, session_id, effective_speed=speed),
                "/api/conversation/outline-transfer",
                cancelled=cancelled,
                account=account_key,
                admit=("outline-producer", "qualified"),
            )

        handler._respond_json(200, {
            "progressive": 1,
            "transfer": _store_outline_transfer(_build_qualified),
        })
        return
    if progressive:
        ok, exists = handler._run_conversation_query(
            lambda conn: conn.execute(
                "SELECT 1 FROM conversation_messages WHERE session_id=? LIMIT 1",
                (session_id,),
            ).fetchone() is not None,
            "/api/conversation/outline")
        if not ok:
            return
        if not exists:
            handler._respond_json(200, {"status": "not_found"})
            return

        def _build_bare(transfer_handler, cancelled):
            account_values = query.get("account")
            return _run_conversation_query_impl(
                transfer_handler,
                lambda conn: transfer_handler._conversation_query(
                ).get_conversation_outline(conn, session_id),
                "/api/conversation/outline-transfer",
                cancelled=cancelled,
                account=account_values[0] if account_values else None,
                admit=("outline-producer", "bare"),
            )

        handler._respond_json(200, {
            "progressive": 1,
            "transfer": _store_outline_transfer(_build_bare),
        })
        return
    ok, body = handler._run_conversation_query(
        lambda conn: handler._conversation_query().get_conversation_outline(conn, session_id),
        "/api/conversation/outline", admit=("outline", "bare"))
    if not ok:
        return
    if body is None:
        handler.send_error(404, "conversation not found")
        return
    handler._respond_json(200, body)


class _OutlineTransferBuildHandler:
    """Give a producer read access to its request without writing its socket."""

    def __init__(self, handler):
        self._handler = handler
        self.response = None

    def __getattr__(self, name):
        return getattr(self._handler, name)

    def _respond_json(self, status, body):
        self.response = (status, body)


def _produce_outline_transfer(token, record, builder, handler,
                              handoff=None):
    """Build off the request thread; the producer slot lasts until real exit.

    #787 / #861 spec 5.1: the producer thread starts with no authority and
    reads under the request's (``handoff``), inside a boundary of its own."""
    global _OUTLINE_TRANSFERS_PRODUCERS
    proxy = _OutlineTransferBuildHandler(handler)
    try:
        try:
            with _cctally_core.establish_handoff(handoff), \
                    _cctally_core.operation_boundary("outline-build"):
                ok, full_body = builder(proxy, record.cancelled.is_set)
                _cctally_core.check_publishable()
            if record.cancelled.is_set():
                return
            if ok is None or full_body is None and ok:
                _finish_outline_transfer_failure(
                    token, record, 410,
                    {"error": "outline transfer expired"})
                return
            if not ok:
                status, body = proxy.response or (
                    500, {"error": "outline transfer failed"})
                _finish_outline_transfer_failure(token, record, status, body)
                return
            payload = encode_dashboard_json_bytes_capped(
                full_body, max_bytes=_OUTLINE_TRANSFER_ITEM_CAP)
            if payload is None:
                _reject_outline_transfer_too_large(token, claim=record)
            else:
                _materialize_outline_transfer(token, payload, claim=record)
        except _cctally_core.QueryAuthorityViolation as exc:
            # A BaseException: refused, never published (spec 5.2).
            handler.log_error("outline transfer refused: store authority "
                              "violation: %s", exc)
            _finish_outline_transfer_failure(
                token, record, 500, {"error": "outline transfer failed"})
        except Exception as exc:  # noqa: BLE001
            handler.log_error("outline transfer build failed: %r", exc)
            _finish_outline_transfer_failure(
                token, record, 500, {"error": "outline transfer failed"})
    finally:
        with _OUTLINE_TRANSFERS_LOCK:
            _OUTLINE_TRANSFERS_PRODUCERS -= 1


def _request_peer_gone(handler, *, timeout=0.0):
    """Detect a closed request socket while no response is being written."""
    conn = getattr(handler, "connection", None)
    if conn is None:
        return False
    try:
        if not select.select([conn], [], [], timeout)[0]:
            return False
        return not conn.recv(
            1, socket.MSG_PEEK | getattr(socket, "MSG_DONTWAIT", 0))
    except (OSError, ValueError):
        return True


def _wait_outline_transfer(handler, token, record):
    """Wait only to the shared build deadline, waking for expiry/disconnect."""
    while True:
        if _request_peer_gone(handler):
            return False
        if record.ready.is_set():
            if record.failure_status is not None:
                handler._respond_json(
                    record.failure_status, record.failure_body)
                return False
            if record.cancelled.is_set() or record.payload is None:
                handler._respond_json(
                    410, {"error": "outline transfer expired"})
                return False
            return True
        now = time.monotonic()
        if now - record.created > _OUTLINE_TRANSFER_TTL:
            _cancel_outline_transfer(token, claim=record)
            handler._respond_json(410, {"error": "outline transfer expired"})
            return False
        if now >= record.deadline:
            _finish_outline_transfer_failure(
                token, record, 504,
                {"error": "outline transfer timed out"})
            handler._respond_json(
                record.failure_status or 410,
                record.failure_body or {"error": "outline transfer expired"})
            return False
        record.ready.wait(min(0.05, record.deadline - now))


def _handle_get_conversation_outline_transfer_impl(handler, path: str) -> None:
    """Serve one bounded chunk from an opaque, immutable outline transfer."""
    if not handler._require_transcripts_allowed():
        return
    import urllib.parse as _u
    token = _u.unquote(path[len("/api/conversation/outline-transfer/"):])
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        handler._respond_json(410, {"error": "outline transfer expired"})
        return
    parsed = _u.parse_qs(_u.urlsplit(handler.path).query, keep_blank_values=True)
    values = parsed.get("offset")
    if values is None:
        offset = 0
    elif len(values) != 1 or not values[0].isascii() or not values[0].isdigit():
        handler._respond_json(400, {"error": "invalid offset"})
        return
    else:
        offset = int(values[0])
    claim = _claim_outline_transfer(token, admit=True)
    if claim is None:
        handler._respond_json(410, {"error": "outline transfer expired"})
        return
    action, record, builder = claim
    if action == "busy":
        handler._respond_json(503, {"error": "outline transfer busy"})
        return
    if action == "build":
        try:
            threading.Thread(
                target=_produce_outline_transfer,
                args=(token, record, builder, handler,
                      _cctally_core.authority_handoff()),
                name="cctally-outline-build", daemon=True,
            ).start()
        except RuntimeError:
            with _OUTLINE_TRANSFERS_LOCK:
                global _OUTLINE_TRANSFERS_PRODUCERS
                _OUTLINE_TRANSFERS_PRODUCERS -= 1
            _finish_outline_transfer_failure(
                token, record, 503, {"error": "outline transfer busy"})
    if action != "ready":
        try:
            if not _wait_outline_transfer(handler, token, record):
                return
        finally:
            _release_outline_transfer_waiter(token, record)
    try:
        body = _read_outline_transfer(token, offset)
    except ValueError:
        handler._respond_json(400, {"error": "offset out of range"})
        return
    if body is None:
        handler._respond_json(410, {"error": "outline transfer expired"})
        return
    handler._respond_json(200, body)


def _handle_delete_conversation_outline_transfer_impl(handler, path: str) -> None:
    """Best-effort cancellation for a browser-abandoned progressive token."""
    if not handler._require_transcripts_allowed():
        return
    import urllib.parse as _u
    token = _u.unquote(path[len("/api/conversation/outline-transfer/"):])
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        handler._respond_json(400, {"error": "invalid outline transfer token"})
        return
    _cancel_outline_transfer(token)
    handler.send_response(204)
    handler.send_header("Content-Length", "0")
    handler.end_headers()

def _handle_get_conversation_prompts_impl(handler, path: str) -> None:
    """``GET /api/conversation/<sid>/prompts`` — ordered main-thread human
    prompts + full text (#217 S7 F10, the session-comparison spine). Same
    fail-closed transcript privacy gate as ``/outline`` —
    ``_require_transcripts_allowed()`` ONLY (no ``_check_origin_csrf``: the
    sibling transcript GETs gate on this predicate alone). Unknown id → 404.
    """
    if not handler._require_transcripts_allowed():
        return
    import urllib.parse as _u
    session_id = _u.unquote(path[len("/api/conversation/"):-len("/prompts")])
    if not session_id:
        handler.send_error(404, "conversation not found")
        return
    if session_id.startswith("v1."):
        disp = _conversation_dispatch()
        _serve_qualified_entity(
            handler,
            lambda conn: disp.neutral_prompts(conn, session_id),
            "/api/conversation/prompts")
        return
    ok, body = handler._run_conversation_query(
        lambda conn: handler._conversation_query().get_conversation_prompts(conn, session_id),
        "/api/conversation/prompts")
    if not ok:
        return
    if body is None:
        handler.send_error(404, "conversation not found")
        return
    handler._respond_json(200, body)

_CONV_EXPORT_SCOPES = ("all", "prompts", "chat", "recipe")

#: The #850 M5 fail-closed body, shared by `/export?anonymize=1` and
#: `/anon-map`. Both routes answer HTTP 409 with it while any Codex thread
#: `cwd` is undecodable: a path the store cannot supply as a scrub token can
#: appear in any transcript, so neither route may hand back bytes or a token
#: map that only looks scrubbed.
_ANON_UNAVAILABLE_STATUS = "anonymization_unavailable"
_ANON_UNAVAILABLE_REMEDY = "cctally cache-sync --source codex --rebuild"


def _anon_unavailable_body(undecodable_cwd_rows: int) -> dict:
    return {
        "status": _ANON_UNAVAILABLE_STATUS,
        "undecodable_cwd_rows": int(undecodable_cwd_rows),
        "remedy": _ANON_UNAVAILABLE_REMEDY,
    }


def _anon_ambiguous_body(ambiguous_cwd_rows: int) -> dict:
    """Typed refusal for a scoped path whose account ownership is unproven."""
    return {
        "status": _ANON_UNAVAILABLE_STATUS,
        "ambiguous_cwd_rows": int(ambiguous_cwd_rows),
        "reason": "ambiguous_account_provenance",
        "remedy": "use a raw export or omit the account scope",
    }


def _handle_get_conversation_export_impl(handler, path: str) -> None:
    """``GET /api/conversation/<sid>/export?scope=<all|prompts|chat|recipe>``
    — whole-session Markdown (issue #217 S5 F1/F5).

    Same fail-closed transcript privacy gate as ``/outline`` / ``/payload``
    / ``/find`` — ``_require_transcripts_allowed()`` ONLY. **No
    ``_check_origin_csrf``** (Codex P0-1): the sibling transcript GETs gate
    on this predicate alone; ``_check_origin_csrf`` rejects a missing
    ``Origin`` and would make export STRICTER than its sibling reader routes.

    ``scope`` is validated HERE, BEFORE the kernel (the
    ``_run_conversation_query``-collapses-kernel-exceptions-to-500 gotcha —
    an invalid scope is a clean 400, never a 500). Unknown session → 404.
    Emits ``text/markdown; charset=utf-8`` (the client builds the download
    Blob/filename, so no ``Content-Disposition`` is needed)."""
    if not handler._require_transcripts_allowed():
        return
    import os as _os
    import urllib.parse as _u
    qs = handler.path.partition("?")[2]
    session_id = _u.unquote(path[len("/api/conversation/"):-len("/export")])
    q = _u.parse_qs(qs)
    scope = _qs_str(q, "scope", "all")
    if scope not in _CONV_EXPORT_SCOPES:
        handler._respond_json(400, {"error": f"unknown scope: {scope}"})
        return
    # #281 S4: `anonymize` gets its OWN strict parse (the default parse_qs /
    # _qs_str path silently drops blanks + first-picks duplicates). It must
    # appear at most once and be literal `0` or `1`; blank / duplicate / any
    # other spelling is a clean 400 HERE, BEFORE the kernel (the
    # _run_conversation_query-collapses-kernel-exceptions-to-500 gotcha). Absent
    # → raw (the R4 "raw export byte-unchanged" acceptance is structural).
    avals = _u.parse_qs(qs, keep_blank_values=True).get("anonymize")
    if avals is not None and (len(avals) != 1 or avals[0] not in ("0", "1")):
        handler._respond_json(400, {"error": f"invalid anonymize: {avals}"})
        return
    anonymize = avals is not None and avals[0] == "1"
    if not session_id:
        handler.send_error(404, "conversation not found")
        return

    if session_id.startswith("v1."):
        # Qualified export (§2.3 markdown leg / §3.6 provider-aware anon):
        # neutral_export serves the raw markdown member; ``anonymize=1`` scrubs
        # with the QUALIFIED provider-aware plan (byte-parity with the CLI export).
        speed = _resolve_effective_speed()
        disp = _conversation_dispatch()
        cref = disp.resolve_conversation_ref(session_id)

        def _q_kernel(conn):
            env = disp.neutral_export(
                conn, session_id, scope=scope, effective_speed=speed)
            if env.get("status") != "ok" or not anonymize:
                return env
            cq = handler._conversation_query()
            anon = sys.modules["cctally"]._load_sibling("_lib_conversation_anon")
            srcs = {cref.source} if cref else set()
            result = cq.build_anon_plan_for_sources(
                conn, home_dir=_os.path.expanduser("~"), sources=srcs)
            if result.undecodable_cwd_rows:
                return _anon_unavailable_body(result.undecodable_cwd_rows)
            if result.ambiguous_cwd_rows:
                return _anon_ambiguous_body(result.ambiguous_cwd_rows)
            return {**env,
                    "markdown": anon.scrub_text(env["markdown"], result.plan)}

        ok, env = handler._run_conversation_query(
            _q_kernel, "/api/conversation/export")
        if not ok:
            return
        status = (env or {}).get("status")
        if status == _ANON_UNAVAILABLE_STATUS:
            handler._respond_json(409, env)
            return
        if status == "ok":
            data = env["markdown"].encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/markdown; charset=utf-8")
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
            return
        if status == "validation_error":
            handler._respond_json(400, env)
            return
        if status == "normalization_pending":
            handler._respond_json(200, env)
            return
        handler._respond_json(404, env)  # not_found
        return

    def _kernel(conn):
        cq = handler._conversation_query()
        md = cq.get_conversation_export(conn, session_id, scope)
        if md is None or not anonymize:
            return md
        anon = sys.modules["cctally"]._load_sibling("_lib_conversation_anon")
        plan = cq.build_anon_plan_for_db(conn, home_dir=_os.path.expanduser("~"))
        return anon.scrub_text(md, plan)

    ok, body = handler._run_conversation_query(
        _kernel, "/api/conversation/export")
    if not ok:
        return
    if body is None:
        handler.send_error(404, "conversation not found")
        return
    data = body.encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/markdown; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)

def _handle_get_conversation_anon_map_impl(handler, path: str) -> None:
    """``GET /api/conversation/<sid>/anon-map`` — the ``plan_to_wire`` JSON the
    client-side scrubber executes for per-card copy (#281 S4, spec §5).

    Same fail-closed transcript privacy gate as the sibling reader routes —
    ``_require_transcripts_allowed()`` ONLY (no ``_check_origin_csrf``). Although
    the plan is GLOBAL, the route probes existence (``conversation_exists``) and
    404s on an unknown ``<sid>``, matching sibling envelope discipline — never a
    token dump for a non-session. Contains only tokens the same gated client
    already sees raw, so no new information exposure. Matched BEFORE the bare
    ``<id>`` detail catch-all in ``do_GET`` (route-ordering test asserts the
    suffix does not fall through)."""
    if not handler._require_transcripts_allowed():
        return
    import os as _os
    import urllib.parse as _u
    session_id = _u.unquote(path[len("/api/conversation/"):-len("/anon-map")])
    if not session_id:
        handler.send_error(404, "conversation not found")
        return
    anon = sys.modules["cctally"]._load_sibling("_lib_conversation_anon")

    if session_id.startswith("v1."):
        # Qualified anon-map (§3.6): existence probe against the ref's OWN
        # provider tables, then the provider-aware plan (never the legacy builder).
        disp = _conversation_dispatch()
        cref = disp.resolve_conversation_ref(session_id)
        if cref is None:
            handler._respond_json(
                404, {"status": "not_found", "conversation_key": session_id})
            return

        def _q_kernel(conn):
            cq = handler._conversation_query()
            if cref.source == "codex":
                exists = _conversation_query_impl_codex().codex_conversation_exists(
                    conn, cref.conversation_key)
            else:
                exists = cq.conversation_exists(conn, cref.native_key)
            if not exists:
                return None
            result = cq.build_anon_plan_for_sources(
                conn, home_dir=_os.path.expanduser("~"), sources={cref.source})
            if result.undecodable_cwd_rows:
                return _anon_unavailable_body(result.undecodable_cwd_rows)
            if result.ambiguous_cwd_rows:
                return _anon_ambiguous_body(result.ambiguous_cwd_rows)
            return anon.plan_to_wire(result.plan)

        ok, body = handler._run_conversation_query(
            _q_kernel, "/api/conversation/anon-map")
        if not ok:
            return
        if isinstance(body, dict) and body.get(
                "status") == _ANON_UNAVAILABLE_STATUS:
            handler._respond_json(409, body)
            return
        if body is None:
            handler._respond_json(
                404, {"status": "not_found", "conversation_key": session_id})
            return
        handler._respond_json(200, body)
        return

    def _kernel(conn):
        cq = handler._conversation_query()
        if not cq.conversation_exists(conn, session_id):
            return None
        plan = cq.build_anon_plan_for_db(conn, home_dir=_os.path.expanduser("~"))
        return anon.plan_to_wire(plan)

    ok, body = handler._run_conversation_query(
        _kernel, "/api/conversation/anon-map")
    if not ok:
        return
    if body is None:
        handler.send_error(404, "conversation not found")
        return
    handler._respond_json(200, body)

def _handle_get_conversation_find_impl(handler, path: str) -> None:
    """``GET /api/conversation/<sid>/find?q=...&kind=...`` — in-conversation
    find → document-ordered rendered-turn anchors (#177 S6). Same fail-closed
    privacy gate as the sibling routes; unknown id → 404; an invalid ``kind``
    → 400. Matched BEFORE the ``<id>`` reader catch-all in ``do_GET``.

    P1-1: validates against ``_CONV_FIND_KINDS`` (NOT the search set), so the
    cross-session-only ``kind=title``/``files`` return 400 here, never a 500.

    #217 S4 / I-1.2: ``regex``/``case`` are truthy params. An invalid regex
    is PRE-COMPILED here, BEFORE dispatching to the kernel — exactly as the
    detail route pre-validates ``after/before/tail`` — because
    ``_run_conversation_query`` collapses every kernel exception to a 500, so
    a ``re.error`` from the kernel's ``re.compile`` would otherwise leak as a
    500 instead of the actionable 400 the client maps to "invalid regex".
    """
    if not handler._require_transcripts_allowed():
        return
    import re as _re
    import urllib.parse as _u
    session_id = _u.unquote(path[len("/api/conversation/"):-len("/find")])
    if not session_id:
        handler.send_error(404, "conversation not found")
        return
    q = _u.parse_qs(handler.path.partition("?")[2])
    query = _qs_str(q, "q", "")
    kind = handler._parse_search_kind(q, valid=_CONV_FIND_KINDS)
    if kind is None:
        return
    regex = _qs_str(q, "regex", None) in ("1", "true", "yes")
    case = _qs_str(q, "case", None) in ("1", "true", "yes")
    # Pre-validate the regex HERE (Codex P1): the kernel compiles the same
    # pattern, but its ``re.error`` would be swallowed into the generic 500
    # envelope below. Compiling first turns a bad pattern into a clean 400.
    if regex:
        try:
            _re.compile(query, 0 if case else _re.IGNORECASE)
        except _re.error as e:
            handler._respond_json(400, {"error": f"invalid regex: {e}"})
            return
    if session_id.startswith("v1."):
        disp = _conversation_dispatch()
        cref = disp.resolve_conversation_ref(session_id)
        paging = {}
        if cref is not None and cref.source == "codex":
            raw_limit = _qs_str(q, "limit", None)
            if raw_limit is None:
                limit = 100
            else:
                try:
                    limit = int(raw_limit)
                except (TypeError, ValueError):
                    handler._respond_json(400, {"error": "invalid find limit"})
                    return
                if not 1 <= limit <= 200:
                    handler._respond_json(400, {"error": "invalid find limit"})
                    return
            cursor = _qs_str(q, "cursor", None)
            around = _qs_str(q, "around", None)
            direction = _qs_str(q, "direction", "next")
            if direction not in ("next", "previous"):
                handler._respond_json(400, {"error": "invalid find direction"})
                return
            if cursor is not None and around is not None:
                handler._respond_json(
                    400, {"error": "find cursor and around are mutually exclusive"})
                return
            paging = {
                "limit": limit,
                "cursor": cursor,
                "direction": direction,
                "around": around,
            }
        _serve_qualified_entity(
            handler,
            lambda conn: disp.neutral_find(
                conn, session_id, query, kind=kind, regex=regex, case=case,
                **paging),
            "/api/conversation/find")
        return
    ok, body = handler._run_conversation_query(
        lambda conn: handler._conversation_query().find_in_conversation(
            conn, session_id, query, kind=kind, regex=regex, case=case),
        "/api/conversation/find")
    if not ok:
        return
    if body is None:
        handler.send_error(404, "conversation not found")
        return
    handler._respond_json(200, body)

_MEDIA_FETCH_SITE_ALLOWED = ("same-origin", "same-site", "none")

def _handle_get_conversation_media_impl(handler, path: str) -> None:
    """``GET /api/conversation/<sid>/media?tool_use_id=<id>&index=N`` or
    ``?uuid=<uuid>&index=N`` (#177 S4) — serves decoded image/PDF bytes by
    re-reading the source JSONL line (the #178 mechanism). Nothing is ever
    written to cache.db or disk; no outbound requests.

    Gated FIRST by the transcript privacy predicate (fail-closed 403),
    then by Fetch-Metadata: unlike the JSON routes, images embed
    cross-origin (an <img src> on any website the user visits passes the
    Host/loopback gate and leaks existence + dimensions via
    onload/naturalWidth), so a PRESENT Sec-Fetch-Site header must be
    same-origin/same-site/none; an absent header (curl, older browsers)
    is allowed — defense-in-depth, not the primary gate (Codex F1).
    Exactly one addressing key (tool_use_id XOR uuid) + a non-negative
    integer index, else 400. Content-Type is the kernel's allowlist
    constant; images get CSP default-src 'none'; PDFs get inline
    Content-Disposition instead (a CSP sandbox would break native PDF
    viewers)."""
    if not handler._require_transcripts_allowed():
        return
    sfs = (handler.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sfs and sfs not in _MEDIA_FETCH_SITE_ALLOWED:
        handler._respond_json(403, {"error": "cross-site media fetch not allowed"})
        return
    import urllib.parse as _u
    session_id = _u.unquote(path[len("/api/conversation/"):-len("/media")])
    if session_id.startswith("v1."):
        # §3.5 / §2.3: Codex media is capability-gated (explicit 404, never a
        # silent zero-fill). A v1.claude key serves via its native Claude session
        # (the existing byte-serving mechanics); an unresolvable v1 → neutral 404.
        disp = _conversation_dispatch()
        cref = disp.resolve_conversation_ref(session_id)
        if cref is None:
            handler._respond_json(
                404, {"status": "not_found", "conversation_key": session_id})
            return
        if cref.source == "codex":
            handler._respond_json(
                404, {"status": "capability_unsupported", "source": "codex"})
            return
        session_id = cref.native_key
    q = _u.parse_qs(handler.path.partition("?")[2])
    tool_use_id = _qs_str(q, "tool_use_id", "")
    uuid = _qs_str(q, "uuid", "")
    index_raw = _qs_str(q, "index", "")
    if (not session_id or bool(tool_use_id) == bool(uuid)
            or not index_raw.isdigit()):
        handler._respond_json(400, {"error": "bad request"})
        return
    index = int(index_raw)
    key = ({"tool_use_id": tool_use_id} if tool_use_id else {"uuid": uuid})
    cq = handler._conversation_query()
    ok, loc = handler._run_conversation_query(
        lambda conn: cq.locate_media(conn, session_id, index=index, **key),
        "/api/conversation/media")
    if not ok:
        return
    if loc is None:
        handler._respond_json(404, {"error": "not found"})
        return
    # Defensive envelope parity with the sibling byte-serving handlers
    # (`_handle_get_doctor` / `_serve_static_file`): `locate_media` already
    # runs inside the `_run_conversation_query` 500-envelope, but the
    # `read_media_bytes` read + the byte emission did not. `read_media_bytes`
    # is internally defensive (OSError/ValueError → `gone`), so this guards
    # only an UNEXPECTED escape — but an unguarded one would kill the handler
    # thread with no logged 500. `response_started` tracks the commit point:
    # an exception BEFORE `send_response(200)` sends a clean logged 500; one
    # AFTER (mid-`wfile.write`, headers already out) can't re-send a status,
    # so it's logged only — never a silent thread death.
    response_started = False
    try:
        status, media_type, raw = cq.read_media_bytes(
            loc[0], loc[1], index=index, **key)
        if status == "unsupported":
            handler._respond_json(404, {"error": "not found"})
            return
        if status == "too_large":
            handler._respond_json(413, {"error": "media too large"})
            return
        if status != "ok":
            handler._respond_json(410, {"error": "source no longer available"})
            return
        handler.send_response(200)
        response_started = True
        handler.send_header("Content-Type", media_type)
        handler.send_header("Content-Length", str(len(raw)))
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Cache-Control", "private, max-age=86400")
        if media_type == "application/pdf":
            handler.send_header("Content-Disposition",
                             f'inline; filename="attachment-{index}.pdf"')
        else:
            handler.send_header("Content-Security-Policy", "default-src 'none'")
        handler.end_headers()
        handler.wfile.write(raw)
    except Exception as exc:  # noqa: BLE001
        handler.log_error("/api/conversation/media failed: %r", exc)
        if not response_started:
            handler._respond_json(
                500, {"error": f"{type(exc).__name__}: {exc}"})
