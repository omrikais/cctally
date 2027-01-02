"""The two bulk operations and their parent-side routing (#1157, #945).

Child side. The Codex accounting walk performs the identical call the
dashboard thread would have made in-process, with its exact arguments (path
sets included), under the bulk writer policy (spec §3.6):

- ``temp_store = FILE`` on every writable connection the child opens, set
  immediately after connect and re-applied after the opener's migration-policy
  restore (the opener's own writer step reads `_cctally_store.WRITER_TEMP_STORE`,
  which the child points at FILE before any open);
- ``main.cache_size`` of 16 MiB with spill enabled for the accounting
  connection, on ``main`` only.

The transcript visit is one `owner_pass`: a fill goes on where the last one
stopped, so a child that ends early loses nothing.

Every connection an operation opens is dedicated and closes on every exit.

Parent side (spec §3.2, §3.4). `dispatch` evaluates the bulk predicate
immediately before a sync call and, when the pass is bulk, runs it through the
installed coordinator, then hands back the stats, merges the walk report,
replays the effects in order through this process's requesters, and reports the
child's CPU and change evidence. It returns None when the pass stays
in-process (no coordinator, or not bulk), so the caller makes its unchanged
in-process call. `transcript_visit` is the same for a visit to an index.

An HTTP request thread never starts a child (spec §3.2, #787): inside
`http_refresh_scope` a bulk pass is handed to the periodic owner instead and
the provider is treated as ``lock_contended``. No request visits an index.
"""
from __future__ import annotations

import contextlib
import dataclasses
import sys
import threading

import _lib_bulk_pass as _bp

#: #1157 spec §3.6: the bulk accounting connection's ``main`` cache (KiB).
BULK_ACCOUNTING_CACHE_SIZE_KIB = 16384

_STORES = {"codex-accounting": ("cache",), "transcripts": ("cache",)}
_BUDGETS = {"codex-accounting": "bulk-accounting",
            "transcripts": "bulk-transcripts"}


def _cache():
    return sys.modules.get("_cctally_cache") or __import__("_cctally_cache")


# ── child side ───────────────────────────────────────────────────────────

def enter_bulk_writer_policy() -> None:
    """Point every writable opener of this (child) process at the file temp
    store (spec §3.6). Only a bulk child calls this."""
    import _cctally_store
    _cctally_store.WRITER_TEMP_STORE = "FILE"


def _apply_accounting_budget(conn) -> None:
    conn.execute(
        f"PRAGMA main.cache_size = -{int(BULK_ACCOUNTING_CACHE_SIZE_KIB)}")
    conn.execute("PRAGMA cache_spill = ON")


def _only_paths(args):
    paths = args.get("only_paths")
    return None if paths is None else {str(p) for p in paths}


@contextlib.contextmanager
def _walk_report(args, provider):
    if not args.get("collect_walk_report"):
        yield None
        return
    with _cache().collect_walk_report(provider) as report:
        yield report


@contextlib.contextmanager
def codex_applier_planning():
    """The bulk context (#1187 S2 D8, spec §6.2): inside it the stats-ingest
    cycle's Codex cache leg plans its batch before `BEGIN IMMEDIATE` and
    writes only the planned account-only upserts. Set only around this
    operation's sync; every other writer runs the applier unchanged."""
    journal = (sys.modules.get("_cctally_journal")
               or __import__("_cctally_journal"))
    token = journal.CODEX_APPLIER_PLANNED.set(True)
    try:
        yield
    finally:
        journal.CODEX_APPLIER_PLANNED.reset(token)


def _op_codex_accounting(request, fence):
    cache = _cache()
    args = request.args
    enter_bulk_writer_policy()
    conn = cache.open_cache_db()
    try:
        _apply_accounting_budget(conn)
        fence.opened()
        with _walk_report(args, "codex") as report, codex_applier_planning():
            stats = cache.discovery_sync(
                conn, "codex", "accounting", role=args.get("role", "holder"),
                sync_fn=lambda c, **kw: cache.sync_codex_cache(c, **kw),
                only_paths=_only_paths(args)).stats
        changes = conn.total_changes
    finally:
        conn.close()
    return _bp.BulkResult(stats=stats, walk_report=report,
                          total_changes=changes)


def _op_transcripts(request, fence):
    import _cctally_transcript_lifecycle as lifecycle
    import _lib_cpu_pacer

    enter_bulk_writer_policy()
    # The visit takes the locks of its stores itself, one of them alone.
    fence.opened()
    return _bp.BulkResult(stats=lifecycle.owner_pass(
        request.args["provider"], stop=_lib_cpu_pacer.cancelled))


_bp.register_operation("codex-accounting", _op_codex_accounting)
_bp.register_operation("transcripts", _op_transcripts)


# ── parent side ──────────────────────────────────────────────────────────

_HTTP = threading.local()


@dataclasses.dataclass
class HttpRefreshScope:
    hand_off: object
    request_id: "int | None" = None
    reasons: list = dataclasses.field(default_factory=list)


@contextlib.contextmanager
def http_refresh_scope(hand_off):
    """Mark this thread as an HTTP request's locked refresh. ``hand_off()``
    enqueues the owner request and wakes the owner; it returns the request
    identifier, which the scope keeps for the 202 answer."""
    scope = HttpRefreshScope(hand_off)
    previous = getattr(_HTTP, "scope", None)
    _HTTP.scope = scope
    try:
        yield scope
    finally:
        _HTTP.scope = previous


def http_refresh_active() -> bool:
    return getattr(_HTTP, "scope", None) is not None


@dataclasses.dataclass
class Routed:
    """A bulk pass's outcome as the waiting thread consumes it. ``changes``
    is the child's committed change count, None when unknown (possibly
    changed); ``cpu_s`` is its actual CPU (0 when no child ran)."""
    stats: object
    reason: str
    cpu_s: float = 0.0
    changes: "int | None" = 0
    handed_off: bool = False
    failed: bool = False


def _contended_stats():
    stats = _cache().CodexIngestStats()
    stats.lock_contended = True
    return stats


def merge_walk_report(target, child) -> None:
    """Fold a child's walk report into the parent scope's report object."""
    if target is None or child is None:
        return
    target.unreadable = bool(target.unreadable or child.unreadable)
    target.alias = bool(target.alias or child.alias)
    target.child_mount = bool(target.child_mount or child.child_mount)
    target.aliases.update(getattr(child, "aliases", None) or {})


def dispatch(conn, operation: str, *, only_paths=None, rebuild: bool = False,
             args: "dict | None" = None, report=None) -> "Routed | None":
    """Route one sync call (spec §3.2): None when it stays in-process."""
    coord = _bp.coordinator()
    if coord is None:
        return None
    import _lib_bulk_predicate
    bulk, reason = _lib_bulk_predicate.is_bulk_pass(
        conn, operation, only_paths, rebuild=rebuild)
    if not bulk:
        return None
    scope = getattr(_HTTP, "scope", None)
    if scope is not None:
        # #787: a request thread does no owner work; the periodic owner runs
        # the pass under its own sync_lock hold.
        scope.request_id = scope.hand_off()
        scope.reasons.append((operation, reason))
        return Routed(_contended_stats(), reason, handed_off=True)
    request_args = dict(args or {})
    request_args["only_paths"] = (None if only_paths is None
                                  else sorted(str(p) for p in only_paths))
    request_args["rebuild"] = bool(rebuild)
    request_args["collect_walk_report"] = report is not None
    # Why the pass left the dashboard, for its lifecycle record only (§5's
    # positive evidence); no operation reads it.
    request_args["bulk_reason"] = reason
    request = _bp.make_request(
        operation, request_args, budget=_BUDGETS[operation],
        stores=_STORES[operation], build=coord.build)
    try:
        result = coord.run(request)
    except _bp.BulkChildFailed as exc:
        failure = exc.failure
        if failure is not None:
            _bp.replay_effects(failure.effects)
            if failure.sqlite_family:
                raise _bp.failure_exception(failure) from exc
        return Routed(_contended_stats(), reason, failed=True,
                      changes=None if exc.possibly_changed else 0)
    merge_walk_report(report, result.walk_report)
    # #1157 spec §3.2: the child's decode-error skips feed this process's
    # memo, so an unchanged corrupt container stops funding a child.
    _lib_bulk_predicate.remember_decode_errors(result.stats)
    _bp.replay_effects(result.effects)
    return Routed(result.stats, reason, cpu_s=float(result.cpu_s or 0.0),
                  changes=int(result.total_changes or 0))


def transcript_visit(provider: str):
    """A visit to the provider's transcript index that has much to read, made
    by a child: its `OwnerPassResult`. None when the caller visits it itself.
    A child that failed raises; the next visit goes on where it stopped."""
    coord = _bp.coordinator()
    if coord is None:
        return None
    import _lib_bulk_predicate
    if not _lib_bulk_predicate.is_bulk_visit(provider):
        return None
    try:
        result = coord.run(_bp.make_request(
            "transcripts", {"provider": provider},
            budget=_BUDGETS["transcripts"], stores=_STORES["transcripts"],
            build=coord.build))
    except _bp.BulkChildFailed as exc:
        if exc.failure is not None:
            _bp.replay_effects(exc.failure.effects)
        raise
    _bp.replay_effects(result.effects)
    return result.stats
